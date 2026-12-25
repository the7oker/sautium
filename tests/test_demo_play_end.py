"""A streamed track's one full demo play ends on HQPlayer (B-478, B-479,
B-480 — the owner's promo recording of 2026-12-16). HQPlayer moves on by
itself across a build, stopped on no entry for seconds: the status names the
slot it goes to, loading — Now Playing showed the queue's FIRST slot, paused,
for 2–3 s. The spent stream behind it is never fetched again — the lane took
the slot it had just left, the ledger refused the refetch, and the row read
"Doesn't stream here — couldn't be fetched". A slot behind the one the output
plays has no fetch to come: it reads nothing (`spent`, `behind`), never
"Waiting". On the fake
HQPlayer of test_hqp_backend, the media proxy's lane, the demo ledger in a
throwaway database."""

import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(Path(__file__).resolve().parent))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import psycopg2.pool  # noqa: E402

from test_hqp_backend import (_attach, _item, _polls, _queue_stays_in_memory, _wait,  # noqa: E402,F401
                              fake, listens)
from test_reach_db import _Rewriting, _waiting_on_a_lock  # noqa: E402
from hqplayer_client import PlaybackState  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback import substitute, tracker  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402
from streaming import demo  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming.base import FetchedAudio, ProviderManifest, StreamProvider, TrackQuery  # noqa: E402

PLAYING, STOPPED = int(PlaybackState.PLAYING), int(PlaybackState.STOPPED)


class _Demo(StreamProvider):
    """The demo channel: a track in full at most once (manifest.demo_limited);
    every fetch answers at once, counted by track."""
    manifest = ProviderManifest(id="demo", name="Demo", kind="direct_url", lossless=False,
                                demo_limited=True)

    def __init__(self):
        self.fetches: dict = {}
        self._lock = threading.Lock()

    def fetch(self, query):
        with self._lock:
            self.fetches[query.track_id] = self.fetches.get(query.track_id, 0) + 1
        return FetchedAudio(data=b"fLaC" + b"\x00" * 4092, mime="audio/flac", lossless=False)


class _Full(StreamProvider):
    """A full-length provider that is no demo channel (a bring-your-own
    module), ranked after it here; every fetch answers at once, counted by
    track."""
    manifest = ProviderManifest(id="full", name="Full", kind="direct_url", lossless=True)

    def __init__(self):
        self.fetches: dict = {}
        self._lock = threading.Lock()

    def fetch(self, query):
        with self._lock:
            self.fetches[query.track_id] = self.fetches.get(query.track_id, 0) + 1
        return FetchedAudio(data=b"fLaC" + b"\x00" * 2044, mime="audio/flac", lossless=True)


@pytest.fixture
def node(fake, listens, scratch_dsn, monkeypatch):
    """Three not-owned tracks in a throwaway database (the demo ledger's
    rows name them); a manager whose lane resolves each streamed slot to the
    demo channel alone and fetches it from the fake's media proxy, the
    ledger's gate on that proxy, the demo observer on the status — the
    node's own wiring (streaming.service)."""
    import db_pool
    import routers.player as player
    from playback import manager as manager_mod
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("TRUNCATE tracks, albums, artists, demo_plays CASCADE")
    tracks = [str(uuid.uuid4()) for _ in range(3)]
    for i, t in enumerate(tracks, 1):
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Stream {i}"))
    prov, full = _Demo(), _Full()
    # The chain each streamed slot resolves to: the demo channel alone; a
    # test adds the full provider after it before it attaches
    chain = [(prov, None)]
    proxy = streaming_service._proxy
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: True)
    monkeypatch.setattr(streaming_service, "providers_preferred", lambda: [p for p, _ in chain])
    monkeypatch.setattr(streaming_service, "providers_registered", lambda: True)
    monkeypatch.setattr(streaming_service, "get_provider", lambda pid=None: next(
        (p for p, _ in chain if pid in (None, p.manifest.id)), None))
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._stream_play(it) if it.source.get("kind") == "track" else None for it in items])
    monkeypatch.setattr(player, "_phantom_track_query", lambda tid, album_id=None: TrackQuery(
        artist="Artist", title=tid, album="Album", duration=300.0, track_id=tid, album_id=album_id))
    monkeypatch.setattr(player, "_resolve_waterfall", lambda queries: [list(chain) for _ in queries])
    monkeypatch.setattr(player, "_refused_code", lambda tid: None)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    monkeypatch.setattr(demo, "_watch", None)
    monkeypatch.setattr(demo, "_owed", {})
    monkeypatch.setattr(proxy, "link_admissible", demo.link_admissible)
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    monkeypatch.setattr(proxy, "track_ready_hooks", [lambda e: mgr.stream_landed(e.token, e.reshaped)])
    monkeypatch.setattr(proxy, "track_failed_hooks", [lambda e: mgr.stream_failed(e.token)])
    monkeypatch.setattr(proxy, "state_hooks", [])
    mgr.lane.attach(proxy)
    mgr.subscribe_status(demo.status_observer)
    backends: list = []

    def attach(items: list):
        mgr.queue.replace(items)
        backends.append(_attach(mgr))
        return backends[-1]

    yield {"mgr": mgr, "prov": prov, "full": full, "chain": chain, "proxy": proxy, "tracks": tracks,
           "attach": attach, "cur": cur}
    for b in backends:
        b.shutdown()
    conn.close()
    pool.closeall()


