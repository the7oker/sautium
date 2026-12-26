"""What opens here changes under an HQPlayer that plays (PI-NODE-2D §3.3): the
music folder goes, or comes back, and every slot's way in is read again
(PlaybackManager.reach_changed) — the entry HQPlayer plays, holds paused or
is waited on for is never stopped, restarted or handed again; what lies
before it is the past, and what lies behind it follows: the playlist's tail
is made the queue's, ending before the first slot whose stream is still to
come. On the fake HQPlayer of test_hqp_backend with the REAL
playback.substitute.native_plays — the owner's album as rows of a throwaway
PostgreSQL built from the migrations, the folder's state the scanner's
recorded answer set directly (no look at a disk) and told to the manager as
its event is — and the lane fed by a provider on no network. And the node
restarting under an HQPlayer that plays on, or not: what of the queue and of
where its listen stopped the start keeps (B-353)."""

import logging
import sys
import threading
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

from test_hqp_backend import (_QUESTIONS, _attach, _fresh_links, _queue_stays_in_memory, _quick_polls,  # noqa: E402,F401
                              _routes_on, _seen, _wait, fake, listens)
from test_hqp_horizon import _Held  # noqa: E402
from test_roon_coexistence import FakeRoon, _from_node  # noqa: E402

from hqplayer_client import PlaybackState  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback.hqp_backend import HqpBackend  # noqa: E402
from playback import tracker  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem, items_for_media_ids  # noqa: E402
from playback.substitute import native_plays as _native_plays  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming.base import TrackQuery  # noqa: E402

PLAYING, PAUSED, STOPPED = (int(PlaybackState.PLAYING), int(PlaybackState.PAUSED),
                            int(PlaybackState.STOPPED))
FILES = [f"file:///E:/Music/NW/0{i}.flac" for i in (1, 2, 3, 4)]
# What stops, restarts or hands again the entry HQPlayer reads
_CUTS = {"Stop", "PlaylistClear", "SelectTrack", "Play", "Seek", "Next", "Previous"}


@pytest.fixture
def node(fake, listens, scratch_dsn, monkeypatch, caplog):
    """The owner's album "Night Walks", four files under the music folder
    (the fake's: stored as E:/Music/NW/0n.flac, handed to an HQPlayer on this
    machine by path), read by the real native_plays; a manager whose lane
    feeds the fake's media proxy from a provider that holds every fetch until
    the test lets it go. `gone(flag)` records what the node knows of its
    music folder and tells the manager, as the record's own event does."""
    import db_pool
    import routers.player as player
    import scanner
    from playback import manager as manager_mod
    from playback import substitute
    caplog.set_level(logging.INFO, logger="playback")       # what the node did, beside a failure
    monkeypatch.setattr(substitute, "native_plays", _native_plays)
    assert _wait(lambda: all(not look.looking and not look.wanted for look in list(scanner._looks.values())))
    monkeypatch.setattr(scanner, "_looks", {})
    pool = psycopg2.pool.ThreadedConnectionPool(1, 6, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("TRUNCATE tracks, albums, artists, hqp_endpoints, user_settings CASCADE")
    artist, album = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hidden Orchestra')", (artist,))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Night Walks')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, 'E:/Music/NW') RETURNING id",
                (album,))
    variant = cur.fetchone()[0]
    files, tracks = [], []
    for i in (1, 2, 3, 4):
        t = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Owned {i}"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (t, artist))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                    "sample_rate, bit_depth, duration_seconds, track_number) "
                    "VALUES (%s, %s, %s, 'FLAC', 44100, 16, 300, %s) RETURNING id",
                    (t, variant, f"E:/Music/NW/0{i}.flac", i))
        files.append(cur.fetchone()[0])
        tracks.append(t)

    prov = _Held()
    proxy = streaming_service._proxy
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: True)
    monkeypatch.setattr(streaming_service, "providers_preferred", lambda: [prov])
    monkeypatch.setattr(streaming_service, "providers_registered", lambda: True)
    monkeypatch.setattr(player, "_phantom_track_query", lambda tid, album_id=None: TrackQuery(
        artist="Hidden Orchestra", title=tid, album="Night Walks", duration=300.0, track_id=tid,
        album_id=album_id))
    monkeypatch.setattr(player, "_resolve_waterfall", lambda queries: [[(prov, None)] for _ in queries])
    monkeypatch.setattr(player, "_refused_code", lambda tid: None)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    monkeypatch.setattr(proxy, "track_ready_hooks", [lambda e: mgr.stream_landed(e.token, e.reshaped)])
    monkeypatch.setattr(proxy, "track_failed_hooks", [lambda e: mgr.stream_failed(e.token)])
    monkeypatch.setattr(proxy, "state_hooks", [])
    mgr.lane.attach(proxy)

    def gone(flag: bool, *, told: bool = True) -> None:
        scanner._look_of("E:/Music").unreachable = flag
        if told:
            mgr.reach_changed()

    backends: list = []

    def attach(items: list):
        mgr.queue.replace(items)
        backends.append(_attach(mgr))
        return backends[-1]

    yield {"mgr": mgr, "prov": prov, "files": files, "tracks": tracks, "gone": gone, "attach": attach,
           "monkeypatch": monkeypatch, "cur": cur, "backends": backends}
    prov.land(*tracks, "stream-5")
    for b in backends:
        b.shutdown()
    conn.close()
    pool.closeall()


def _sent(fake, since: int) -> list:
    """What HQPlayer received since `since` (a length of fake.received), the
    node's questions aside, in order."""
    return [(c, a) for _port, c, a in fake.received[since:] if c not in _QUESTIONS]


def _cuts(fake, since: int) -> list:
    return [c for c, _ in _sent(fake, since) if c in _CUTS]


def _settled(fake, ticks: int = 3) -> None:
    k = len(fake.commands)
    assert _wait(lambda: sum(1 for c, _ in fake.commands[k:] if c == "Status") >= ticks)


def _kinds(items: list) -> list:
    return [it.opener()["kind"] for it in items]


def _plays_slot_2_of_his_files(node, fake, state: str):
    """HQPlayer plays — or holds paused — slot 2 of the owner's four files."""
    mgr = node["mgr"]
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES), fake.playlist
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    if state == "paused":
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused"), mgr._latest_status
    return mgr, b, items


def _plays_slot_2_as_a_stream(node, fake, state: str):
    """The folder is gone: HQPlayer plays — or holds paused — slot 2 of the
    owner's album as a stream, slot 1's landed before it, slots 3 and 4
    still to come."""
    mgr, prov, t = node["mgr"], node["prov"], node["tracks"]
    node["gone"](True, told=False)
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    prov.land(t[0], t[1])
    assert _wait(lambda: len(fake.playlist) == 2 and all("/preview/" in u for u in fake.playlist)), fake.playlist
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    if state == "paused":
        assert b.pause()
        assert _wait(lambda: mgr._latest_status.get("state") == "paused"), mgr._latest_status
    return mgr, b, items


def _moves_on(fake, mgr, b, slot: int) -> None:
    """HQPlayer plays the entry it reads out and moves on by itself — at
    rest on no entry for two status reads between the two, as Desktop is
    (the tail, the next one's build). The tap that started the entry is
    watched no more by then: its advance is watched as one (HqpBackend.
    _advance watches one attempt at a time)."""
    assert _wait(lambda: b._attempt is None, timeout=30)
    with fake._lock:
        fake.advance_polls = 2
        fake.position = fake.length - 2
    assert _wait(lambda: fake.state == PLAYING and mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == slot, timeout=15), (
        mgr._latest_status.get("state"), mgr._latest_status.get("track_index"), fake.state, fake.track,
        fake.playlist, [c for _p, c, _a in fake.received if c not in _QUESTIONS][-12:])


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_the_folder_going_never_stops_the_entry_hqplayer_plays(node, fake, state):
    """A1 (b): the folder goes while HQPlayer plays slot 2 of 4 of the
    owner's files (or holds it paused). The node sends no Stop, no clear and
    no start, and the entry it reads is as it was; the slot keeps its way in
    until HQPlayer leaves it. Slot 1 is the past. Slots 3 and 4, streams to
    come now, end the playlist behind the entry it reads; a landing there is
    an append behind it, and when HQPlayer moves on by itself the slot it
    left is read — nothing rebuilt."""
    mgr, b, items = _plays_slot_2_of_his_files(node, fake, state)
    prov, t = node["prov"], node["tracks"]
    busy = PLAYING if state == "playing" else PAUSED
    n = len(fake.received)
    node["gone"](True)
    assert _wait(lambda: fake.playlist == FILES[:2]), fake.playlist
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (busy, 2), (_sent(fake, n), fake.state, fake.track)
    assert [c for c, _ in _sent(fake, n)] == ["PlaylistRemove"] * 2
    assert _kinds(items) == ["pending", "file", "pending", "pending"] and mgr._reach_owed is items[1]
    assert b._mirror == "tail" and b._horizon is items[2] and b.healthy()
    if state == "paused":
        return
    prov.land(t[2])                                     # slot 3's stream: an append behind the playing entry
    assert _wait(lambda: len(fake.playlist) == 3 and "/preview/" in fake.playlist[2]), fake.playlist
    _moves_on(fake, mgr, b, 3)                             # HQPlayer leaves slot 2: its way in is read then
    assert _wait(lambda: items[1].opener()["kind"] == "pending" and mgr._reach_owed is None), _kinds(items)
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (PLAYING, 3), _sent(fake, n)
    assert [c for c, _ in _sent(fake, n)] == ["PlaylistRemove"] * 2 + ["PlaylistAdd"]


def test_the_folder_going_and_coming_back_under_one_track_leaves_the_playlist_as_it_was(node, fake):
    """Pulled and plugged back while slot 2 plays: the tail goes, then comes
    back as the files it was — the playlist left a tail mirror by the first
    change follows the second too — and the entry HQPlayer plays is never
    touched; in step again, and nothing owed."""
    mgr, b, items = _plays_slot_2_of_his_files(node, fake, "playing")
    n = len(fake.received)
    node["gone"](True)
    assert _wait(lambda: fake.playlist == FILES[:2]) and b._mirror == "tail", (fake.playlist, b._mirror)
    node["gone"](False)
    assert _wait(lambda: fake.playlist == FILES), fake.playlist
    _settled(fake)
    assert [c for c, _ in _sent(fake, n)] == ["PlaylistRemove"] * 2 + ["PlaylistAdd"] * 2
    assert (fake.state, fake.track) == (PLAYING, 2) and _kinds(items) == ["file"] * 4
    assert b._mirror == "step" and b._horizon is None and mgr._reach_owed is None