def _streamed(tid: str, n: int) -> QueueItem:
    return QueueItem(track_id=tid, media_file_id=None, source={"kind": "track"}, title=f"Stream {n}",
                     artist="Artist", album="Album", album_id="alb", duration_seconds=300.0)


def _pushed(mgr) -> list:
    """(state, slot, song) of every status the manager pushes from here on."""
    seen = []
    push = mgr._push_status

    def recorded(data):
        seen.append((data.get("state"), data.get("track_index"), data.get("song")))
        push(data)
    mgr._push_status = recorded
    return seen


def _row(mgr, slot: int):
    """What the page is told of `slot`'s stream: the event stream's `slots`
    message, as it stands."""
    return next((r for r in mgr.slots_message()["slots"] if r["index"] == slot), None)


def _plays_slot_2_to_its_end(node, fake, *, last: bool, again: bool = False):
    """HQPlayer plays slot 2 — a stream of the demo channel — from its start
    to its end, past the ledger's line: slot 1 an owned file before it, an
    owned file after it unless it is the `last`, and the same track queued
    `again` behind that. Returns (manager, backend, the statuses pushed from
    slot 2's last seconds on)."""
    mgr, prov, t = node["mgr"], node["prov"], node["tracks"]
    items = [_item("E:/Music/NW/01.flac", 1), _streamed(t[1], 2)]
    if not last:
        items.append(_item("E:/Music/NW/03.flac", 3))
    if again:
        items.append(_streamed(t[1], 4))
    b = node["attach"](items)
    assert _wait(lambda: len(fake.playlist) == len(items)), fake.playlist
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    assert _wait(lambda: b._attempt is None, 30.0)
    assert prov.fetches == {t[1]: 1}
    seen = _pushed(mgr)
    with fake._lock:
        fake.advance_polls = 4                  # its tail and the next entry's build: four reads
        fake.position = fake.length - 6         # 98 %: past the ledger's line, its end six reads away
    assert _wait(lambda: demo.consumed([t[1]]) == {t[1]}, 15.0)
    return mgr, b, seen


def test_hqplayers_own_advance_across_a_build_names_the_slot_it_moves_to(node, fake):
    """B-478: slot 2's full demo play ends; HQPlayer stops on no entry for
    four reads (the tail, the next one's build), then plays slot 3. Every
    status between the two names slot 3, loading: never "stopped" at no
    slot, which the page draws as the queue's first slot, paused (live:
    Alyth (Nuage Remix) at 0:00, 2–3 s, at three track changes)."""
    mgr, b, seen = _plays_slot_2_to_its_end(node, fake, last=False)
    assert _wait(lambda: fake.state == PLAYING and fake.track == 3
                 and mgr._latest_status.get("track_index") == 3
                 and mgr._latest_status.get("state") == "playing", 20.0), (seen, fake.state, fake.track)
    after = seen[next(i for i, s in enumerate(seen) if s[1] != 2):]
    assert after[0][:2] == ("loading", 3), seen
    assert all(slot == 3 for _state, slot, _song in after), seen
    assert ("stopped", 0) not in [s[:2] for s in seen], seen
    assert {state for state, _slot, _song in after} <= {"loading", "playing"}, seen