def test_the_folder_going_on_a_node_that_streams_nothing_leaves_what_plays_and_says_the_rest(node, fake):
    """The same where nothing streams (Nano, the streaming library off): the
    entry HQPlayer plays is untouched, the tail behind it is gone from its
    playlist, and each row behind says why it does not play here."""
    node["monkeypatch"].setattr(streaming_service, "is_enabled", lambda: False)
    mgr, b, items = _plays_slot_2_of_his_files(node, fake, "playing")
    n = len(fake.received)
    node["gone"](True)
    assert _wait(lambda: fake.playlist == FILES[:2]), fake.playlist
    assert _wait(lambda: all(b.gap(it) is not None for it in items[2:])), _kinds(items)
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (PLAYING, 2), _sent(fake, n)
    assert [bool(r.get("gap")) for r in mgr.playlist()["tracks"]][1:] == [False, True, True]


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_the_folder_coming_back_never_restarts_the_stream_hqplayer_plays(node, fake, state):
    """A1 (a): the folder comes back while HQPlayer plays slot 2 as a stream
    (or holds it paused). The stream plays on — no Stop, no restart on the
    file — and slots 3 and 4, files again, are handed as files behind it;
    when HQPlayer moves on to slot 3 by itself, slot 2 is its file again,
    nothing rebuilt."""
    mgr, b, items = _plays_slot_2_as_a_stream(node, fake, state)
    busy = PLAYING if state == "playing" else PAUSED
    streamed = list(fake.playlist)
    n = len(fake.received)
    node["gone"](False)
    assert _wait(lambda: fake.playlist == streamed + FILES[2:]), fake.playlist
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (busy, 2), (_sent(fake, n), fake.state, fake.track)
    assert [c for c, _ in _sent(fake, n)] == ["PlaylistAdd"] * 2
    assert _kinds(items) == ["file", "proxy", "file", "file"] and mgr._reach_owed is items[1]
    assert b._mirror == "tail" and b._horizon is None and b.healthy()
    if state == "paused":
        return
    _moves_on(fake, mgr, b, 3)
    assert _wait(lambda: items[1].play is None and mgr._reach_owed is None), _kinds(items)
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (PLAYING, 3), _sent(fake, n)
    assert [c for c, _ in _sent(fake, n)] == ["PlaylistAdd"] * 2 and fake.playlist == streamed + FILES[2:]


def test_the_folder_coming_back_under_a_start_that_waits_starts_it_on_its_file(node, fake):
    """A start waits on slot 1's stream (Now Playing "loading" it), HQPlayer
    at rest on an empty playlist; the folder comes back. A slot nothing
    sounds yet is held by nothing: its file is its way in again, and the
    start that waited goes on the file — the stream is never waited for,
    and what HQPlayer is handed is the owner's four files."""
    mgr, t = node["mgr"], node["tracks"]
    node["gone"](True, told=False)
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: _kinds(items) == ["pending"] * 4 and fake.playlist == [])
    assert b.select(1)
    assert _wait(lambda: (mgr._latest_status.get("state"), mgr._latest_status.get("track_index")) == ("loading", 1))
    n = len(fake.received)
    node["gone"](False)
    assert _wait(lambda: fake.state == PLAYING and fake.track == 1 and fake.playlist == FILES), (
        fake.playlist, _sent(fake, n))
    assert _kinds(items) == ["file"] * 4
    assert _wait(lambda: (mgr._latest_status.get("state"), mgr._latest_status.get("track_index")) == ("playing", 1))
    assert not any("/preview/" in a.get("uri", "") for _, a in _sent(fake, n)), _sent(fake, n)


def test_the_folder_going_under_a_start_that_waits_leaves_what_hqplayer_plays_meanwhile(node, fake):
    """HQPlayer plays slot 1 of the owner's files while a tap on a streamed
    slot waits for its stream — the status names the slot that waits, not
    the one that sounds. The folder goes: the entry HQPlayer plays is
    untouched all the same, whatever way in its slot has by now, and the
    start that waits goes when its stream lands."""
    mgr, prov = node["mgr"], node["prov"]
    items = items_for_media_ids(node["files"]) + [QueueItem(
        track_id=str(uuid.uuid4()), media_file_id=None, source={"kind": "track"}, title="Stream 5",
        artist="Hidden Orchestra", album="Dawn Chorus", duration_seconds=300.0)]
    prov.gates[items[4].track_id] = prov.gate("stream-5")
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES), fake.playlist
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing" and mgr._latest_status.get("track_index") == 1
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    assert b.select(5, items[4].track_id)
    assert _wait(lambda: (mgr._latest_status.get("state"), mgr._latest_status.get("track_index")) == ("loading", 5))
    n = len(fake.received)
    node["gone"](True)
    assert _wait(lambda: fake.playlist == FILES[:1]), fake.playlist
    _settled(fake)
    assert _cuts(fake, n) == [] and (fake.state, fake.track) == (PLAYING, 1), _sent(fake, n)
    assert b._parked is not None and b._parked.item is items[4]
    prov.land("stream-5")                               # the tap's own start: its landing takes the queue to HQPlayer
    assert _wait(lambda: fake.state == PLAYING and mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 5, timeout=15), (mgr._latest_status, fake.playlist)


def test_a_new_order_around_a_slot_owed_its_reading_plays_it_on_as_it_was(node, fake, monkeypatch):
    """The folder went while slot 1 plays: it keeps its way in, owed its
    reading. A new order that needs HQPlayer's playlist rebuilt around the
    playing slot (the protocol has no insert) reads every other slot again
    and that one not: it plays on at its second as the file it was — read
    under it, a stream still to come, it was not started at all — and is
    owed its reading still."""
    mgr, t = node["mgr"], node["tracks"]
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES), fake.playlist
    assert b.select(1)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing" and mgr._latest_status.get("track_index") == 1
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    player_router = _routes_on(monkeypatch, mgr)
    node["gone"](True)
    assert _wait(lambda: fake.playlist == FILES[:1]), fake.playlist
    assert b._mirror == "step" and mgr._reach_owed is items[0]
    with fake._lock:
        fake.takes_seek = True
    n = len(fake.received)
    assert player_router.reorder(player_router.ReorderRequest(order=[t[1], t[0], t[2], t[3]]))["ok"]
    assert _wait(lambda: fake.state == PLAYING and mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2, timeout=15), (fake.playlist, mgr._latest_status)
    _settled(fake)
    sent = [c for c, _ in _sent(fake, n)]
    assert sent[0] == "Stop" and "SelectTrack" in sent, sent          # rebuilt around it
    assert fake.playlist == FILES[:1] and (fake.state, fake.track) == (PLAYING, 1)
    assert _kinds(items) == ["file", "pending", "pending", "pending"] and mgr._reach_owed is items[0]


def test_what_opens_here_changing_sends_a_shared_hqplayer_nothing(node, fake):
    """Another controller holds HQPlayer: the queue is the queue's alone
    there, and the folder going or coming back sends HQPlayer nothing —
    every slot's way in is read all the same."""
    mgr = node["mgr"]
    fake.raw_streams = "uri"
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES), fake.playlist
    other = FakeRoon(fake.port, fake.world.clock)
    try:
        other.play_track()
        assert _wait(lambda: b._taken() and mgr._latest_status.get("source") == "external", 15)
        left = (fake.state, fake.track, list(fake.playlist))
        n = len(fake.received)
        node["gone"](True)
        _settled(fake)
        assert _kinds(items) == ["pending"] * 4
        node["gone"](False)
        _settled(fake)
        assert _kinds(items) == ["file"] * 4
        assert _from_node(fake, n, other) == [] and (fake.state, fake.track, fake.playlist) == left
    finally:
        other.close()


def test_a_stopped_hqplayer_takes_the_queue_afresh_when_what_opens_here_changes(node, fake):
    """At rest, nothing sounding and no start waiting, HQPlayer takes the
    queue afresh as before: emptied while every slot is a stream to come,
    the four files again when the folder is back."""
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES and b._before), fake.playlist     # handed over, and read at rest
    n = len(fake.received)
    node["gone"](True)
    assert fake.playlist == [] and [c for c, _ in _sent(fake, n)] == ["Stop", "PlaylistClear"]
    n = len(fake.received)
    node["gone"](False)
    assert fake.playlist == FILES and [c for c, _ in _sent(fake, n)] == ["Stop"] + ["PlaylistAdd"] * 4
    assert fake.state == STOPPED


def test_a_read_the_lane_raced_writes_nothing_until_it_is_read_again_whole(node, fake):
    """B-334: the folder is back while the lane still names, slot by slot,
    the streams it resolved when the folder went — the read of the ways in
    met slot 4's naming. A read any slot of which changed meanwhile is
    written nowhere and made again, whole: the queue never holds a change
    its output has not heard. Written in part — slots 1-3 files, the output
    told only after slot 4's second read — HQPlayer's poller read its
    horizon's slot, a file again, as a landing whose append was missed and
    appended slots 1-3; the change came after, and Stop and the queue
    afresh behind those three adds."""
    mgr, monkeypatch = node["mgr"], node["monkeypatch"]
    items = items_for_media_ids(node["files"])
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == FILES and b._before), fake.playlist     # handed over, and read at rest
    proxy, tracks = streaming_service._proxy, node["tracks"]
    at_4, read, named = threading.Event(), threading.Event(), threading.Event()
    mint, swap = proxy.mint, mgr.queue.swap_play

    def mints_slot_4_once_read(query, chain):
        # outside the lane's lock, which the folder's own change takes too
        if query.track_id == tracks[3]:
            at_4.set()
            assert read.wait(10)
        return mint(query, chain)

    def swaps(item, expected, play, **kw):
        took = swap(item, expected, play, **kw)
        if item is items[3] and (play or {}).get("token"):
            named.set()
        return took
    monkeypatch.setattr(proxy, "mint", mints_slot_4_once_read)
    monkeypatch.setattr(mgr.queue, "swap_play", swaps)
    n = len(fake.received)
    node["gone"](True)
    assert fake.playlist == [] and [c for c, _ in _sent(fake, n)] == ["Stop", "PlaylistClear"]
    assert at_4.wait(10) and all((it.play or {}).get("token") for it in items[:3]), [it.play for it in items]

    real, reads = mgr._read_reach, []

    def read_reach(*args):
        got = real(*args)
        reads.append(got[1][0])         # the read's number
        if len(reads) == 1:
            read.set()                  # slot 4 named under this read
            assert named.wait(10)
        elif len(reads) == 2:
            fake.world.reads(1)         # a pass of HQPlayer's poller between the two reads
        return got
    monkeypatch.setattr(mgr, "_read_reach", read_reach)
    n = len(fake.received)
    node["gone"](False)
    assert len(reads) == 2 and _kinds(items) == ["file"] * 4, (reads, _kinds(items))
    sent = [" ".join([c, a.get("uri", "").rsplit("/", 1)[-1], a.get("clear", "")]).strip() for c, a in _sent(fake, n)]
    assert fake.playlist == FILES and [c for c, _ in _sent(fake, n)] == ["Stop"] + ["PlaylistAdd"] * 4, sent
    assert fake.state == STOPPED


def test_a_read_a_failing_resolve_raced_is_read_again_without_setting_another_off(node, fake):
    """A resolve that fails at once (a provider's bug) leaves its slots to
    come, the one Play would start said as failed; a read of the ways in it
    raced is read again before any mutation is taken for it. Taken, its end
    looked at the lane's window and started the same resolve, which failed
    while the next read was out, and so on, read after read (SUITE-FLAKES-2
    review, M1). The lane looks at its window here only where a mutation ends
    or Play is pressed (a status does too: held off), and a resolve fails
    only once the read it is to race has read. The start said as failed makes
    HQPlayer's side take a step, on a thread of its own, and that step's end
    looks once more: within the first read here, or the second is raced too."""
    from routers import player
    mgr, monkeypatch = node["mgr"], node["monkeypatch"]
    b = node["attach"](items_for_media_ids(node["files"]))
    assert _wait(lambda: fake.playlist == FILES and b._before), fake.playlist     # handed over, and read at rest
    lane, steps, let_fail, following = mgr.lane, [], threading.Event(), threading.local()
    let_fail.set()
    real_maintain, real_follows = lane.maintain, mgr._lane_follows

    def bug(queries):
        assert let_fail.wait(10)
        raise RuntimeError("a provider's bug")

    def all_failed():
        return not any((it.play or {}).get("resolving") for it in mgr.queue.snapshot())

    def maintain():
        if getattr(following, "on", False):
            real_maintain()

    def looks(look, **how):
        following.on = True
        try:
            look(**how)
        finally:
            following.on = False

    def lane_follows():
        looks(real_follows)
        if threading.current_thread().name == "hqp-horizon":
            steps.append(1)
    monkeypatch.setattr(player, "_resolve_waterfall", bug)
    monkeypatch.setattr(lane, "maintain", maintain)
    monkeypatch.setattr(mgr, "_lane_follows", lane_follows)
    node["gone"](True)
    assert _wait(lambda: _kinds(mgr.queue.snapshot()) == ["unplayable"] + ["pending"] * 3 and steps and all_failed()), \
        _kinds(mgr.queue.snapshot())

    real, reads = mgr._read_reach, []

    def read_reach(*args):
        assert len(reads) < 5, f"{len(reads)} reads, each raced by a resolve the one before set off"
        got = real(*args)
        reads.append(got[1][0])
        before = len(steps)
        if len(reads) == 1:
            looks(lane.look, failed=True)           # Play, pressed while the read is out
        let_fail.set()                  # what is under way fails now, the read made
        assert _wait(lambda: all_failed() and (len(reads) > 1 or len(steps) > before))
        let_fail.clear()
        return got
    monkeypatch.setattr(mgr, "_read_reach", read_reach)
    let_fail.clear()
    try:
        mgr.reach_changed()
    finally:
        let_fail.set()
    assert _wait(all_failed)
    assert len(reads) == 2, reads