@pytest.mark.parametrize("last", [False, True], ids=["moves-on", "queue-ends"])
def test_a_spent_stream_is_never_fetched_again_for_the_slot_that_played_it(node, fake, last):
    """B-479: the listen's end drops the demo channel's bytes (a replay
    streams past it). The lane took the slot just left as the first of its
    window while HQPlayer stood between two entries — or at the queue's end,
    where it rests — and fetched it again: the ledger refused, and the row
    read "Doesn't stream here — couldn't be fetched" for a track that played
    in full. Nothing is fetched; the row is no failure."""
    mgr, b, seen = _plays_slot_2_to_its_end(node, fake, last=last)
    t, prov, proxy = node["tracks"], node["prov"], node["proxy"]
    if last:
        assert _wait(lambda: fake.state == STOPPED and mgr._latest_status.get("state") == "stopped", 20.0)
    else:
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                     and mgr._latest_status.get("state") == "playing", 20.0), seen
    tok = mgr.queue.item_at(2).opener()["token"]
    assert _wait(lambda: proxy._peek(tok).audio is None, 5.0)          # the bytes dropped
    _polls(fake, 4)                                                     # the window looks at each
    assert prov.fetches == {t[1]: 1}, prov.fetches
    assert _row(mgr, 2)["state"] == "spent", _row(mgr, 2)               # no failure, no "Waiting"


def test_the_same_track_queued_again_ahead_streams_past_the_spent_demo_listen(node, fake):
    """B-480: the track played its one full demo listen at slot 2 and is
    queued again at slot 4, a full-length provider that is no demo channel
    after it in its chain. The bytes the listen's end dropped are fetched
    again for slot 4 — a slot still to play, waiting meanwhile — past the
    demo channel, from that provider, once; slot 2, behind the playhead,
    asks for nothing. A track is one buffer: slot 2 then reads that
    provider's there for slot 4, what a Previous back onto it would play."""
    node["chain"].append((node["full"], None))
    mgr, b, seen = _plays_slot_2_to_its_end(node, fake, last=False, again=True)
    t, prov, full = node["tracks"], node["prov"], node["full"]
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                 and mgr._latest_status.get("state") == "playing", 20.0), seen
    assert _wait(lambda: full.fetches == {t[1]: 1} and _row(mgr, 4)["state"] == "ready", 10.0), (
        full.fetches, _row(mgr, 4))
    _polls(fake, 4)
    assert prov.fetches == {t[1]: 1} and full.fetches == {t[1]: 1}, (prov.fetches, full.fetches)
    assert _row(mgr, 2)["state"] == "ready" and mgr.queue.item_at(2).provider == "full", _row(mgr, 2)
    assert mgr.queue.item_at(4).provider == "full"


def test_the_same_track_queued_again_ahead_with_nothing_past_the_demo_channel_is_heard(node, fake):
    """The track played its one full demo listen at slot 2 and is queued
    again at slot 4, the demo channel alone in its chain: slot 4 does not
    stream again, and its row says so — heard, never "couldn't be fetched";
    the demo channel is not asked."""
    mgr, b, seen = _plays_slot_2_to_its_end(node, fake, last=False, again=True)
    t, prov = node["tracks"], node["prov"]
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                 and mgr._latest_status.get("state") == "playing", 20.0), seen
    assert _wait(lambda: _row(mgr, 4)["state"] == "failed", 10.0), _row(mgr, 4)
    assert _row(mgr, 4)["reason"] == "heard" and prov.fetches == {t[1]: 1}


def test_a_slot_behind_the_playhead_whose_bytes_the_budget_dropped_reads_nothing_to_come(node, fake):
    """B-480: a stream behind the slot the output plays, its bytes dropped
    by the budget — no fetch is to come for it, the lane's window starts at
    the playhead: `behind`, never "Waiting"; the same bytes dropped from a
    slot still to play are waiting, and fetched again."""
    mgr, prov, proxy, t = node["mgr"], node["prov"], node["proxy"], node["tracks"]
    b = node["attach"]([_streamed(t[0], 1), _item("E:/Music/NW/02.flac", 2), _streamed(t[2], 3)])
    assert _wait(lambda: len(fake.playlist) == 3), fake.playlist
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2), mgr._latest_status
    assert _wait(lambda: _row(mgr, 1)["state"] == "ready" and _row(mgr, 3)["state"] == "ready")
    behind, ahead = (proxy._peek(mgr.queue.item_at(s).opener()["token"]) for s in (1, 3))
    with proxy._lock:
        proxy._evict(behind)
    proxy._said(behind)
    assert _row(mgr, 1)["state"] == "behind", _row(mgr, 1)
    with proxy._lock:
        proxy._evict(ahead)
    # read before the eviction is told: the lane's worker fetches it at once
    assert next(r for r in mgr.lane.slots() if r["index"] == 3)["state"] == "waiting"
    proxy._said(ahead)
    assert _wait(lambda: prov.fetches.get(t[2]) == 2 and _row(mgr, 3)["state"] == "ready"), prov.fetches
    _polls(fake, 3)
    assert prov.fetches.get(t[0]) == 1 and _row(mgr, 1)["state"] == "behind", (prov.fetches, _row(mgr, 1))


def test_a_stream_the_playhead_moves_past_unfetched_reads_nothing_to_come(node, fake):
    """B-480, round 1: a stream past the window — never fetched, "Waiting" —
    that a tap moves the playhead past reads nothing to come at once: the
    rows are told against the anchor, and its move alone tells them, no
    fetch to follow."""
    mgr, prov, t = node["mgr"], node["prov"], node["tracks"]
    items = [_item(f"E:/Music/NW/0{n}.flac", n) for n in range(1, 7)]
    items += [_streamed(t[0], 7), _item("E:/Music/NW/08.flac", 8)]
    b = node["attach"](items)
    assert _wait(lambda: len(fake.playlist) == 6), fake.playlist       # HQPlayer's ends before the stream
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 1), mgr._latest_status
    assert _wait(lambda: (_row(mgr, 7) or {}).get("state") == "waiting"), mgr.slots_message()
    assert b.select(8)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 8, 20.0), mgr._latest_status
    assert _wait(lambda: (_row(mgr, 7) or {}).get("state") == "behind"), mgr.slots_message()
    _polls(fake, 3)
    assert t[0] not in prov.fetches, prov.fetches


# -- the database away (POOL-QUEUE-1) --------------------------------------------

AWAY = [psycopg2.OperationalError("server closed the connection unexpectedly"),
        psycopg2.pool.PoolError("connection pool exhausted")]


def test_a_listen_the_database_did_not_take_is_spent_all_the_same(node, fake, monkeypatch, caplog):
    """The write refused once was never made again: the track streamed in
    full a second time. It counts from the moment it is heard out, and its
    row is written when the database is back — or behind the next one's."""
    t, cur, taken = node["tracks"], node["cur"], demo.transaction

    def away(*_a, **_kw):
        raise AWAY[0]
    monkeypatch.setattr(demo, "transaction", away)
    demo.mark_consumed(t[0], "youtube")
    assert demo.consumed(t) == {t[0]}               # at once
    assert tracker.written(5) and "1 spent demo listen(s) not in the ledger yet" in caplog.text
    cur.execute("SELECT count(*) FROM demo_plays")
    assert cur.fetchone() == (0,)
    monkeypatch.setattr(demo, "transaction", taken)
    demo.write_what_is_owed()
    assert tracker.written(5)
    cur.execute("SELECT track_id::text, provider FROM demo_plays")
    assert cur.fetchall() == [(t[0], "youtube")]
    assert demo._owed == {} and demo.consumed(t) == {t[0]}

    monkeypatch.setattr(demo, "transaction", away)
    demo.mark_consumed(t[1], "youtube")
    assert tracker.written(5)
    monkeypatch.setattr(demo, "transaction", taken)
    demo.mark_consumed(t[2], "youtube")
    assert tracker.written(5) and demo._owed == {} and demo.consumed(t) == set(t)


def _ledger(node) -> list:
    node["cur"].execute("SELECT track_id::text, provider FROM demo_plays")
    return node["cur"].fetchall()


def _asks(node, tid) -> bool:
    """The proxy's gate for a slot that knows its track by `tid`."""
    return demo.link_admissible(node["prov"], TrackQuery(
        artist="Artist", title="t", album="Album", duration=300.0, track_id=tid))


@pytest.fixture(params=["a rename", "a merge", "a rename and a merge"])
def rewritten(request, node, scratch_dsn):
    """(the id a streamed slot keeps, what has the canon take the track to
    another id, the id it has then)"""
    t, minted = node["tracks"], str(uuid.uuid4())
    hops = {"a rename": [minted], "a merge": [t[2]], "a rename and a merge": [minted, t[2]]}[request.param]

    def rewrite():
        for old, new in zip([t[0], *hops], hops):
            _Rewriting(scratch_dsn, old, new).commit()
    return t[0], rewrite, hops[-1]


def test_a_listen_of_a_track_renamed_before_its_row_is_written_is_spent_under_both_ids(
        node, rewritten, monkeypatch, caplog):
    """The queue's slot keeps the id it was streamed by, and the canon gave
    the track another before the row was written: the foreign key refused
    the old id, the debt was dropped, and the track streamed in full again."""
    old, rewrite, new = rewritten
    taken = demo.transaction

    def away(*_a, **_kw):
        raise AWAY[0]
    monkeypatch.setattr(demo, "transaction", away)
    demo.mark_consumed(old, "youtube")
    assert tracker.written(5)
    rewrite()
    other = node["tracks"][1]
    assert _ledger(node) == [] and demo.consumed([old, new, other]) == {old, new}
    assert not _asks(node, old) and not _asks(node, new)
    monkeypatch.setattr(demo, "transaction", taken)
    demo.write_what_is_owed()
    assert tracker.written(5)
    assert _ledger(node) == [(new, "youtube")] and demo._owed == {}
    assert demo.consumed([old, new, other]) == {old, new}