# -- B-353: the node restarting under HQPlayer ---------------------------------------
#
# The queue is stored with where its listen stopped, and restored by the next
# start before HQPlayer is attached (init_from_settings' HQPlayer branch). A
# slot held at an HQPlayer (`hqp`) is stored as a file slot is. A stop kept
# while HQPlayer still sounded — a listen's start, the node's stop that lets
# it go untouched, HQPlayer unreachable — is open: HQPlayer plays on with no
# node, and the start keeps it only if HQPlayer's first word is a slot of
# ours playing. A stop HQPlayer's own word settled — a pause, a Stop, the
# queue's end, another controller taking it — stands.

HELD = [f"file:///D:/Library/NW/0{i}.flac" for i in (1, 2, 3)]


@pytest.fixture
def stored(node, monkeypatch):
    """The node whose queue is written when it is told to be: the write the
    debounce makes a second later is made at once."""
    monkeypatch.setattr(node["mgr"], "_schedule_persist", node["mgr"]._persist_queue)
    return node


def _held_files(node) -> list:
    """Three files HQPlayer holds in its own library (hqp_library.sync), at
    endpoint 7 — the fake's: their rows are there, as a sync left them (the
    restore reads every held slot against them, B-357)."""
    cur = node["cur"]
    cur.execute("INSERT INTO hqp_endpoints (id, name) VALUES (7, 'HQPlayerEmbedded')")
    cur.execute("SELECT album_id FROM album_variants LIMIT 1")
    album = cur.fetchone()[0]
    cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                "VALUES (%s, 'D:/Library/NW', 'hqplayer', 7) RETURNING id", (album,))
    variant = cur.fetchone()[0]
    items = []
    for i in (1, 2, 3):
        t = str(uuid.uuid4())
        path = f"D:/Library/NW/0{i}.flac"
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Held {i}"))
        cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, file_format, "
                    "duration_seconds, track_number) VALUES (%s, %s, %s, 'FLAC', 300, %s)", (t, variant, path, i))
        items.append(QueueItem(track_id=t, media_file_id=None,
                               source={"kind": "hqp", "path": path, "format": "FLAC", "endpoint": 7},
                               title=f"Held {i}", artist="Hidden Orchestra", album="Night Walks",
                               duration_seconds=300.0))
    return items


def _kept(node) -> dict:
    node["cur"].execute("SELECT value FROM user_settings WHERE key = 'player.queue'")
    row = node["cur"].fetchone()
    return row[0] if row else {}


def _plays_slot_2(node, fake, items, playlist):
    mgr = node["mgr"]
    b = node["attach"](items)
    assert _wait(lambda: fake.playlist == playlist), fake.playlist
    assert b.select(2)
    assert _wait(lambda: mgr._latest_status.get("state") == "playing"
                 and mgr._latest_status.get("track_index") == 2
                 and mgr._latest_status.get("position", 0) >= 2), mgr._latest_status
    return b


def _node_stops(node, *, cut: bool = False) -> None:
    """The node's process ends, HQPlayer left as it is: its stop lets the
    output go untouched and makes the write the debounce holds
    (main._stop_playback) — or, `cut`, the power goes: the output's words
    reach no one, nothing more is written."""
    mgr = node["mgr"]
    if cut:
        b, mgr._active = mgr._active, None
        b.shutdown()
        b._thread.join(10)            # its last word lands before the next process's memory
    else:
        mgr.activate(None, stop_old=False)
        mgr.persist_owed()


def _node_starts(node, monkeypatch):
    """Another process over the same database, the tracker's memory as a
    process starts with it: the stored queue restored, then HQPlayer
    attached."""
    from playback import manager as manager_mod
    for name, value in (("_play_session", None), ("_carried", False), ("_last_heard", None),
                        ("_sounding", False), ("_heard_open", False), ("_heard_owed", None)):
        monkeypatch.setattr(tracker, name, value, raising=False)
    fresh = PlaybackManager()
    monkeypatch.setattr(fresh, "_schedule_persist", fresh._persist_queue)
    monkeypatch.setattr(manager_mod, "manager", fresh)
    proxy = streaming_service._proxy
    monkeypatch.setattr(proxy, "track_ready_hooks", [lambda e: fresh.stream_landed(e.token, e.reshaped)])
    monkeypatch.setattr(proxy, "track_failed_hooks", [lambda e: fresh.stream_failed(e.token)])
    fresh.lane.attach(proxy)
    fresh._restore_persisted_queue()
    b = _attach(fresh)
    node["backends"].append(b)
    return fresh, b


def _said(mgr, state: str) -> dict:
    assert _wait(lambda: mgr._latest_status.get("state") == state), mgr._latest_status
    return mgr._latest_status