def test_a_track_renamed_after_its_listen_does_not_stream_for_the_slot_that_played_it(node, rewritten):
    """Previous back onto the slot, which knows the track by the id it had."""
    old, rewrite, new = rewritten
    demo.mark_consumed(old, "youtube")
    assert tracker.written(5) and _ledger(node) == [(old, "youtube")]
    rewrite()
    assert _ledger(node) == [(new, "youtube")]
    assert not _asks(node, old) and not _asks(node, new)
    assert demo.consumed([old, node["tracks"][1]]) == {old}


def test_previous_back_onto_a_slot_whose_track_was_renamed_streams_nothing_again(node, fake, scratch_dsn):
    """The whole road: the track heard out at slot 2, renamed while slot 3
    plays, its slot tapped once more."""
    mgr, b, seen = _plays_slot_2_to_its_end(node, fake, last=False)
    t, prov, proxy = node["tracks"], node["prov"], node["proxy"]
    assert _wait(lambda: mgr._latest_status.get("track_index") == 3
                 and mgr._latest_status.get("state") == "playing", 20.0), seen
    tok = mgr.queue.item_at(2).opener()["token"]
    assert _wait(lambda: proxy._peek(tok).audio is None, 5.0) and tracker.written(5)
    _Rewriting(scratch_dsn, t[1], str(uuid.uuid4())).commit()
    b.select(2)
    assert _wait(lambda: _row(mgr, 2) == {**_row(mgr, 2), "state": "failed", "reason": "heard"}, 10.0), _row(mgr, 2)
    assert mgr.queue.item_at(2).track_id == t[1] and prov.fetches == {t[1]: 1}


def test_a_listen_spent_under_a_merge_in_flight_is_written_to_the_track_it_leaves(node, scratch_dsn):
    """Written between the merge's move of the ledger and its commit, the row
    went with the track the merge removes."""
    old, new = node["tracks"][0], node["tracks"][2]
    merge = _Rewriting(scratch_dsn, old, new)
    demo.mark_consumed(old, "youtube")
    assert _waiting_on_a_lock(node)
    merge.commit()
    assert tracker.written(5)
    assert _ledger(node) == [(new, "youtube")] and demo.consumed([old, new]) == {old, new}


def test_a_spent_listen_with_no_track_left_to_name_counts_while_the_node_runs(node, caplog):
    """The ledger is of tracks and cannot hold it; the slot that played it may
    still ask. The id is made of the track's names, so the same track may be
    there again: the next write puts its row down."""
    gone = str(uuid.uuid4())
    demo.mark_consumed(gone, "youtube")
    assert tracker.written(5)
    assert _ledger(node) == [] and "is not in the ledger" in caplog.text
    assert not _asks(node, gone) and _asks(node, node["tracks"][0])
    node["cur"].execute("INSERT INTO tracks (id, title) VALUES (%s, 'Stream')", (gone,))
    demo.mark_consumed(node["tracks"][0], "youtube")
    assert tracker.written(5) and demo._owed == {}
    assert sorted(_ledger(node)) == sorted((t, "youtube") for t in (gone, node["tracks"][0]))


def _stops(mgr, within: float = 6.0) -> float:
    """The node's stop as it lets the player go, its output gone already
    (main._stop_playback), and how long it took."""
    began = time.monotonic()
    mgr.persist_owed()
    tracker.stop(within)
    return time.monotonic() - began


def test_what_is_still_owed_is_tried_once_more_at_the_stop(node, monkeypatch, caplog):
    """The database is back and nobody has said so yet, the files listener
    between two of its tries: the debt went with the process, and the track
    streamed in full once more after the start."""
    mgr, t, taken, tried = node["mgr"], node["tracks"], demo.transaction, []

    def away(*_a, **_kw):
        tried.append(1)
        raise AWAY[0]
    monkeypatch.setattr(demo, "transaction", away)
    for track in t[:2]:
        demo.mark_consumed(track, "youtube")
        assert tracker.written(5)
    known = len(tried)
    assert _stops(mgr) < 1 and len(tried) == known + 1 and _ledger(node) == []      # away still: tried once
    monkeypatch.setattr(demo, "transaction", taken)
    assert _stops(mgr) < 5
    assert sorted(_ledger(node)) == sorted((track, "youtube") for track in t[:2]) and demo._owed == {}
    assert "not written within the stop's bound" not in caplog.text


def test_a_database_that_neither_answers_nor_refuses_holds_the_stop_no_longer_than_its_bound(node, monkeypatch, caplog):
    held, taken = threading.Event(), demo.transaction

    def hangs(*a, **kw):
        assert held.wait(10)
        return taken(*a, **kw)
    monkeypatch.setitem(demo._owed, node["tracks"][0], "youtube")
    monkeypatch.setattr(demo, "transaction", hangs)
    try:
        assert 0.3 <= _stops(node["mgr"], 0.3) < 1.3
        assert "1 other write(s)" in caplog.text and "a spent demo listen" in caplog.text
    finally:
        held.set()
        assert tracker.written(10)


def test_the_files_listeners_connect_writes_what_is_owed(node, monkeypatch):
    from playback import manager as manager_mod
    t = node["tracks"]
    monkeypatch.setitem(demo._owed, t[0], "youtube")
    monkeypatch.setattr(manager_mod.manager, "rebind_files", lambda: None)
    assert manager_mod._files_listener.on_connect is manager_mod._files_heard
    manager_mod._files_heard()
    assert tracker.written(5) and demo._owed == {} and demo.consumed(t) == {t[0]}


def _no_answer(monkeypatch, where, told=None):
    """The ledger that admits a fetch (`gate`), or the look for the slot's
    links before it (`resolve`), meets no database — once the event `told` is
    set, where given. Returns who asked, and what makes it answer again."""
    import routers.player as player
    module, name = {"gate": (demo, "db_query"), "resolve": (player, "_resolve_waterfall")}[where]
    asked, answers = [], getattr(module, name)

    def away(*_):
        assert told is None or told.wait(10)
        asked.append(threading.current_thread().name)
        raise AWAY[where == "gate"]
    monkeypatch.setattr(module, name, away)
    return asked, lambda: monkeypatch.setattr(module, name, answers)


TO_COME = {"kind": "pending", "unanswered": True}


@pytest.mark.parametrize("where", ["gate", "resolve"])
def test_a_slot_ahead_that_got_no_answer_comes_at_the_queues_next_look(node, fake, monkeypatch, where):
    """The ledger not read said "couldn't be fetched" of a track nobody asked
    for, and a resolve that broke was made anew at every tick. Nothing is
    fetched past the gate; the slot is to come, no tick asks about it, and
    the queue's next move does."""
    mgr, prov, t = node["mgr"], node["prov"], node["tracks"]
    asked, answers = _no_answer(monkeypatch, where)
    b = node["attach"]([_item("E:/Music/NW/01.flac", 1), _item("E:/Music/NW/02.flac", 2), _streamed(t[1], 3)])
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("position", 0) > 0, 10.0)
    mgr.lane.look()
    assert _wait(lambda: mgr.queue.item_at(3).play == TO_COME, 5.0)
    assert prov.fetches == {} and _row(mgr, 3)["state"] == "waiting", _row(mgr, 3)
    known = len(asked)
    _polls(fake, 4)
    mgr.lane.maintain()
    assert len(asked) == known and mgr.queue.item_at(3).play == TO_COME
    answers()
    assert b.select(2)                              # the playhead moves
    assert _wait(lambda: _row(mgr, 3)["state"] == "ready", 10.0), _row(mgr, 3)
    assert prov.fetches == {t[1]: 1}


@pytest.mark.parametrize("where", ["gate", "resolve"])
def test_hqplayer_reaches_a_slot_that_got_no_answer_and_plays_it(node, fake, monkeypatch, where):
    """The track before it ends: HQPlayer's playlist ends there too, its own
    slot moves nowhere — the start that then waits for the stream asks."""
    mgr, prov, t = node["mgr"], node["prov"], node["tracks"]
    asked, answers = _no_answer(monkeypatch, where)
    b = node["attach"]([_item("E:/Music/NW/01.flac", 1), _streamed(t[1], 2)])
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("position", 0) > 0, 10.0)
    assert _wait(lambda: mgr.queue.item_at(2).play == TO_COME, 5.0)
    answers()
    with fake._lock:
        fake.position = fake.length - 3
    assert _wait(lambda: mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("state") == "playing", 30.0), mgr._latest_status
    assert prov.fetches == {t[1]: 1}