def test_a_queue_of_files_held_at_hqplayer_comes_back_with_its_stop(stored, fake, monkeypatch):
    """A queue of the files HQPlayer holds in its own library was stored as
    nothing: the start adopted what HQPlayer's playlist still held, or lost
    the queue with it. Kept as a file queue is, it comes back with its stop:
    a person's Stop at slot 2, the node restarted, HQPlayer too — its
    playlist gone — and the start gives it the queue again, at rest on the
    stop."""
    items = _held_files(stored)
    b = _plays_slot_2(stored, fake, items, HELD)
    assert b.stop()
    _said(stored["mgr"], "stopped")
    heard = _kept(stored)["heard"]
    assert (heard["slot"], heard["open"]) == (1, False) and heard["second"] >= 2, heard
    _node_stops(stored)
    fake.restart()
    fresh, _b = _node_starts(stored, monkeypatch)
    assert [it.track_id for it in fresh.queue.snapshot()] == [it.track_id for it in items]
    assert _wait(lambda: fake.playlist == HELD), fake.playlist
    _settled(fake)
    assert _said(fresh, "stopped").get("heard") == {"index": 2, "track_id": items[1].track_id,
                                                    "position": round(heard["second"], 2)}


def test_a_mixed_queue_keeps_its_held_files_and_a_stopped_hqplayer_takes_them_all(stored, fake,
                                                                                  monkeypatch):
    """His files and HQPlayer's own: the queue the start restored had the
    files alone, and an HQPlayer found stopped was given that — the held
    file gone from its playlist and the queue."""
    files = items_for_media_ids(stored["files"][:2])
    items = [files[0], _held_files(stored)[0], files[1]]
    stored["attach"](items)
    assert _wait(lambda: fake.playlist == [FILES[0], HELD[0], FILES[1]]), fake.playlist
    stored["mgr"]._schedule_persist()                # the write of the route that queued it
    assert [d["source"]["kind"] for d in _kept(stored)["items"]] == ["file", "hqp", "file"]
    _node_stops(stored)
    assert fake.state == STOPPED
    fresh, _b = _node_starts(stored, monkeypatch)
    assert [it.source["kind"] for it in fresh.queue.snapshot()] == ["file", "hqp", "file"]
    _settled(fake)
    assert fake.playlist == [FILES[0], HELD[0], FILES[1]]


def test_hqplayer_playing_on_through_the_restart_plays_the_restored_queue(stored, fake, monkeypatch):
    """What adopting HQPlayer's playlist gave a queue of its own files: the
    start restores the queue instead, and HQPlayer playing it on is judged
    in step — nothing sent that stops, clears or re-adds, the slot it plays
    and the stop on it, open as HQPlayer sounds."""
    items = _held_files(stored)
    _plays_slot_2(stored, fake, items, HELD)
    _node_stops(stored)
    assert _kept(stored)["heard"]["open"] is True
    n = len(fake.received)
    fresh, b = _node_starts(stored, monkeypatch)
    assert _wait(lambda: fresh._latest_status.get("state") == "playing"
                 and fresh._latest_status.get("track_index") == 2), fresh._latest_status
    _settled(fake)
    assert _cuts(fake, n) == [] and not [c for c, _ in _sent(fake, n) if c.startswith("Playlist")]
    assert fake.playlist == HELD and b._mirror == "step"
    slots = fresh.queue.snapshot()
    assert tracker.stop_in(slots)[0] == 1
    assert b.pause()
    _said(fresh, "paused")
    assert (_kept(stored)["heard"]["slot"], _kept(stored)["heard"]["open"]) == (1, False)


@pytest.mark.parametrize("end", ["the node's stop", "a cut"])
def test_an_open_stop_hqplayer_is_found_stopped_past_is_gone_at_the_start(stored, fake, monkeypatch, end):
    """HQPlayer played slot 2 as the node went — its stop let it go
    untouched, or the power went while the listen's start was the last
    stop kept — and played on with no node: by the next start it had
    stopped, past the stop or at a place no word of it was heard. The stop
    is gone: the session pages say Play, never a Resume at a place HQPlayer
    went past."""
    items = items_for_media_ids(stored["files"])
    _plays_slot_2(stored, fake, items, FILES)
    played = stored["mgr"]._latest_status["position"]
    _node_stops(stored, cut=end == "a cut")
    heard = _kept(stored)["heard"]
    assert (heard["slot"], heard["open"]) == (1, True), heard
    # the cut keeps the listen's start; the node's stop the second it let HQPlayer go at
    assert heard["second"] <= played if end == "a cut" else heard["second"] >= played, (heard, played)
    with fake._lock:
        fake.state, fake.track, fake.position = STOPPED, 0, 0.0
    fresh, _b = _node_starts(stored, monkeypatch)
    assert len(fresh.queue) == 4
    _settled(fake)
    assert "heard" not in _said(fresh, "stopped")
    assert tracker.stop_in(fresh.queue.snapshot()) is None
    assert "heard" not in _kept(stored)


@pytest.mark.parametrize("word", ["stop", "pause"])
def test_a_stop_hqplayer_settled_by_its_own_word_stands_at_the_start(stored, fake, monkeypatch, word):
    """B-353 itself on HQPlayer: a person's Stop — or a pause — at slot 2,
    then the node restarted: HQPlayer said where the listen stopped, and
    holds it so; the start keeps it, whatever HQPlayer's first word."""
    items = items_for_media_ids(stored["files"])
    b = _plays_slot_2(stored, fake, items, FILES)
    assert getattr(b, word)()
    _said(stored["mgr"], "stopped" if word == "stop" else "paused")
    heard = _kept(stored)["heard"]
    assert (heard["slot"], heard["open"]) == (1, False), heard
    _node_stops(stored)
    fresh, _b = _node_starts(stored, monkeypatch)
    _settled(fake)
    status = _said(fresh, "stopped" if word == "stop" else "paused")
    assert tracker.stop_in(fresh.queue.snapshot()) == (1, round(heard["second"], 2))
    if word == "stop":
        assert status.get("heard") == {"index": 2, "track_id": stored["tracks"][1],
                                       "position": round(heard["second"], 2)}
    assert _kept(stored)["heard"] == heard



@pytest.mark.parametrize("whose", ["ours", "another controller's"])
def test_hqplayer_paused_on_a_slot_of_ours_at_the_start_is_the_stop_there(stored, fake, monkeypatch, whose):
    """B-355: HQPlayer played slot 2 as the node went, played on with no
    node, and holds slot 3 paused at 0:42 by the next start. That word names
    where the listen stopped — its slot and its second — and the start takes
    it, standing, where it dropped the open stop as it drops one HQPlayer
    went past. Paused on another controller's entry, it names nothing of
    ours: dropped."""
    items = items_for_media_ids(stored["files"])
    _plays_slot_2(stored, fake, items, FILES)
    _node_stops(stored)
    assert _kept(stored)["heard"]["open"] is True
    with fake._lock:
        if whose == "ours":
            fake.state, fake.track, fake.position = PAUSED, 3, 42.0
        else:
            fake.playlist = ["file:///Elsewhere/theirs.flac"]
            fake.state, fake.track, fake.position = PAUSED, 1, 42.0
    fresh, _b = _node_starts(stored, monkeypatch)
    _settled(fake)
    if whose != "ours":
        assert _wait(lambda: "heard" not in _kept(stored)), _kept(stored)
        assert tracker.stop_in(fresh.queue.snapshot()) is None
        return
    assert _said(fresh, "paused").get("track_index") == 3
    assert tracker.stop_in(fresh.queue.snapshot()) == (2, 42.0)
    heard = _kept(stored)["heard"]
    assert (heard["slot"], heard["second"], heard["open"]) == (2, 42.0, False), heard


def test_a_starts_open_stop_takes_no_restart_word(stored):
    """HQPlayer's word that it restarted lets a stop stand at its return
    alone: at a start, what it played before the node started is not known
    — the open stop goes on any word but a slot of ours, a restart's too."""
    items = items_for_media_ids(stored["files"])
    tracker.heard_before(items[1], 20.0, 300.0, True)
    tracker.track_play_event("stopped", 0.0, 0.0, None, plays_on=True, afresh=True)
    assert tracker.heard_to_keep() is None


# -- B-356: HQPlayer back within one process --------------------------------------
#
# HQPlayer unreachable mid-play keeps the stop open (the manager's
# `disconnected`), and its return's first decisive word judges it as a start's
# does: our queue sounding keeps it, a slot of ours paused is the stop, any
# other word drops it — unless that first answer is HQPlayer's own word that it
# restarted while away (its take counted afresh, HQPlayer 6: `afresh`) and shows
# no one else's play: cut where it was last heard, the stop stands.

def _away(mgr, fake, monkeypatch) -> int:
    """HQPlayer gone mid-play — the port refuses, past the poller's
    threshold the manager hears `disconnected` — and the take it had named."""
    _quick_polls(monkeypatch)
    states = _seen(mgr, "state")
    serial = fake.track_serial
    fake.close()
    assert _wait(lambda: "disconnected" in states, timeout=15), states
    return serial


@pytest.mark.parametrize("back", ["played on and stopped", "played on and paused on ours", "restarted",
                                  "restarted, its first answer naming no slot", "restarted into another's play"])
def test_an_open_stop_is_judged_when_hqplayer_comes_back(stored, fake, monkeypatch, back):
    mgr = stored["mgr"]
    items = items_for_media_ids(stored["files"])
    b = _plays_slot_2(stored, fake, items, FILES)
    serial = _away(mgr, fake, monkeypatch)
    heard = _kept(stored)["heard"]
    assert (heard["slot"], heard["open"]) == (1, True), heard
    with fake._lock:
        if back.startswith("played on"):
            # Its path cut, not restarted: the playlist it held, the take
            # counting on from the one before the silence
            fake.playlist, fake.track_serial = list(FILES), serial + 1
            if back.endswith("paused on ours"):
                fake.state, fake.track, fake.position = PAUSED, 3, 42.0
        elif back == "restarted into another's play":
            fake.playlist = ["file:///Elsewhere/theirs.flac"]
            fake.state, fake.track, fake.position = PLAYING, 1, 10.0
    if back == "restarted, its first answer naming no slot":
        # The return's answer gives the poller no slot verdict (a mutation
        # in flight, a busy read): nothing said on it, the restart HQPlayer
        # told is said on the first answer that is
        real, blind = b._playing, [True]

        def _playing(status, **kw):
            if blind[0] and sys._getframe(1).f_code.co_name == "_poll_loop":
                blind[0] = False            # the tick's own verdict, the return's answer
                return None
            return real(status, **kw)
        monkeypatch.setattr(b, "_playing", _playing)
    fake.come_back()
    if back.endswith("paused on ours"):
        _said(mgr, "paused")
        assert tracker.stop_in(mgr.queue.snapshot()) == (2, 42.0)
        heard = _kept(stored)["heard"]
        assert (heard["slot"], heard["second"], heard["open"]) == (2, 42.0, False), heard
    elif back.startswith("restarted") and "another" not in back:
        _said(mgr, "stopped")
        if "no slot" in back:
            assert not blind[0]
        _settled(fake)
        assert tracker.stop_in(mgr.queue.snapshot()) == (1, round(heard["second"], 2))
        assert _kept(stored)["heard"] == dict(heard, open=False)
    else:
        assert _wait(lambda: mgr._latest_status.get("state") in ("stopped", "playing")
                     and "heard" not in _kept(stored), timeout=15), (mgr._latest_status, _kept(stored))
        assert tracker.stop_in(mgr.queue.snapshot()) is None