@pytest.mark.parametrize("where", ["gate", "resolve"])
def test_hqplayers_answer_to_a_failed_slot_asks_nobody_again(node, fake, monkeypatch, where):
    """The slot a start waits on fails, HQPlayer's playlist takes a step past
    it, and a step's end looks at the queue: with a database that is there and
    refuses, the slot was asked about by its own echo, round and round. A
    press on it asks again, wherever the failures took the playhead."""
    mgr, t = node["mgr"], node["tracks"]
    asked, answers = _no_answer(monkeypatch, where)
    b = node["attach"]([_streamed(t[0], 1), _streamed(t[1], 2)])
    mgr.before_start(b, 1)
    b.select(1)
    assert _wait(lambda: (_row(mgr, 1) or {}).get("state") == "failed", 10.0), mgr.slots_message()
    _polls(fake, 6)
    known = len(asked)
    assert known <= 8, known
    _polls(fake, 6)
    assert len(asked) == known, (known, len(asked))
    answers()
    mgr.before_start(b, 1)
    b.select(1)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing", 30.0), mgr._latest_status


class _Browser:
    """The browser output with a tab, which sends no word while its element
    waits at the address it was given (`answered`): nothing sounds."""

    def __init__(self, node, monkeypatch, items):
        import media_urls
        import routers.settings as settings_router
        from playback.browser_backend import BrowserBackend
        from test_browser_output import Tab
        monkeypatch.setattr(settings_router, "_read", lambda key: None)
        monkeypatch.setattr(media_urls, "signed_media_url", lambda kind, ident, q=None: f"/m/{kind}/{ident}")
        self.mgr, self.told = node["mgr"], threading.Event()
        mgr = self.mgr
        monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
        mgr.queue.replace(items)
        self.b = mgr._active = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
        self.b.start()
        mgr._reresolve(self.b)
        self.tab = Tab(types.SimpleNamespace(b=self.b)).attach()

    def press(self, slot):
        """`told` once the tab has its load: a database that refuses at once
        may answer before the start stands."""
        self.told.clear()
        self.mgr.before_start(self.b, slot)
        self.b.select(slot)
        self.told.set()

    def answered(self, slot, then=lambda: None):
        """What the element's request for `slot`'s stream comes to, `then`
        done while it is held; where nothing comes the tab says so."""
        import asyncio
        track = self.mgr.queue.item_at(slot).track_id

        async def request():
            held = asyncio.ensure_future(self.b.stream_of(track))
            await asyncio.sleep(0.01)
            await asyncio.to_thread(then)
            return await asyncio.wait_for(held, 10)
        url = asyncio.run(request())
        if url is None:
            load = [d for d in self.tab.told if d["cmd"] == "load"][-1]
            next_ = self.tab.post("failed", slot, 0.0, media=load["media"])
            self.tab.told += [next_["directive"]] if next_ else []
        return url

    def says(self):
        st = self.mgr.latest_status
        return st.get("state"), st.get("track_index")


@pytest.fixture
def browser(node, monkeypatch):
    made = []

    def make(items):
        made.append(_Browser(node, monkeypatch, items))
        return made[-1]
    yield make
    for one in made:
        one.b._cancel_grace()


@pytest.mark.parametrize("where", ["gate", "resolve"])
def test_a_start_whose_stream_got_no_answer_from_a_database_that_is_there_fails(node, browser, monkeypatch, where):
    """No reconnect to come and no tick of a silent tab: the start read
    "loading" for good. It is said, as any fetch that failed, and the
    person's next press asks again."""
    mgr, t = node["mgr"], node["tracks"]
    one = browser([_streamed(t[0], 1)])
    asked, answers = _no_answer(monkeypatch, where, one.told)
    one.press(1)
    assert one.answered(1) is None
    assert _row(mgr, 1)["state"] == "failed" and one.says()[0] == "stopped", mgr.latest_status
    assert mgr.latest_status["error"], mgr.latest_status
    known = len(asked)
    mgr.lane.maintain()
    assert len(asked) == known
    answers()
    one.press(1)
    assert one.answered(1) and one.says() == ("loading", 1), mgr.latest_status
    assert _row(mgr, 1)["state"] == "ready" and node["prov"].fetches == {t[0]: 1}


def test_a_queue_of_streams_with_no_answer_ends(node, browser, monkeypatch):
    """Each slot the failed start moves on to is asked about once, and the
    queue comes to its end: no start left waiting."""
    mgr, t = node["mgr"], node["tracks"]
    one = browser([_streamed(t[0], 1), _streamed(t[1], 2)])
    asked, _ = _no_answer(monkeypatch, "gate", one.told)
    one.press(1)
    assert one.answered(1) is None and one.says() == ("loading", 2)
    assert one.answered(2) is None and one.says()[0] == "stopped"
    assert [_row(mgr, n)["state"] for n in (1, 2)] == ["failed", "failed"] and node["prov"].fetches == {}
    assert len(asked) <= 4