def test_a_silence_before_hqplayers_return_judges_no_stop(stored, fake, monkeypatch):
    """HQPlayer back on its port but silent at first: past the threshold the
    poller says its last answer again, not answering (_register_failure's
    silent miss) — the slot of ours it played before it went. That is no
    word of HQPlayer's since: the stop stays owed to the first answer, which
    here shows it played on and stopped."""
    mgr = stored["mgr"]
    items = items_for_media_ids(stored["files"])
    b = _plays_slot_2(stored, fake, items, FILES)
    serial = _away(mgr, fake, monkeypatch)
    quiet, states = _seen(mgr, "not_answering"), _seen(mgr, "state")
    b._register_failure(silent=True)
    assert any(quiet) and "playing" in states, (quiet, states)
    with fake._lock:
        fake.playlist, fake.track_serial = list(FILES), serial + 1
    fake.come_back()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped" and "heard" not in _kept(stored),
                 timeout=15), (mgr._latest_status, _kept(stored))
    assert tracker.stop_in(mgr.queue.snapshot()) is None


@pytest.mark.parametrize("first", ["the new poller's miss", "HQPlayer's return"])
@pytest.mark.parametrize("back", ["played on and stopped", "restarted"])
def test_the_same_hqplayer_attached_again_while_away_still_judges_the_stop(stored, fake, monkeypatch, back, first):
    """The stop kept as HQPlayer went out of reach is its return's to judge:
    the same HQPlayer attached again meanwhile (the play gate, a pick of it
    by another name — the same link) still owes it, and judges it by its
    first word — played on and stopped: dropped; restarted (a reboot after
    the Play), by the take the link saw last, which the new attachment
    counts from: the stop stands. Whether the new poller missed a read
    before HQPlayer came back or HQPlayer answers its first: the return is
    counted from the link's last answer, the attachment's before (B-366's
    sibling: the return before the first read was no return, one run in
    three)."""
    mgr = stored["mgr"]
    items = items_for_media_ids(stored["files"])
    _plays_slot_2(stored, fake, items, FILES)
    serial = _away(mgr, fake, monkeypatch)
    heard = _kept(stored)["heard"]
    returned = threading.Event()
    if first == "HQPlayer's return":
        poll = HqpBackend._poll_loop
        monkeypatch.setattr(HqpBackend, "_poll_loop", lambda b: (returned.wait(), poll(b)))
    mgr.activate("hqplayer", stop_old=False, again=True)
    stored["backends"].append(mgr.active)
    if first == "the new poller's miss":
        assert _wait(lambda: mgr.active._failures > 0, timeout=15)
    if back == "played on and stopped":
        with fake._lock:
            fake.playlist, fake.track_serial = list(FILES), serial + 1
    fake.come_back()
    returned.set()
    if back == "restarted":
        _said(mgr, "stopped")
        _settled(fake)
        assert tracker.stop_in(mgr.queue.snapshot()) == (1, round(heard["second"], 2))
        assert _kept(stored)["heard"] == dict(heard, open=False)
    else:
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped" and "heard" not in _kept(stored),
                     timeout=15), (mgr._latest_status, _kept(stored))


def test_this_machines_address_gone_under_the_pick_one_link_still_judges_the_stop(stored, fake, monkeypatch):
    """The HQPlayer driven was picked at this machine's Wi-Fi address (a pick
    saved before B-362's rule, no row of its own to prove it) on a node
    sharing the host's network. The address leaves the machine as HQPlayer
    goes out of reach: its link stays the one link to it — every caller
    asking for the address it dials gets it, no second control connection —
    and the play gate's re-attach is the same HQPlayer's, so its return
    judges the stop (played on and stopped: dropped), never lets it stand."""
    import auth_hmac
    import claude_code_runner
    import hqp_library
    import hqplayer_client
    import tls_gen
    from config import settings
    wifi = "192.0.2.7"
    held = {wifi}
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    monkeypatch.setattr(auth_hmac, "_allowed_hosts", auth_hmac._allowed_host_set() | {wifi})
    monkeypatch.setattr(auth_hmac, "_host_misses", {})
    monkeypatch.setattr(tls_gen, "detect_own_ipv4s", lambda: sorted(held))
    real = hqplayer_client.connect_address
    monkeypatch.setattr(hqplayer_client, "connect_address", lambda h: "127.0.0.1" if h == wifi else real(h))
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    monkeypatch.setattr(settings, "hqplayer_host", wifi)
    _fresh_links()
    mgr = stored["mgr"]
    items = items_for_media_ids(stored["files"])
    b = _plays_slot_2(stored, fake, items, FILES)
    link = b.link
    assert link.here
    held.discard(wifi)                               # the network changed
    serial = _away(mgr, fake, monkeypatch)
    mgr.activate("hqplayer", stop_old=False, again=True)
    stored["backends"].append(mgr.active)
    assert mgr.active.link is link
    with fake._lock:
        fake.playlist, fake.track_serial = list(FILES), serial + 1
    fake.come_back()
    assert _wait(lambda: mgr._latest_status.get("state") == "stopped" and "heard" not in _kept(stored),
                 timeout=15), (mgr._latest_status, _kept(stored))
    assert not link.here                             # decided again at its return
    assert hl.link_for(*hqp_library.driven()) is link
    with hl._registry_lock:
        dialling = [ln for ln in hl._links.values() if (ln.host, ln.port) == (wifi, fake.port)]
    assert dialling == [link]


def test_a_switch_away_leaves_no_take_for_the_next_attachment_to_count_from(stored, fake):
    """The take the link saw last is carried only by the play gate's
    re-attach: a person's switch away ends it — HQPlayer may restart and
    play for another controller for days before HQPlayer is chosen again."""
    mgr = stored["mgr"]
    b = _plays_slot_2(stored, fake, items_for_media_ids(stored["files"]), FILES)
    link = b.link
    assert _wait(lambda: link.serial_seen is not None)
    mgr.activate(None)
    assert link.serial_seen is None