@pytest.mark.parametrize("where", ["gate", "resolve"])
def test_a_start_waits_for_a_database_that_is_away_and_goes_when_it_is_back(node, browser, monkeypatch, where):
    """The files listener's connection is lost, so its return is the event:
    the start waits for it, asked about not once meanwhile."""
    from playback import manager as manager_mod
    mgr, t = node["mgr"], node["tracks"]
    monkeypatch.setattr(manager_mod._files_listener, "_down", True)
    one = browser([_streamed(t[0], 1), _streamed(t[1], 2)])
    asked, answers = _no_answer(monkeypatch, where, one.told)
    one.press(1)

    def back():
        assert _wait(lambda: mgr.queue.item_at(1).play == TO_COME, 5.0), mgr.queue.item_at(1).play
        assert one.says() == ("loading", 1), mgr.latest_status
        known = len(asked)
        for _ in range(3):
            mgr.lane.maintain()
        assert len(asked) == known and one.says() == ("loading", 1)
        answers()
        manager_mod._files_listener._down = False
        manager_mod._files_heard()
    assert one.answered(1, back)
    assert one.says() == ("loading", 1) and _row(mgr, 1)["state"] == "ready"
    assert _wait(lambda: _row(mgr, 2)["state"] == "ready", 10.0) and node["prov"].fetches == {t[0]: 1, t[1]: 1}


def test_an_outputs_read_of_a_landed_stream_asks_the_ledger_again_and_no_tick_does(node, fake, monkeypatch):
    """Its bytes dropped, their fetch met no database: each read of the
    output's was refused with that old answer till the queue was looked at.
    The failure told is no look, nor does a tick ask."""
    mgr, prov, t, proxy = node["mgr"], node["prov"], node["tracks"], node["proxy"]
    looks, look = [], mgr.lane.look
    monkeypatch.setattr(mgr.lane, "look", lambda *a, **kw: (look(*a, **kw), looks.append(a)))
    b = node["attach"]([_item("E:/Music/NW/01.flac", 1), _streamed(t[1], 2)])
    looks.clear()
    assert b.select(1)
    assert _wait(lambda: (_row(mgr, 2) or {}).get("state") == "ready", 10.0)
    assert _wait(lambda: len(looks) == 2, 10.0)     # the first plays, the second is in HQPlayer's list
    asked, answers = _no_answer(monkeypatch, "gate")
    token = mgr.queue.item_at(2).play["token"]
    assert proxy.enforce_budget(set(), [], 0) > 0
    assert proxy.wait_ready(token, 5).error
    for _ in range(3):
        known = len(asked)
        assert proxy.wait_ready(token, 5, front=True).error and len(asked) == known + 1
        _polls(fake, 4)
        mgr.lane.maintain()
        assert len(asked) == known + 1 and _row(mgr, 2)["state"] == "waiting", _row(mgr, 2)
    answers()
    assert proxy.wait_ready(token, 5, front=True).audio is not None
    assert _wait(lambda: _row(mgr, 2)["state"] == "ready", 5.0) and prov.fetches == {t[1]: 2}


def test_a_stream_fetched_again_with_no_answer_is_to_come_too(node, fake, monkeypatch):
    """Its bytes dropped by the budget, the ledger away as they are fetched
    again: its row read failed for good, whatever the queue did after."""
    mgr, prov, t, proxy = node["mgr"], node["prov"], node["tracks"], node["proxy"]
    b = node["attach"]([_item("E:/Music/NW/01.flac", 1), _streamed(t[1], 2)])
    assert b.select(1)
    assert _wait(lambda: (_row(mgr, 2) or {}).get("state") == "ready", 10.0)
    asked, answers = _no_answer(monkeypatch, "gate")
    assert proxy.enforce_budget(set(), [], 0) > 0
    mgr.lane.look()
    assert _wait(lambda: asked, 5.0) and _wait(lambda: _row(mgr, 2)["state"] == "waiting", 5.0), _row(mgr, 2)
    known = len(asked)
    mgr.lane.maintain()
    assert len(asked) == known
    answers()
    mgr.lane.look()
    assert _wait(lambda: _row(mgr, 2)["state"] == "ready", 10.0), _row(mgr, 2)
    assert prov.fetches == {t[1]: 2}
