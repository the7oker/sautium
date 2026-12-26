"""PLAYBACK-UI-1 against a real PostgreSQL (a throwaway database built from
the migrations): "from here" on the routes that start an album — the whole
album queued, the play started at the chosen track, the session the album's
own (B-156); where a session's listen stopped, kept on its slot by the
archive and read by the history page (B-158); Play from the blue dot — the
replay started at that slot and second; the stop kept with the queue where a
stretch of sound ends, and read again after a restart (B-353). An output that
takes every mutation as it is and keeps what it was told; a provider on no
network."""

import json
import shutil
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

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import psycopg2.errors  # noqa: E402
import psycopg2.pool  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from playback.base import Capabilities, PlaybackStatus, PlayerBackend, Spot  # noqa: E402
from streaming.base import FetchedAudio, ProviderManifest, ResolvedSource, StreamProvider  # noqa: E402
from streaming.proxy import MediaProxy  # noqa: E402


class _Output(PlayerBackend):
    """Takes every mutation as it is (the base contract) and keeps the
    starts it was told: (slot, second) per replace that plays."""
    id = "browser"
    label = "stub"

    def __init__(self, emit):
        super().__init__(emit)
        self.starts: list = []

    def start(self): pass
    def shutdown(self): pass
    def capabilities(self): return Capabilities(seek=True)
    def play(self): return True
    def pause(self): return True
    def stop(self): return True
    def next(self): return True
    def previous(self): return True
    def select(self, index, track_id=None): return True

    def queue_changed(self, kind, *, play=False, start=None):
        if kind == "replace" and play:
            self.starts.append((self._queue.index_of(start[0]), start[1]) if start else (1, 0.0))


class _Catalog(StreamProvider):
    """Resolves every track at its catalog length; its downloads land at once."""
    manifest = ProviderManifest(id="catalog", name="Catalog", kind="direct_url", lossless=True)
    resolve_workers = 2

    def fetch(self, query):
        return FetchedAudio(data=b"fLaC" + b"\x00" * 64, mime="audio/flac", lossless=True)

    def _resolve(self, query):
        return ResolvedSource(source_id=query.track_id, duration=query.duration)


def _wait(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


@pytest.fixture
def node(scratch_dsn, monkeypatch, tmp_path):
    """The owner's album "Night Walks" — four files under the music folder,
    its tracklist in album_tracks — and a not-owned album of three tracks; a
    manager on an output that takes everything, its lane on a media proxy
    (no port) fed by a provider on no network."""
    import db_pool
    import routers.player as player
    import scanner
    from config import settings
    from playback import manager as manager_mod, tracker
    from playback.manager import PlaybackManager
    from streaming import service as streaming_service
    root = tmp_path / "music"
    (root / "NW").mkdir(parents=True)
    monkeypatch.setattr(settings, "music_library_path", str(root))
    monkeypatch.setattr(settings, "music_host_path", None)
    assert _wait(lambda: all(not look.looking and not look.wanted for look in list(scanner._looks.values())))
    monkeypatch.setattr(scanner, "_looks", {})
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_last_heard", None, raising=False)
    monkeypatch.setattr(tracker, "_lastfm_report", lambda *a, **k: True)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 6, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("TRUNCATE tracks, albums, artists, listening_sessions, demo_plays, hqp_endpoints, "
                "user_settings CASCADE")
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Hidden Orchestra')", (artist,))
    owned, streamed = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Night Walks'), (%s, 'Dawn Chorus')",
                (owned, streamed))
    db_root = root.as_posix()
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (owned, f"{db_root}/NW"))
    variant = cur.fetchone()[0]
    files, tracks = [], []
    for i in (1, 2, 3, 4):
        t = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Owned {i}"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (t, artist))
        (root / "NW" / f"0{i}.flac").write_bytes(b"fLaC")
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                    "sample_rate, bit_depth, duration_seconds, track_number) "
                    "VALUES (%s, %s, %s, 'FLAC', 44100, 16, 200, %s) RETURNING id",
                    (t, variant, f"{db_root}/NW/0{i}.flac", i))
        files.append(cur.fetchone()[0])
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                    "VALUES (%s, %s, %s, 200000)", (owned, t, i))
        tracks.append(t)
    phantoms = []
    for i in (1, 2, 3):
        t = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Stream {i}"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (t, artist))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                    "VALUES (%s, %s, %s, 200000)", (streamed, t, i))
        phantoms.append(t)

    prov = _Catalog()
    proxy = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k")
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: True)
    monkeypatch.setattr(streaming_service, "providers_preferred", lambda: [prov])
    monkeypatch.setattr(streaming_service, "providers_registered", lambda: True)
    monkeypatch.setattr(streaming_service, "note_provider_health", lambda silent, answered: False)
    monkeypatch.setattr(player, "_chain_cache", {})
    monkeypatch.setattr(player, "_refusals", {})
    mgr = PlaybackManager()
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    monkeypatch.setattr(player, "manager", mgr)
    monkeypatch.setattr(manager_mod, "manager", mgr)
    mgr.lane.attach(proxy)
    out = _Output(mgr._on_backend_status)
    out._queue = mgr.queue
    mgr._active = out
    monkeypatch.setattr(mgr, "ensure_active", lambda: out)
    yield {"mgr": mgr, "out": out, "player": player, "cur": cur, "owned": owned,
           "streamed": streamed, "files": files, "tracks": tracks, "phantoms": phantoms,
           "tracker": tracker, "proxy": proxy}
    assert _wait(lambda: all(not look.looking and not look.wanted for look in list(scanner._looks.values())))
    _wait(lambda: not [t for t in threading.enumerate() if t.name == "queue-reach"])
    conn.close()
    pool.closeall()


def _written(node):
    """The plays' session writes landed: the one writer took them
    (tracker.hand_over, B-283) — waited for as its event."""
    assert node["tracker"].written(10), "a session's write was still waiting on the writer"


def _session(node):
    """The active session's (origin, origin_album_id, seed_track_id)."""
    _written(node)
    node["cur"].execute("SELECT origin::text, origin_album_id::text, seed_track_id::text "
                        "FROM listening_sessions WHERE ended_at IS NULL")
    return node["cur"].fetchone()


def _live(node) -> str:
    """The id of the session that plays: what the next play archives. A test
    names the session it asks of, never the last by its end: the machine's
    clock is stepped as the suite runs, and the one archived later may end
    earlier."""
    _written(node)
    node["cur"].execute("SELECT id::text FROM listening_sessions WHERE ended_at IS NULL")
    return node["cur"].fetchone()[0]


def _sessions(node) -> int:
    _written(node)
    node["cur"].execute("SELECT count(*) FROM listening_sessions")
    return node["cur"].fetchone()[0]


# -- B-156: the whole album from the chosen track --------------------------------


def test_play_tracks_from_a_track_queues_the_album_and_starts_there(node):
    player, mgr = node["player"], node["mgr"]
    player.play_tracks(player.PlayTracksRequest(
        track_ids=node["files"], origin="album", origin_album_id=node["owned"],
        start_track_id=node["tracks"][2]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["tracks"]   # the whole album
    assert node["out"].starts[-1] == (3, 0.0)
    assert _session(node) == ("album", node["owned"], node["tracks"][2])


def test_a_song_of_two_discs_starts_at_the_row_it_was_tapped_on(node):
    """One track in two takes: its second row, whichever way the page asks."""
    player, mgr, cur = node["player"], node["mgr"], node["cur"]
    last = node["files"][-1]
    cur.execute("UPDATE media_files SET disc = CASE WHEN id = %s THEN 2 ELSE 1 END, track_id = CASE WHEN id = %s "
                "THEN %s ELSE track_id END", (last, last, node["tracks"][0]))
    want = node["tracks"][:3] + node["tracks"][:1]
    start = {"start_track_id": node["tracks"][0], "start_nth": 1}
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"], origin="album",
                                                origin_album_id=node["owned"], **start))
    assert [it.track_id for it in mgr.queue.snapshot()] == want and node["out"].starts[-1] == (4, 0.0)
    player.play_entities(player.QueueEntitiesRequest(
        items=[player.EntityRef(kind="album", id=node["owned"])], **start))
    assert [it.track_id for it in mgr.queue.snapshot()] == want and node["out"].starts[-1] == (4, 0.0)
    # the disc's file went between the page and the tap: the place that is left
    _written(node)
    cur.execute("UPDATE media_files SET track_id = %s WHERE id = %s", (node["tracks"][3], last))
    player.play_entities(player.QueueEntitiesRequest(
        items=[player.EntityRef(kind="album", id=node["owned"])], **start))
    assert node["out"].starts[-1] == (1, 0.0)


def test_play_entities_from_a_track_queues_the_album_and_starts_there(node):
    player, mgr = node["player"], node["mgr"]
    player.play_entities(player.QueueEntitiesRequest(
        items=[player.EntityRef(kind="album", id=node["owned"])],
        start_track_id=node["tracks"][1]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["tracks"]
    assert node["out"].starts[-1] == (2, 0.0)
    assert _session(node) == ("album", node["owned"], node["tracks"][1])


def test_a_not_owned_album_from_a_track_streams_that_slot_first(node):
    player, mgr = node["player"], node["mgr"]
    player.play_phantom_album(player.PlayPhantomAlbumRequest(
        album_id=node["streamed"], start_track_id=node["phantoms"][2]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["phantoms"]
    assert node["out"].starts[-1] == (3, 0.0)
    assert (mgr._anchor_item.track_id, mgr._anchor_slot) == (node["phantoms"][2], 3)
    assert _session(node) == ("album", node["streamed"], node["phantoms"][2])


def test_without_a_start_the_routes_play_from_the_first_track_as_before(node):
    player = node["player"]
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"], origin="album",
                                                origin_album_id=node["owned"]))
    assert node["out"].starts[-1] == (1, 0.0)
    assert _session(node)[2] == node["tracks"][0]


def test_a_start_the_list_does_not_hold_is_refused(node):
    player = node["player"]
    with pytest.raises(HTTPException) as e:
        player.play_tracks(player.PlayTracksRequest(track_ids=node["files"],
                                                    start_track_id=str(uuid.uuid4())))
    assert e.value.status_code == 400
    assert node["out"].starts == []


def test_a_start_left_out_starts_at_the_next_kept_and_none_after_it_is_refused(node, monkeypatch):
    """A track nothing streams here is left out: "from here" starts at the
    first kept after it; with none after it the request is refused in words,
    the queue as it was."""
    import routers.player as player
    known = {node["phantoms"][1]: "nowhere"}
    monkeypatch.setattr(player, "_known_unstreamable",
                        lambda queries: {q.track_id: known[q.track_id]
                                                      for q in queries if q.track_id in known})
    player.play_phantom_album(player.PlayPhantomAlbumRequest(
        album_id=node["streamed"], start_track_id=node["phantoms"][1]))
    assert [it.track_id for it in node["mgr"].queue.snapshot()] == [node["phantoms"][0],
                                                                    node["phantoms"][2]]
    assert node["out"].starts[-1] == (2, 0.0)
    known[node["phantoms"][2]] = "nowhere"
    before = node["mgr"].queue.snapshot()
    with pytest.raises(HTTPException) as e:
        player.play_phantom_album(player.PlayPhantomAlbumRequest(
            album_id=node["streamed"], start_track_id=node["phantoms"][1]))
    assert (e.value.status_code, e.value.detail) == (404, "None of the tracks from this one on can play here.")
    assert node["mgr"].queue.snapshot() == before


def test_a_double_tap_is_one_session_and_play_all_after_it_another(node):
    player = node["player"]
    req = player.PlayTracksRequest(track_ids=node["files"], origin="album",
                                   origin_album_id=node["owned"], start_track_id=node["tracks"][2])
    player.play_tracks(req)
    player.play_tracks(req)
    assert _sessions(node) == 1
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"], origin="album",
                                                origin_album_id=node["owned"]))
    assert _sessions(node) == 2


def test_the_look_before_the_start_is_at_the_start_slots_file(node, monkeypatch):
    """The play path's one look at a file (_first_opens) is at the file the
    start opens — the chosen track's, not the album's first."""
    mgr, player = node["mgr"], node["player"]
    looked = []
    real = mgr._first_opens
    monkeypatch.setattr(mgr, "_first_opens",
                        lambda backend, items, held=False: looked.append(items[0].track_id)
                        or real(backend, items, held=held))
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"],
                                                start_track_id=node["tracks"][3]))
    assert looked == [node["tracks"][3]]


# -- B-158: the stop kept on its slot ----------------------------------------------


def _heard(node, slot, second, state="playing"):
    """A status tick of the output at queue `slot`, `second` in."""
    mgr = node["mgr"]
    item = mgr.queue.item_at(slot)
    mgr._on_backend_status(node["out"], PlaybackStatus(
        state=state, position=second, length=200.0, queue_index=slot, item=item))


def _stops(node, session_id=None):
    _written(node)
    node["cur"].execute(
        "SELECT st.position, st.stop_seconds::float FROM session_tracks st "
        "JOIN listening_sessions ls ON ls.id = st.session_id "
        "WHERE st.stop_seconds IS NOT NULL AND ls.ended_at IS NOT NULL "
        + ("AND ls.id = %s::uuid " if session_id else "") + "ORDER BY ls.ended_at",
        (session_id,) if session_id else None)
    return node["cur"].fetchall()


def _album(node, **kw):
    player = node["player"]
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"], origin="album",
                                                origin_album_id=node["owned"], **kw))


def _another(node):
    """Another album played: the one before is archived."""
    player = node["player"]
    player.play_phantom_album(player.PlayPhantomAlbumRequest(album_id=node["streamed"]))


def test_the_archive_keeps_where_the_listen_stopped_on_its_slot(node):
    _album(node)
    _heard(node, 3, 75.0)
    _another(node)
    assert _stops(node) == [(2, 75.0)]


def test_a_stop_survives_the_outputs_stop(node):
    _album(node)
    _heard(node, 2, 40.0)
    node["mgr"]._on_backend_status(node["out"], PlaybackStatus(state="stopped", queue_index=2))
    _another(node)
    assert _stops(node) == [(1, 40.0)]


def test_a_stop_near_the_tracks_end_is_the_next_slots_start(node):
    _album(node)
    _heard(node, 2, 195.0)
    _another(node)
    assert _stops(node) == [(2, 0.0)]


def test_a_queue_never_played_or_heard_out_keeps_no_stop(node):
    _album(node)                  # nothing sounded
    _another(node)
    assert _stops(node) == []
    _heard(node, 3, 198.0)        # the last slot, heard out
    _album(node)
    assert _stops(node) == []


def test_a_queue_that_played_out_is_archived_with_no_stop(node):
    _album(node)
    _heard(node, 4, 120.0)        # far from its end: only the play-out keeps it from a stop
    node["mgr"]._on_backend_status(node["out"], PlaybackStatus(state="stopped", queue_index=4))
    _written(node)
    node["cur"].execute("SELECT count(*) FROM session_tracks st JOIN listening_sessions ls "
                        "ON ls.id = st.session_id WHERE ls.ended_at IS NOT NULL")
    assert node["cur"].fetchone()[0] == 4 and _stops(node) == []


def test_the_end_of_a_queue_a_play_replaced_first_closes_nothing(node):
    """The last slot plays; a person plays an album as long, its rotation
    archiving the queue that played; then the output's stopped tick of the
    queue before comes. It ended a queue the Play archived: the Play's own
    session stays open (B-283 — read on the queue as it stood, the tick took
    the new queue's last slot for the one it heard)."""
    _album(node)
    _heard(node, 4, 199.0)
    _album(node, start_track_id=node["tracks"][1])   # another press: no double tap
    node["mgr"]._on_backend_status(node["out"], PlaybackStatus(state="stopped", queue_index=4))
    assert _session(node) == ("album", node["owned"], node["tracks"][1])
    node["cur"].execute("SELECT count(*) FROM listening_sessions WHERE ended_at IS NOT NULL")
    assert node["cur"].fetchone()[0] == 1


@pytest.mark.parametrize("rename", ["rolled back", "committed"])
def test_the_end_of_the_queue_never_waits_on_a_rename_of_a_track_it_archives(node, scratch_dsn, caplog, rename):
    """B-283: the queue played out while the canon renames one of its tracks
    in a transaction still open. The archive of the session names that track
    (the snapshot's foreign key waits out the rename), so it goes to the one
    writer of what a tick ends: the output's thread that said the end goes on
    at once, and the write lands once the rename ends. Rolled back, the
    session is archived whole; committed, the write that waited finds the
    track gone — the accepted loss, said as an error naming the session,
    which stays open for the next Play's rotation to archive."""
    import logging
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from canon.identity import _update_track_uuid
    _album(node)
    _written(node)
    node["cur"].execute("SELECT id::text FROM listening_sessions WHERE ended_at IS NULL")
    session = node["cur"].fetchone()[0]
    _heard(node, 4, 120.0)
    caplog.set_level(logging.ERROR)
    engine = create_engine(scratch_dsn)
    db = Session(engine)
    told = threading.Event()

    def end_of_the_queue():
        node["mgr"]._on_backend_status(node["out"], PlaybackStatus(state="stopped", queue_index=4))
        told.set()
    ended = threading.Thread(target=end_of_the_queue, daemon=True)
    try:
        _update_track_uuid(db, node["tracks"][1], str(uuid.uuid4()))
        ended.start()
        assert told.wait(5), "the output's thread waited on the canon's rename for the session's archive"
        assert not node["tracker"].written(0.5)          # the writer does, behind the rename
    finally:
        (db.rollback if rename == "rolled back" else db.commit)()
        db.close()
        engine.dispose()
        ended.join(30)
    _written(node)
    node["cur"].execute("SELECT id::text, ended_at IS NOT NULL, (SELECT count(*) FROM session_tracks st "
                        "WHERE st.session_id = ls.id) FROM listening_sessions ls")
    if rename == "rolled back":
        assert node["cur"].fetchall() == [(session, True, 4)]
    else:
        assert node["cur"].fetchall() == [(session, False, 0)]
        assert f"listening session {session} was not archived at the end of its queue" in caplog.text


def test_a_session_keeps_one_stop_and_its_slot_takes_it_along(node):
    _album(node)
    _heard(node, 2, 30.0)
    _another(node)
    _written(node)
    cur = node["cur"]
    cur.execute("SELECT session_id::text FROM session_tracks WHERE stop_seconds IS NOT NULL")
    session = cur.fetchone()[0]
    with pytest.raises(psycopg2.errors.UniqueViolation):
        cur.execute("UPDATE session_tracks SET stop_seconds = 5 WHERE session_id = %s "
                    "AND position = 0", (session,))
    cur.execute("DELETE FROM tracks WHERE id = %s", (node["tracks"][1],))
    assert _stops(node, session) == []


# -- B-158: the history page and Play from the dot ---------------------------------


def _archived(node, slot=3, second=75.0):
    _album(node)
    _heard(node, slot, second)
    _another(node)
    _written(node)
    node["cur"].execute("SELECT id::text FROM listening_sessions WHERE ended_at IS NOT NULL")
    return node["cur"].fetchone()[0]


def test_the_history_page_reads_each_slot_and_the_stop(node):
    from routers.home import get_listening_session
    session = _archived(node)
    d = get_listening_session(session)
    assert [t["position"] for t in d["tracks"]] == [0, 1, 2, 3]
    assert d["stop"] == {"position": 2, "seconds": 75.0}


def test_play_from_the_dot_starts_the_replay_at_that_slot_and_second(node):
    player = node["player"]
    session = _archived(node)
    player.play_session(player.PlaySessionRequest(
        session_id=session, start=player.SessionStart(position=2, seconds=75.0)))
    assert [it.track_id for it in node["mgr"].queue.snapshot()] == node["tracks"]
    assert node["out"].starts[-1] == (3, 75.0)
    assert _session(node) == ("album", node["owned"], node["tracks"][0])   # the session's own (B-503)
    player.play_session(player.PlaySessionRequest(
        session_id=session, start=player.SessionStart(position=0, seconds=0)))
    assert node["out"].starts[-1] == (1, 0.0)


def test_play_with_no_dot_replays_from_the_top_as_before(node):
    player = node["player"]
    session = _archived(node)
    player.play_session(player.PlaySessionRequest(session_id=session))
    assert node["out"].starts[-1] == (1, 0.0)


def test_a_slot_the_session_does_not_hold_is_refused(node):
    player = node["player"]
    session = _archived(node)
    with pytest.raises(HTTPException) as e:
        player.play_session(player.PlaySessionRequest(
            session_id=session, start=player.SessionStart(position=9, seconds=0)))
    assert e.value.status_code == 400


def test_a_stop_on_a_track_heard_in_full_since_resumes_at_the_next_from_its_start(node, monkeypatch):
    """A streamed slot whose demo listen is spent does not stream again
    where the demo channel is all that plays it: it is left out, and the
    resume starts at the next track, from its start. A provider that is not
    limited plays it, and keeps the second."""
    player, cur = node["player"], node["cur"]
    player.play_phantom_album(player.PlayPhantomAlbumRequest(album_id=node["streamed"]))
    _heard(node, 2, 80.0)
    _album(node)
    _written(node)
    cur.execute("SELECT id::text FROM listening_sessions WHERE ended_at IS NOT NULL")
    session = cur.fetchone()[0]
    cur.execute("INSERT INTO demo_plays (track_id, provider) VALUES (%s, 'catalog')",
                (node["phantoms"][1],))
    resume = player.PlaySessionRequest(session_id=session,
                                       start=player.SessionStart(position=1, seconds=80.0))
    player.play_session(resume)
    assert node["out"].starts[-1] == (2, 80.0)          # a provider not limited plays it
    monkeypatch.setattr(_Catalog, "manifest", ProviderManifest(
        id="catalog", name="Catalog", kind="direct_url", lossless=False, demo_limited=True))
    player.play_session(resume)
    assert [it.track_id for it in node["mgr"].queue.snapshot()] == [node["phantoms"][0],
                                                                    node["phantoms"][2]]
    assert node["out"].starts[-1] == (2, 0.0)


def test_the_life_data_merge_names_the_stop(node):
    src = (BACKEND / "life_merge.py").read_text()
    insert = src[src.index("INSERT INTO session_tracks"):]
    assert "stop_seconds" in insert[:insert.index("ON CONFLICT")]


# -- B-503: a Play from Listening history goes on with that session -----------------


def _active(node):
    _written(node)
    node["cur"].execute("SELECT id::text FROM listening_sessions WHERE ended_at IS NULL")
    return node["cur"].fetchone()[0]


def _slots_of(node, session):
    """The session's slots in order: (track id, stop)."""
    _written(node)
    node["cur"].execute("SELECT track_id::text, stop_seconds::float FROM session_tracks "
                        "WHERE session_id = %s ORDER BY position", (session,))
    return node["cur"].fetchall()


def _spans(node, session):
    """How many spans the session was the live queue, and whether it is now."""
    _written(node)
    node["cur"].execute("SELECT (SELECT count(*) FROM unnest(live_spans)), ended_at IS NULL "
                        "FROM listening_sessions WHERE id = %s", (session,))
    return node["cur"].fetchone()


def _history(node):
    from routers.home import get_listening_history
    _written(node)
    return get_listening_history(limit=20, before=None, before_id=None)["sessions"]


def test_play_from_history_goes_on_with_that_session_and_its_card_is_first(node):
    """The session played is the active one again — no second card — and
    its card is first in Listening history, by its last listening, its
    first start its own; the sessions after it keep their order."""
    player, cur = node["player"], node["cur"]
    session = _archived(node)                         # the album, then the streamed one plays
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"][:1]))
    mix = _active(node)
    streamed = [c["id"] for c in _history(node)][0]
    assert [c["id"] for c in _history(node)] == [streamed, session]
    cur.execute("SELECT started_at FROM listening_sessions WHERE id = %s", (session,))
    started = cur.fetchone()[0]
    player.play_session(player.PlaySessionRequest(
        session_id=session, start=player.SessionStart(position=2, seconds=75.0)))
    assert node["out"].starts[-1] == (3, 75.0)
    assert (_active(node), _sessions(node), _spans(node, session)) == (session, 3, (2, True))
    cards = _history(node)
    assert [c["id"] for c in cards] == [session, mix, streamed]
    assert cards[0]["started_at"] == started


def test_the_queue_gone_on_with_grows_the_session_and_keeps_what_it_left_out(node):
    """What the queue gained — a track queued — follows the session's slots;
    one taken out of the queue stays the session's; the stop is where the
    listen stopped, on the slot it was heard on."""
    player, tracks, phantoms = node["player"], node["tracks"], node["phantoms"]
    session = _archived(node)
    _replay(node, session, (2, 75.0))
    assert player.remove(player.RemoveRequest(index=1, track_id=tracks[0]))["ok"]
    player.queue_phantom_track(player.PlayPhantomTrackRequest(track_id=phantoms[0], album_id=node["streamed"]))
    assert [it.track_id for it in node["mgr"].queue.snapshot()] == tracks[1:] + phantoms[:1]
    _heard(node, 4, 30.0)
    _another(node)
    assert _slots_of(node, session) == [(t, None) for t in tracks] + [(phantoms[0], 30.0)]
    assert _spans(node, session) == (2, False) and _sessions(node) == 3
    from routers.home import get_listening_session
    d = get_listening_session(session)
    assert d["track_count"] == 5 and d["stop"] == {"position": 4, "seconds": 30.0}


def test_a_session_gone_on_with_keeps_its_stop_until_its_queue_sounds_and_none_once_heard_out(node):
    tracks = node["tracks"]
    session = _archived(node)                         # stopped on its third slot at 1:15
    _replay(node, session, (2, 75.0))
    _another(node)                                    # nothing of it sounded: the place to resume from stays
    assert _slots_of(node, session) == [(t, 75.0 if t == tracks[2] else None) for t in tracks]
    _replay(node, session, (2, 75.0))
    _heard(node, 4, 120.0)
    node["mgr"]._on_backend_status(node["out"], PlaybackStatus(state="stopped", queue_index=4))
    assert _slots_of(node, session) == [(t, None) for t in tracks]
    assert _spans(node, session) == (3, False) and _sessions(node) == 3


def test_a_play_of_the_session_live_now_goes_on_with_it_as_one_stretch(node, monkeypatch):
    """Pressed twice, a Play is one; pressed again minutes on — its page's
    Play while it plays — the queue's listen is archived into the session
    itself and it goes on: no card, no pause."""
    from playback import sessions
    session = _archived(node)
    _replay(node, session)
    _replay(node, session)
    assert (_active(node), _sessions(node), _spans(node, session)) == (session, 2, (2, True))
    monkeypatch.setattr(sessions, "_SESSION_DEDUP_WINDOW_SEC", 0)
    _heard(node, 2, 10.0)
    _replay(node, session)
    assert (_active(node), _sessions(node), _spans(node, session)) == (session, 2, (2, True))
    assert [stop for _t, stop in _slots_of(node, session)] == [None, 10.0, None, None]
    assert [c["id"] for c in _history(node)][:1] == [session]


def test_a_card_from_an_imported_history_opens_a_session_of_the_nodes_own(node):
    """A card generated from imported listens is a projection of them, rebuilt
    with them: its Play opens a session of the node's own, the card left as
    it is."""
    player, cur = node["player"], node["cur"]
    imported = str(uuid.uuid4())
    cur.execute("INSERT INTO listening_sessions (id, origin, origin_album_id, title, track_count, source, "
                "started_at, ended_at) VALUES (%s, 'album', %s, 'Night Walks', 4, 'lastfm', "
                "now() - interval '2 days', now() - interval '2 days' + interval '40 minutes')",
                (imported, node["owned"]))
    for pos, (t, f) in enumerate(zip(node["tracks"], node["files"])):
        cur.execute("INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id) "
                    "VALUES (%s, %s, %s, %s, %s)", (imported, pos, t, f, node["owned"]))
    player.play_session(player.PlaySessionRequest(session_id=imported))
    assert _active(node) != imported and _sessions(node) == 2
    assert _spans(node, imported) == (0, False) and len(_slots_of(node, imported)) == 4


def test_a_radio_gone_on_with_takes_its_batches(station):
    """A station played again from Listening history: its batches join the
    session's slots at its archive — one radio card, grown."""
    node, cur = station, station["cur"]
    _replay(node, node["session"])
    _heard(node, 4, 5.0)
    _filled(node, 8)
    _another(node)
    assert _slots_of(node, node["session"]) == [(t, 5.0 if t == node["tracks"][3] else None)
                                                for t in node["tracks"]]
    cur.execute("SELECT count(*), max(track_count) FROM listening_sessions WHERE origin = 'radio'")
    assert cur.fetchone() == (1, 8)


def test_the_station_live_now_played_again_from_its_page_queues_none_of_its_batches_again(station, monkeypatch):
    """Its page holds the slots of its last archive; the batches its queue
    took since are queued already: the station's memory has them, and they
    join the session at the archive the Play makes (B-495, B-503)."""
    from playback import sessions
    node, player, mgr = station, station["player"], station["mgr"]
    _replay(node, node["session"])
    _heard(node, 4, 5.0)
    _filled(node, 8)
    monkeypatch.setattr(sessions, "_SESSION_DEDUP_WINDOW_SEC", 0)
    _replay(node, node["session"])
    assert [it.track_id for it in mgr.queue.snapshot()] == node["snapshot"]
    assert player._radio_played == set(node["tracks"])
    assert _slots_of(node, node["session"]) == [(t, 5.0 if t == node["tracks"][3] else None)
                                                for t in node["tracks"]]


@pytest.mark.parametrize("kept, live, heard, grown", [
    # the queue holds the session whole: nothing grows, the stop moves
    (["a", "b", "c"], ["a", "b", "c"], (True, (2, 5.0)), (["a", "b", "c"], (2, 5.0))),
    # a slot left out stays where it was; a gain follows; a gained slot's stop
    (["a", "b", "c"], ["a", "c", "d"], (True, (2, 9.0)), (["a", "b", "c", "d"], (3, 9.0))),
    # a track twice is two slots, the queue's second takes the second
    (["a", "b", "a"], ["a", "a", "a"], (True, (1, 1.0)), (["a", "b", "a", "a"], (2, 1.0))),
    # nothing sounded: the session's own stop; heard out: none
    (["a", "b"], ["b", "a", "e"], (False, None), (["a", "b", "e"], (0, 3.0))),
    (["a", "b"], ["b", "a"], (True, None), (["a", "b"], None)),
    # a queue that is not the session's adds nothing and keeps its stop
    (["a", "b"], ["x", "y"], (True, (0, 2.0)), (["a", "b"], (0, 3.0))),
    # a slot whose track is gone takes no place
    (["a", "b"], [None, "b", "f"], (True, (0, 4.0)), (["a", "b", "f"], None)),
], ids=["whole", "left out and gained", "twice", "nothing sounded", "heard out", "not its own", "gone"])
def test_grown_snapshot(kept, live, heard, grown):
    from playback.sessions import grown_snapshot
    stored = [(t, None, None, 3.0 if i == 0 else None) for i, t in enumerate(kept)]
    slots, stop = grown_snapshot(stored, [(t, None, None) for t in live], heard)
    assert ([t for t, _m, _a in slots], stop) == grown
    again, _ = grown_snapshot([(*s, None) for s in slots], [(t, None, None) for t in live], heard)
    assert again == slots                              # merged twice is merged once


# -- B-495: a radio played again runs on as its station ------------------------------


@pytest.fixture
def station(node, monkeypatch):
    """Night Walks with eight tracks of the owner's, radio's refill on the
    manager's statuses as the process's own manager has it, and a scorer
    that finds every one of them like any seed but those it is told to leave
    out (track_similarity's own tests hold the real one). A station started
    by hand from the first track while it played took five more; it stopped
    on its second at 0:40, and another album's play archived it."""
    from config import settings
    import routers.player as player
    mgr, cur = node["mgr"], node["cur"]
    for name, value in (("_radio_played", set()), ("_radio_filling", None),
                        ("_radio_last_artist", None), ("_radio_dry_seed", None),
                        ("_radio_gen", None)):
        monkeypatch.setattr(player, name, value)
    mgr.subscribe_status(player._radio_refill_observer)
    cur.execute("SELECT av.id, ta.artist_id FROM album_variants av, track_artists ta "
                "WHERE av.album_id = %s LIMIT 1", (node["owned"],))
    variant, artist = cur.fetchone()
    tracks, files = list(node["tracks"]), list(node["files"])
    for i in (5, 6, 7, 8):
        t = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (t, f"Owned {i}"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (t, artist))
        (Path(settings.music_library_path) / "NW" / f"0{i}.flac").write_bytes(b"fLaC")
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                    "sample_rate, bit_depth, duration_seconds, track_number) "
                    "VALUES (%s, %s, %s, 'FLAC', 44100, 16, 200, %s) RETURNING id",
                    (t, variant, f"{Path(settings.music_library_path).as_posix()}/NW/0{i}.flac", i))
        files.append(cur.fetchone()[0])
        tracks.append(t)
    cur.execute("TRUNCATE embedding_models CASCADE")
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)", (model,))
    cur.execute("INSERT INTO embeddings (vector, model_id, track_id) VALUES (%s::vector, %s, %s)",
                ("[" + ",".join(["1"] + ["0"] * 511) + "]", model, tracks[0]))
    rows = [{"track_id": t, "artist": "Hidden Orchestra", "is_owned": True, "playable": True,
             "file_id": f, "location": "local"} for t, f in zip(tracks, files)]
    pool: list = rows[1:6]
    asked: list = []

    def scorer(seed, exclude=(), limit=20, served=None, **kw):
        asked.append(set(exclude))
        found = [dict(r, title="t", album="a", similarity=0.5, media_file_id=r["file_id"])
                 for r in pool if r["track_id"] not in set(exclude)]
        if served is not None:
            found = [r for r in found if (r["is_owned"] and r["playable"]) is served]
        return found[:limit]
    monkeypatch.setattr(player.track_similarity, "similar_tracks", scorer)

    _album(node)
    _heard(node, 1, 10.0)
    player.radio_start(player.RadioStartRequest(track_id=files[0]))
    assert _wait(lambda: len(mgr.queue) == 6 and player._radio_filling is None)
    _heard(node, 2, 40.0)
    _another(node)
    _written(node)
    cur.execute("SELECT id::text FROM listening_sessions WHERE origin = 'radio' AND ended_at IS NOT NULL")
    (session,), = cur.fetchall()
    fills: list = []
    real = player._radio_fill

    def fill(seed, gen, built=None, named=None):
        fills.append(seed)
        real(seed, gen, built, named)
    monkeypatch.setattr(player, "_radio_fill", fill)
    pool[:] = rows
    asked.clear()
    return {**node, "tracks": tracks, "files": files, "session": session, "fills": fills,
            "asked": asked, "snapshot": tracks[:6]}


def _replay(node, session, start=None):
    player = node["player"]
    player.play_session(player.PlaySessionRequest(
        session_id=session, start=player.SessionStart(position=start[0], seconds=start[1]) if start else None))


def _filled(node, n):
    player = node["player"]
    assert _wait(lambda: len(node["mgr"].queue) == n and player._radio_filling is None)


def _ended(node, session):
    _written(node)
    node["cur"].execute("SELECT origin::text, title, subtitle, seed_track_id::text FROM listening_sessions "
                        "WHERE id = %s AND ended_at IS NOT NULL", (session,))
    return node["cur"].fetchone()


@pytest.mark.parametrize("start", [None, (1, 40.0), (3, 0.0)], ids=["play", "resume", "a slot the dot chose"])
def test_a_radio_played_again_runs_on_as_its_station(station, start):
    """From the top, from the stop and from a slot a tap chose alike: the
    snapshot from that slot, the station on under its seed with every track
    of the snapshot queued already, and the listen a radio's. Far from the
    queue's end no batch comes; three from it, one — none of the snapshot."""
    node, player, mgr = station, station["player"], station["mgr"]
    snap, tracks = station["snapshot"], station["tracks"]
    _replay(node, station["session"], start)
    assert [it.track_id for it in mgr.queue.snapshot()] == snap
    assert node["out"].starts[-1] == ((start[0] + 1, start[1]) if start else (1, 0.0))
    assert mgr.radio_mode is True and player._radio_played == set(snap)
    assert _session(node) == ("radio", None, tracks[0])
    _heard(node, 2, 5.0)
    assert node["fills"] == []
    _heard(node, 4, 5.0)
    _filled(node, 8)
    assert node["fills"] == [tracks[3]]
    assert node["asked"] == [set(snap)]
    assert [it.track_id for it in mgr.queue.snapshot()[6:]] == tracks[6:]
    assert all(it.own_fill for it in mgr.queue.snapshot()[6:])


def test_the_station_played_again_is_archived_as_a_radio_under_its_seed(station):
    node = station
    _replay(node, node["session"], (1, 40.0))
    played = _live(node)
    _another(node)
    assert _ended(node, played) == ("radio", "Owned 1", "Radio", node["tracks"][0])


def test_a_radio_whose_seed_is_gone_runs_on_from_its_own_tracks_under_its_name(station):
    """The seed's track left the catalog (the session's seed NULL): the
    snapshot is the station's whole memory, its batches seeded as every
    batch is, by the track playing — and its card keeps the name it had."""
    node, player, mgr = station, station["player"], station["mgr"]
    node["cur"].execute("UPDATE listening_sessions SET seed_track_id = NULL, seed_media_file_id = NULL "
                        "WHERE id = %s", (node["session"],))
    _replay(node, node["session"])
    assert mgr.radio_mode is True and player._radio_played == set(node["snapshot"])
    assert _session(node) == ("radio", None, None)
    _heard(node, 5, 5.0)
    _filled(node, 8)
    assert node["fills"] == [node["tracks"][4]]
    played = _live(node)
    _another(node)
    assert _ended(node, played)[:2] == ("radio", "Owned 1")


def test_the_queues_mode_is_set_in_its_commit(station, monkeypatch):
    """The commit that makes the new queue makes it a station, its memory the
    snapshot's: a replace that commits and then fails (the output gone
    before the play starts) leaves a station that runs on — nothing after
    the commit sets the mode; a fixed list played over a station turns it
    off in its commit the same way."""
    node, player, mgr, out = station, station["player"], station["mgr"], station["out"]
    seen, gone = [], [True]
    told = out.queue_changed

    def changed(kind, *, play=False, start=None):
        if not gone[0]:
            return told(kind, play=play, start=start)
        seen.append((kind, mgr.radio_mode, set(player._radio_played)))
        raise ConnectionError("the output went away")
    monkeypatch.setattr(out, "queue_changed", changed)
    with pytest.raises(HTTPException):
        _replay(node, node["session"])
    assert seen == [("replace", True, set(node["snapshot"]))]
    assert [it.track_id for it in mgr.queue.snapshot()] == node["snapshot"]
    assert mgr.radio_mode is True
    gone[0] = False
    _heard(node, 5, 5.0)
    _filled(node, 8)
    assert node["fills"] == [node["tracks"][4]]
    gone[0] = True
    with pytest.raises(HTTPException):
        player.play_entities(player.QueueEntitiesRequest(
            items=[player.EntityRef(kind="album", id=node["owned"])]))
    assert seen[-1][:2] == ("replace", False) and mgr.radio_mode is False


def test_a_radio_start_whose_commit_then_fails_still_gets_its_first_batch(station, monkeypatch):
    """Radio's start holds the refill and starts the fill that releases it in
    the clear's commit: the output gone after the commit, the station is on
    and its first batch lands."""
    node, player, mgr, out = station, station["player"], station["mgr"], station["out"]
    _replay(node, node["session"])
    told = out.queue_changed

    def changed(kind, *, play=False, start=None):
        if kind == "clear":
            raise ConnectionError("the output went away")
        return told(kind, play=play, start=start)
    monkeypatch.setattr(out, "queue_changed", changed)
    monkeypatch.setattr(out, "queue_clear_after_current",
                        lambda archive, at: (archive(), (True, 1))[1])      # it plays the seed
    node["fills"].clear()
    with pytest.raises(HTTPException):
        player.radio_start(player.RadioStartRequest(track_id=node["files"][0]))
    assert mgr.radio_mode is True
    assert _wait(lambda: player._radio_filling is None and len(mgr.queue) > 1)
    assert node["fills"] == [node["tracks"][0]]


def test_a_late_fill_of_the_station_before_leaves_the_new_ones_hold(station):
    """One fill at a time per station: the fill of the queue before, ending
    after a new station held its refill, releases nothing of it."""
    node, player, mgr = station, station["player"], station["mgr"]
    before = mgr.queue.generation
    _replay(node, node["session"])
    player._radio_filling = mgr.queue.generation          # the new station's first fill in flight
    player._radio_fill(node["tracks"][0], before)
    assert player._radio_filling == mgr.queue.generation
    player._radio_refill_observer({"track_index": 6}, mgr.queue.item_at(6))
    assert node["fills"] == [node["tracks"][0]]          # the late one alone; no second for the station
    player._radio_filling = None


def test_a_status_between_a_new_queues_commit_and_its_entry_fills_nothing(station, monkeypatch):
    """A status tick read as a station is played again over another — the
    new queue stands, its entry not yet run, the flag still on — asks no
    batch from the memory of the station before."""
    node, player, mgr = station, station["player"], station["mgr"]
    _replay(node, node["session"])
    real = mgr.queue.replace

    def replace(items):
        gen = real(items)
        player._radio_refill_observer({"track_index": 6}, mgr.queue.item_at(6))
        return gen
    monkeypatch.setattr(mgr.queue, "replace", replace)
    _replay(node, node["session"], start=(1, 40.0))
    assert node["fills"] == [] and player._radio_filling is None
    assert player._radio_gen == mgr.queue.generation


def test_two_radios_of_no_seed_played_one_after_the_other_are_two_plays(station):
    """The quick second Play of a session is the same play; another session
    alike in origin and seed — none — is not: its listen opens under its own
    name."""
    node, player, cur = station, station["player"], station["cur"]
    cur.execute("UPDATE listening_sessions SET seed_track_id = NULL, seed_media_file_id = NULL "
                "WHERE id = %s", (node["session"],))
    other = str(uuid.uuid4())
    cur.execute("INSERT INTO listening_sessions (id, origin, title, subtitle, track_count, started_at, ended_at) "
                "SELECT %s, origin, 'Another station', subtitle, track_count, started_at, ended_at "
                "FROM listening_sessions WHERE id = %s", (other, node["session"]))
    cur.execute("INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id) "
                "SELECT %s, position, track_id, media_file_id, album_id FROM session_tracks "
                "WHERE session_id = %s", (other, node["session"]))
    _replay(node, node["session"])
    _replay(node, other)
    _written(node)
    cur.execute("SELECT title FROM listening_sessions WHERE ended_at IS NULL")
    assert cur.fetchone() == ("Another station",)


def test_a_mix_played_again_is_a_fixed_list_as_before(station):
    node, player, mgr = station, station["player"], station["mgr"]
    player.play_tracks(player.PlayTracksRequest(track_ids=node["files"][4:7]))
    _another(node)
    _written(node)
    node["cur"].execute("SELECT id::text, title FROM listening_sessions WHERE origin = 'mix' "
                        "AND ended_at IS NOT NULL")
    (mix, title), = node["cur"].fetchall()
    assert title == "Mix"                           # its own, never the card archived before it
    _replay(node, node["session"])                  # a station on before it
    _replay(node, mix)
    assert [it.track_id for it in mgr.queue.snapshot()] == node["tracks"][4:7]
    assert mgr.radio_mode is False
    assert _session(node) == ("mix", None, node["tracks"][4])
    _heard(node, 3, 5.0)
    assert node["fills"] == [] and len(mgr.queue) == 3
    played = _live(node)
    _another(node)
    assert _ended(node, played)[:2] == ("mix", title)


def test_queue_on_a_radio_session_appends_its_slots_and_leaves_radio_as_it_is(station):
    node, player, mgr = station, station["player"], station["mgr"]
    snap = node["snapshot"]
    _replay(node, node["session"])
    played = set(player._radio_played)
    player.queue_session(player.QueueSessionRequest(session_id=node["session"]))
    assert [it.track_id for it in mgr.queue.snapshot()] == snap + snap
    assert mgr.radio_mode is True and player._radio_played == played
    player.radio_stop()
    player.queue_session(player.QueueSessionRequest(session_id=node["session"]))
    assert len(mgr.queue) == 18 and mgr.radio_mode is False
    _heard(node, 17, 5.0)
    assert node["fills"] == []


# -- B-485: a play whose output does not answer makes its queue, which waits -------


_OFFLINE = "'Living room' is offline — turn it on, or pick another output in Settings → Audio output"


def _goes_down(node, monkeypatch):
    """The renderer chosen, "Living room", stops answering: the play gate
    says it offline at every press (as its probe and the scan would), the
    instance attached believed gone."""
    import routers.settings as settings_router
    from playback.manager import OutputDown
    settings_router._write("output.type", "dlna")
    settings_router._write("output.dlna_renderer", {"udn": "uuid:living-room", "name": "Living room",
                                                    "location": "http://192.0.2.1/description.xml"})

    def offline():
        raise OutputDown(_OFFLINE)
    monkeypatch.setattr(node["mgr"], "ensure_active", offline)
    monkeypatch.setattr(node["out"], "healthy", lambda: False)


def _queued(call):
    """The play refused, its queue made: the route's structured 503."""
    with pytest.raises(HTTPException) as refused:
        call()
    assert refused.value.status_code == 503
    assert refused.value.detail == {"reason": "output_down", "queued": True, "message": _OFFLINE}


def test_a_play_whose_output_does_not_answer_makes_its_queue_which_waits(node, monkeypatch):
    """B-485: an album tapped "from here" while the renderer is off is his
    all the same — the album queued, the queue before it archived with its
    stop and the album's session open — nothing sent to an output and none
    attached: the deck at the chosen track, stopped, waiting for the
    renderer by name. A second tap of it is the same session (the rotation's
    dedup) and the queue waits anew."""
    player, mgr, out = node["player"], node["mgr"], node["out"]
    _another(node)
    _heard(node, 2, 30.0)
    starts = list(out.starts)
    _goes_down(node, monkeypatch)
    _queued(lambda: _album(node, start_track_id=node["tracks"][2]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["tracks"]
    assert mgr.active is None and out.starts == starts
    assert _stops(node) == [(1, 30.0)]
    assert _session(node)[:2] == ("album", node["owned"]) and _sessions(node) == 2
    st = mgr.latest_status
    assert (st["state"], st["track_index"], st["track_id"]) == ("stopped", 3, node["tracks"][2])
    assert (st["position"], st["resume"]) == (0.0, {"index": 3, "position": 0.0})
    waiting = dict(st["waiting"])
    since = waiting.pop("since")
    assert since and waiting == {"output": "Living room", "kind": "dlna"}
    assert st["output"] == {"type": "dlna", "label": "Living room", "attached": False}
    assert mgr.spot() == Spot(3, 0.0, False)
    # An HQPlayer's address saved from before is no output it waits for
    from config import settings
    from playback.manager import active_hqp_endpoint
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    assert active_hqp_endpoint() is None
    _queued(lambda: _album(node, start_track_id=node["tracks"][2]))
    assert _sessions(node) == 2 and mgr.latest_status["waiting"]["since"] != since


def test_an_output_gone_between_the_gate_and_the_queue_lock_leaves_its_queue_waiting(node, monkeypatch):
    """The gate passed, and the renderer stopped answering before the queue
    lock: its pass under the lock says it offline, and the queue waits all
    the same — the instance let go, nothing started."""
    from playback.manager import OutputDown
    mgr, out = node["mgr"], node["out"]
    _goes_down(node, monkeypatch)
    monkeypatch.setattr(mgr, "ensure_active", lambda: out)

    def offline():
        raise OutputDown(_OFFLINE)
    monkeypatch.setattr(mgr, "_gate_once", offline)
    starts = list(out.starts)
    _queued(lambda: _album(node, start_track_id=node["tracks"][1]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["tracks"]
    assert mgr.active is None and out.starts == starts
    st = mgr.latest_status
    assert (st["state"], st["track_index"], st["resume"]) == ("stopped", 2, {"index": 2, "position": 0.0})
    assert st["waiting"]["output"] == "Living room"


def test_a_session_resumed_while_its_output_is_off_waits_at_its_slot_and_second(node, monkeypatch):
    """History's Resume while the renderer is off: the deck at the stop's
    slot, the bar at its second — where his Play starts it."""
    player, mgr = node["player"], node["mgr"]
    session = _archived(node)
    _goes_down(node, monkeypatch)
    _queued(lambda: player.play_session(player.PlaySessionRequest(
        session_id=session, start=player.SessionStart(position=2, seconds=75.0))))
    st = mgr.latest_status
    assert (st["state"], st["track_index"], st["position"], st["progress_percent"]) == ("stopped", 3, 75.0, 37.5)
    assert st["resume"] == {"index": 3, "position": 75.0} and st["waiting"]
    assert mgr.spot() == Spot(3, 75.0, False)


def test_a_queue_edit_while_it_waits_keeps_it_waiting(node, monkeypatch):
    """Tracks added while the queue waits: the deck stays where it waits and
    says so still — nothing attached is told, nothing plays."""
    player, mgr = node["player"], node["mgr"]
    _goes_down(node, monkeypatch)
    _queued(lambda: _album(node, start_track_id=node["tracks"][1]))
    waiting = mgr.latest_status["waiting"]
    player.queue_tracks(player.QueueTracksRequest(track_ids=node["files"][:1]))
    st = mgr.latest_status
    assert len(mgr.queue) == 5 and mgr.active is None
    assert (st["state"], st["track_index"], st["resume"], st["waiting"]) == (
        "stopped", 2, {"index": 2, "position": 0.0}, waiting)


def test_a_station_played_again_while_its_output_is_off_is_one_from_its_commit(station, monkeypatch):
    """B-485 with B-495: a radio session played from History while the
    renderer is off waits as a station — the mode on in its commit, its
    memory the snapshot's, no batch asked before an output's tick; Play
    similar over it is a static station: the mode off in its own commit."""
    node, player, mgr = station, station["player"], station["mgr"]
    _goes_down(node, monkeypatch)
    _queued(lambda: _replay(node, node["session"]))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["snapshot"]
    assert mgr.radio_mode is True and player._radio_played == set(node["snapshot"])
    assert mgr.latest_status["radio_mode"] is True and mgr.latest_status["waiting"]
    assert node["fills"] == [] and player._radio_filling is None
    _queued(lambda: player.play_similar(player.PlaySimilarRequest(track_id=node["tracks"][0], limit=3)))
    assert mgr.radio_mode is False and mgr.latest_status["radio_mode"] is False
    assert _session(node)[0] == "radio" and len(mgr.queue) == 3


def test_radio_on_a_waiting_deck_is_a_queue_edit(station, monkeypatch):
    """Now Playing's radio toggle while the queue waits: the queue before it
    archived, cleared around the deck's track, the station's first batch
    appended behind it — nothing played, the deck where it was, waiting
    still."""
    node, player, mgr = station, station["player"], station["mgr"]
    _goes_down(node, monkeypatch)
    _queued(lambda: _album(node))
    waiting = mgr.latest_status["waiting"]
    node["fills"].clear()
    player.radio_start(player.RadioStartRequest(track_id=node["files"][0]))
    assert _wait(lambda: player._radio_filling is None and len(mgr.queue) > 1)
    assert node["fills"] == [node["tracks"][0]] and mgr.radio_mode is True
    assert mgr.queue.item_at(1).track_id == node["tracks"][0] and mgr.active is None
    st = mgr.latest_status
    assert (st["state"], st["track_index"], st["track_id"]) == ("stopped", 1, node["tracks"][0])
    assert st["waiting"] == waiting and st["resume"] == {"index": 1, "position": 0.0}
    assert _session(node)[0] == "radio"


def test_a_playlist_put_together_with_no_output_attached_is_made(node):
    """build_playlist's route with nothing attached (it used to answer "No
    playback output configured"): the queue made, the one before archived,
    its deck said — nothing waits: nothing was to play."""
    player, mgr = node["player"], node["mgr"]
    _album(node)
    mgr.activate(None, stop_old=False)
    player.play_entities(player.QueueEntitiesRequest(
        items=[player.EntityRef(kind="album", id=node["streamed"])], autoplay=False))
    assert [it.track_id for it in mgr.queue.snapshot()] == node["phantoms"]
    assert _sessions(node) == 2
    st = mgr.latest_status
    assert (st["state"], st["track_id"]) == ("stopped", node["phantoms"][0])
    assert "waiting" not in st and "resume" not in st


def test_a_session_that_names_a_file_twice_is_played_again_slot_by_slot(node):
    """Both slots were one queue item: Resume at the second started the first,
    and the status named the first while the second played (B-599)."""
    p, mgr, (a, b, c, _d) = node["player"], node["mgr"], node["files"]
    p.play_tracks(p.PlayTracksRequest(track_ids=[a, b], origin="mix"))
    for f in (a, c):
        p.queue_tracks(p.QueueTracksRequest(track_ids=[f]))
    _heard(node, 3, 75.0)
    played = _live(node)
    _another(node)
    _written(node)
    p.play_session(p.PlaySessionRequest(session_id=played,
                                        start=p.SessionStart(position=2, seconds=75.0)))
    assert node["out"].starts[-1] == (3, 75.0)
    _heard(node, 3, 80.0)
    assert mgr.latest_status["track_index"] == 3


def test_files_held_at_an_hqplayer_each_land_on_their_own_row(node):
    """Read back in one list the shorter by a file named twice, or gone: every
    row after it was given the next one's track."""
    from playback.queue import items_for_owned_rows
    cur, held = node["cur"], []
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('Embedded') RETURNING id")
    cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                "SELECT av.album_id, '/mnt/NW', 'hqplayer', %s FROM album_variants av LIMIT 1 RETURNING id", (cur.fetchone()[0],))
    variant = cur.fetchone()[0]
    for n, track in enumerate(node["tracks"][:3]):
        cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, file_format) "
                    "VALUES (%s, %s, %s, 'FLAC') RETURNING id", (track, variant, f"/mnt/NW/{n}.flac"))
        held.append(cur.fetchone()[0])
    a, b, c = held
    cur.execute("DELETE FROM hqp_library_files WHERE id = %s", (b,))
    items = items_for_owned_rows([{"id": i, "location": "hqplayer"} for i in (a, b, a, c)])
    assert [it.track_id for it in items] == [node["tracks"][n] for n in (0, 0, 2)]
    assert len({id(it) for it in items}) == 3


# -- B-353: the stop kept across a restart -----------------------------------------


@pytest.fixture
def kept(node, monkeypatch):
    """The node whose queue is written when it is told to be: the persist the
    debounce writes a second later is written at once — what a restart finds
    is what the events wrote, nothing a stop of the node's flushed (a power
    cut)."""
    mgr = node["mgr"]
    monkeypatch.setattr(mgr, "_schedule_persist", mgr._persist_queue)
    return node


def _stored(node) -> dict:
    node["cur"].execute("SELECT value FROM user_settings WHERE key = 'player.queue'")
    row = node["cur"].fetchone()
    return row[0] if row else {}


def _restart(node, monkeypatch, *, output: str = "browser", attaches: bool = True, real: bool = False) -> dict:
    """The process gone with no stop of its own, and another started over the
    same database: the tracker's and the sessions' memory as a process starts
    with it, a new manager whose start (init_from_settings) restores the
    stored queue and attaches its output — which says where it rests, as
    every output's attach does; or, `attaches` False, attaches nothing (the
    output not answering), or, `real`, the browser output itself."""
    from playback import manager as manager_mod, sessions
    from playback.manager import PlaybackManager
    tracker, player = node["tracker"], node["player"]
    _written(node)
    for name, value in (("_play_session", None), ("_carried", False), ("_last_heard", None),
                        ("_sounding", False), ("_heard_open", False), ("_heard_owed", None)):
        monkeypatch.setattr(tracker, name, value, raising=False)
    monkeypatch.setattr(sessions, "_current", sessions._AS_STORED)
    fresh = PlaybackManager()
    monkeypatch.setattr(fresh, "_schedule_persist", fresh._persist_queue)
    fresh.lane.attach(node["proxy"])
    out = _Output(fresh._on_backend_status)
    out._queue = fresh.queue
    out.id = output

    def attach(kind, **cfg):
        if attaches:
            fresh._active = out
            fresh._on_backend_status(out, PlaybackStatus(state="stopped", queue_index=0))
    if not real:
        monkeypatch.setattr(fresh, "activate", attach)
        monkeypatch.setattr(fresh, "ensure_active", lambda: out)
    monkeypatch.setattr(player, "manager", fresh)
    monkeypatch.setattr(manager_mod, "manager", fresh)
    fresh.init_from_settings()
    return {**node, "mgr": fresh, "out": out}


def _stopped_then_restarted(kept, monkeypatch) -> dict:
    """B-353 as the master met it: the album stopped at its third track at
    1:15 (a person's Stop), then the node restarted."""
    _album(kept)
    _heard(kept, 3, 75.0)
    kept["mgr"]._on_backend_status(kept["out"], PlaybackStatus(state="stopped", queue_index=3))
    return _restart(kept, monkeypatch)


def test_a_stop_survives_a_restart_and_the_next_play_archives_it(kept, monkeypatch):
    """The next play after the restart archived the session with no stop, so
    its page said Play: the stop is kept with the queue where it settled, the
    start puts it back on its slot, and the archive writes it there."""
    from routers.home import get_listening_session
    node = _stopped_then_restarted(kept, monkeypatch)
    assert node["mgr"].latest_status["heard"] == {"index": 3, "track_id": node["tracks"][2],
                                                  "position": 75.0}
    played = _live(node)
    _another(node)
    assert _stops(node) == [(2, 75.0)]
    assert get_listening_session(played)["stop"] == {"position": 2, "seconds": 75.0}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_after_a_restart_the_session_pages_say_resume(kept, monkeypatch):
    """The page's own rule (app-shell.js sessionDotView) over what the server
    gives after the restart: the resting queue's stop on the status, then the
    archived session's — Resume at the stop, both times."""
    from routers.home import get_listening_session
    from tests.test_from_here_screen_js import _function, _node
    view = _function("sessionDotView(slots, positions, playlist, status, stop, chosen)")

    def page(slots, playlist, status, stop):
        return _node(f"'use strict';\n{view}\nconsole.log(JSON.stringify(sessionDotView("
                     f"{json.dumps(slots)}, {json.dumps(list(range(len(slots))))}, "
                     f"{json.dumps(playlist)}, {json.dumps(status)}, {json.dumps(stop)}, null)));")

    node = _stopped_then_restarted(kept, monkeypatch)
    live = [{"track_id": it.track_id} for it in node["mgr"].queue.snapshot()]
    resting = page(node["tracks"], live, node["mgr"].latest_status, None)
    assert (resting["dot"], resting["resume"]) == ({"position": 2, "seconds": 75.0}, True)
    played = _live(node)
    _another(node)
    _written(node)
    d = get_listening_session(played)
    live = [{"track_id": it.track_id} for it in node["mgr"].queue.snapshot()]
    archived = page([t["track_id"] for t in d["tracks"]], live, node["mgr"].latest_status, d["stop"])
    assert (archived["dot"], archived["resume"]) == ({"position": 2, "seconds": 75.0}, True)


def test_a_paused_queue_says_its_stop_after_a_restart(kept, monkeypatch):
    """The resting queue's status after the restart names where its listen
    stopped — a pause is such a stop — as it did before the restart."""
    _album(kept)
    _heard(kept, 2, 40.0)
    _heard(kept, 2, 40.5, state="paused")
    node = _restart(kept, monkeypatch)
    assert node["mgr"].latest_status["heard"] == {"index": 2, "track_id": node["tracks"][1],
                                                  "position": 40.0}


def test_a_stop_near_its_tracks_end_is_the_next_slots_start_after_a_restart(kept, monkeypatch):
    _album(kept)
    _heard(kept, 2, 195.0)
    kept["mgr"]._on_backend_status(kept["out"], PlaybackStatus(state="stopped", queue_index=2))
    node = _restart(kept, monkeypatch)
    assert node["mgr"].latest_status["heard"] == {"index": 3, "track_id": node["tracks"][2],
                                                  "position": 0.0}
    _another(node)
    assert _stops(node) == [(2, 0.0)]


def test_a_queue_heard_out_keeps_no_stop_across_a_restart(kept, monkeypatch):
    """Played to its end, the queue keeps its last second as it was heard —
    the near-end rule reads it as heard out, after the restart as before: no
    stop on the resting queue, and its session, closed at its end, is not
    archived again."""
    _album(kept)
    _heard(kept, 4, 199.0)
    kept["mgr"]._on_backend_status(kept["out"], PlaybackStatus(state="stopped", queue_index=4))
    assert _stored(kept)["heard"] == {"slot": 3, "second": 199.0, "length": 200.0, "open": False}
    node = _restart(kept, monkeypatch)
    assert "heard" not in node["mgr"].latest_status
    _another(node)
    assert _stops(node) == []


def test_a_play_cut_by_a_restart_keeps_the_start_of_the_track_it_played(kept, monkeypatch):
    """A power cut mid-play: no pause, no Stop. What is kept is the stop the
    last event settled — the track that played, at the second its listen
    began (another slot sounding is a listen's end); its seconds after are
    no event's, written by no tick. A cut before anything of a new queue
    sounded keeps no stop: the stop heard last is of the queue before."""
    _album(kept)
    for second in (1.0, 30.0, 90.0):
        _heard(kept, 2, second)
    node = _restart(kept, monkeypatch)
    assert node["mgr"].latest_status["heard"] == {"index": 2, "track_id": node["tracks"][1],
                                                  "position": 1.0}
    _another(node)
    assert _stops(node) == [(1, 1.0)]
    node = _restart(node, monkeypatch)                # the streamed album queued, none of it heard
    assert "heard" not in node["mgr"].latest_status
    _album(node)
    assert _stops(node) == [(1, 1.0)]                 # the streamed album's session: no stop


def _held_then_restarted(kept, monkeypatch, at: float, output: str = "browser") -> dict:
    """Slot 2 heard to `at` in a tab, out of hearing since, and the node
    started again — on the browser output itself, or on a stub of another."""
    tracker, mgr = kept["tracker"], kept["mgr"]
    scrobbled: list = []
    monkeypatch.setattr(tracker, "_lastfm_report", lambda method, *, track_id, **k: (
        scrobbled.append(track_id) if method == "scrobble" else None) or True)
    _album(kept)
    for second in range(0, int(at) + 1, 10):
        _heard(kept, 2, float(second))
    session = tracker._play_session
    mgr._on_backend_status(kept["out"], PlaybackStatus(
        state="stopped", position=at, length=200.0, queue_index=2, extra={
            "away": True, "resume": {"index": 2, "position": at, "item": mgr.queue.item_at(2)}}))
    node = _restart(kept, monkeypatch, output=output, real=output == "browser")
    return {**node, "began": session.started_at, "last": session.ended_at, "scrobbled": scrobbled}


def _listens(node) -> list:
    _written(node)
    node["cur"].execute("SELECT track_id::text, round(duration_listened)::int, completed, skipped, "
                        "started_at, ended_at FROM listening_history ORDER BY started_at")
    return node["cur"].fetchall()


@pytest.mark.parametrize("at", [70.0, 130.0], ids=["before the scrobble", "after it"])
def test_a_listen_held_for_a_tab_goes_on_over_a_restart(kept, monkeypatch, at):
    """The phone plays on out of hearing while the node starts anew: one row,
    begun where the first word of it was, and one scrobble (B-599)."""
    from tests.test_browser_output import Tab
    node = _held_then_restarted(kept, monkeypatch, at)
    out, second = node["mgr"]._active, node["tracks"][1]
    assert node["mgr"].latest_status["resume"] == {"index": 2, "position": at}
    tab = Tab(types.SimpleNamespace(b=out, mgr=node["mgr"]))
    held, after = (out._item_ident(node["mgr"].queue.item_at(slot)) for slot in (2, 3))
    tab.attach(claims=False, event="timeupdate", slot=2, at=at + 20.0, epoch=1, media=held)
    assert tab.words() == []
    for s in range(int(at) + 30, 200, 10):
        tab.post("timeupdate", 2, float(s), media=held)
    tab.post("advanced", 3, 0.0, media=after)
    ((track, heard, completed, skipped, began, _end),) = _listens(node)
    assert (track, heard, completed, skipped, began) == (second, 190, True, False, node["began"])
    assert node["scrobbled"] == [second]


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_the_nodes_own_restart_under_a_tab_is_one_listen(kept, monkeypatch, state):
    """It is the restart that ends the channel: no grace has run, and the tab
    plays on or stands paused. It came back to a second listen and scrobble."""
    from tests.test_browser_output import Tab
    tracker, mgr = kept["tracker"], kept["mgr"]
    scrobbled: list = []
    monkeypatch.setattr(tracker, "_lastfm_report", lambda method, *, track_id, **k: (
        scrobbled.append(track_id) if method == "scrobble" else None) or True)
    _album(kept)
    for second in range(0, 131, 10):
        _heard(kept, 2, float(second))
    if state == "paused":
        _heard(kept, 2, 130.0, state="paused")
    began = tracker._play_session.started_at
    mgr.activate(None, stop_old=False)              # the node's stop (routers.player.stop_status_poller)
    mgr.persist_owed()
    node = _restart(kept, monkeypatch, real=True)
    out = node["mgr"]._active
    held, after = (out._item_ident(node["mgr"].queue.item_at(slot)) for slot in (2, 3))
    tab = Tab(types.SimpleNamespace(b=out, mgr=node["mgr"]))
    tab.attach(claims=False, event="timeupdate" if state == "playing" else "paused", slot=2, at=130.0, epoch=1,
               media=held)
    for s in range(140, 200, 10):
        tab.post("timeupdate", 2, float(s), media=held)
    tab.post("advanced", 3, 0.0, media=after)
    ((track, heard, completed, skipped, start, _end),) = _listens(node)
    assert (track, heard, completed, skipped, start) == (node["tracks"][1], 190, True, False, began)
    assert scrobbled == [track]


@pytest.mark.parametrize("output", ["browser", "hqplayer"])
def test_a_listen_held_for_a_tab_that_never_comes_back_ends_where_it_was_heard(kept, monkeypatch, output):
    """Another track in another tab ends it, or the first word of another
    output the node starts on: at the last second heard, and at its time."""
    from tests.test_browser_output import Tab
    node = _held_then_restarted(kept, monkeypatch, 70.0, output=output)
    if output == "browser":
        assert _listens(node) == []
        tab = Tab(types.SimpleNamespace(b=node["mgr"]._active, mgr=node["mgr"]), "tab-2").attach()
        assert node["mgr"]._active.select(3)
        tab.post("playing", 3, 0.0, media=node["mgr"]._active._item_ident(node["mgr"].queue.item_at(3)))
    assert _listens(node) == [(node["tracks"][1], 70, False, False, node["began"], node["last"])]


def test_a_listen_kept_past_its_own_row_is_not_written_twice(kept, monkeypatch):
    """A power cut between the row and the queue's next write."""
    kept["cur"].execute("SELECT now()")
    began = kept["cur"].fetchone()[0]
    listen = {"mf": None, "tid": kept["tracks"][1], "start": began, "end": began, "dur": 70, "pct": 35,
              "comp": False, "skip": False}
    for _ in range(2):
        kept["tracker"]._write_listen(dict(listen))
    assert len(_listens(kept)) == 1


def test_a_stop_on_an_output_that_plays_nothing_with_no_node_stands(kept, monkeypatch):
    """The node's stop mid-play lets the output go untouched. Only HQPlayer
    plays on with no node past its stop (tests/test_hqp_reach.py): any other
    output's — the browser's here, whose listen is held beside it — is never
    open, and its first word after the start, stopped, leaves it where it
    was."""
    _album(kept)
    _heard(kept, 2, 1.0)
    _heard(kept, 2, 64.0)
    kept["mgr"].activate(None, stop_old=False)
    stored = _stored(kept)["heard"]
    assert stored.pop("listen")["second"] == 64.0           # held for the tab, which may play on
    assert stored == {"slot": 1, "second": 64.0, "length": 200.0, "open": False}
    node = _restart(kept, monkeypatch)
    assert node["mgr"].latest_status["heard"] == {"index": 2, "track_id": node["tracks"][1],
                                                  "position": 64.0}
    _another(node)
    assert _stops(node) == [(1, 64.0)]


@pytest.mark.parametrize("start", ["HQPlayer attached", "nothing attached"])
def test_an_open_stop_is_judged_by_the_output_the_start_attached_alone(kept, monkeypatch, start):
    """HQPlayer let go untouched mid-play at the node's stop: the stop is
    open. The HQPlayer the start attaches judges it by its first word —
    stopped, it went past the stop: gone. Where the start attached nothing
    (HQPlayer not answering), an output attached later says nothing of where
    that one went: its first word, stopped, leaves the stop."""
    _album(kept)
    monkeypatch.setattr(kept["out"], "id", "hqplayer")
    _heard(kept, 2, 1.0)
    _heard(kept, 2, 64.0)
    kept["mgr"].activate(None, stop_old=False)
    assert _stored(kept)["heard"] == {"slot": 1, "second": 64.0, "length": 200.0, "open": True}
    node = _restart(kept, monkeypatch, output="hqplayer", attaches=start == "HQPlayer attached")
    mgr, out = node["mgr"], node["out"]
    if start == "HQPlayer attached":
        assert "heard" not in mgr.latest_status and "heard" not in _stored(node)
        return
    mgr._active = out                                          # attached later
    mgr._on_backend_status(out, PlaybackStatus(state="stopped", queue_index=0))
    assert mgr.latest_status["heard"] == {"index": 2, "track_id": node["tracks"][1], "position": 64.0}


@pytest.mark.parametrize("output", ["browser", "hqplayer"])
def test_the_stop_is_kept_where_a_stretch_of_sound_ends_never_per_tick(kept, monkeypatch, output):
    """What writes the queue with its stop: another slot sounding (a listen's
    start, a listen's end), a pause, a Stop, another controller taking the
    output, the output gone (said again while it stays gone) and the output
    let go — a switch, a job's hold, the node's stop. A tick that only moves
    the second, and a resume of the same listen, write nothing. On HQPlayer,
    which plays on with no node, the stop is open where it may sound on
    past it — while it sounds (a queue edit's write mid-play among it),
    gone, let go untouched; on any other output never. The listen itself is
    kept with it for a tab alone, let go at the node's stop: it plays on
    (B-599)."""
    mgr, out = kept["mgr"], kept["out"]
    writes, listens = [], []
    persist = mgr._persist_queue
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: writes.append(1) or persist())
    _album(kept)
    monkeypatch.setattr(out, "id", output)
    on = output == "hqplayer"

    def said(status=None):
        """Writes since the last look, and the stop stored."""
        if status is not None:
            mgr._on_backend_status(out, status)
        n = len(writes)
        writes.clear()
        heard = _stored(kept).get("heard")
        listens.append((heard or {}).pop("listen", None))
        return n, heard

    def tick(state, slot, second, **extra):
        return said(PlaybackStatus(state=state, position=second, length=200.0, queue_index=slot,
                                   item=mgr.queue.item_at(slot), extra=extra))

    def stop(slot, second, open_):
        return {"slot": slot, "second": second, "length": 200.0, "open": open_}

    said()
    assert tick("playing", 1, 0.5) == (1, stop(0, 0.5, on))   # kept as it sounds
    assert [tick("playing", 1, s)[0] for s in (10.0, 20.0, 30.0)] == [0, 0, 0]
    assert tick("paused", 1, 30.2) == (1, stop(0, 30.0, False))
    assert tick("playing", 1, 31.0)[0] == 0                   # the same listen resumed
    mgr._schedule_persist()                                   # a queue edit's write as it plays
    assert said() == (1, stop(0, 31.0, on))
    assert tick("playing", 2, 0.4) == (1, stop(1, 0.4, on))
    assert tick("playing", 2, 50.0)[0] == 0
    assert tick("playing", 2, 51.0, taken=True) == (1, stop(1, 50.0, False))
    assert tick("playing", 2, 52.0)[0] == 0                   # taken back at its spot
    assert said(PlaybackStatus(state="disconnected")) == (1, stop(1, 52.0, on))
    assert said(PlaybackStatus(state="disconnected"))[0] == 0
    assert tick("playing", 2, 53.0)[0] == 0
    assert tick("stopped", 2, 0.0) == (1, stop(1, 53.0, False))
    assert tick("playing", 2, 54.0)[0] == 0
    mgr.activate(None, stop_old=False)                        # the node's stop lets it go
    assert said() == (1, stop(1, 54.0, on))
    assert (listens[-1] is not None, any(listens[:-1])) == (not on, False)
    mgr._active = out                                         # attached again
    tick("playing", 2, 55.0)
    mgr.activate(None)                                        # a switch away stops it
    assert said() == (1, stop(1, 55.0, False))
    mgr._active = out
    tick("playing", 2, 56.0)
    mgr.activate(None, by_hold=True, stop_old=False)          # a job's hold: the job stops it
    assert said() == (1, stop(1, 56.0, False))
    assert listens[-1] is None                                # that listen went on, and is no tab's held


def test_the_nodes_stop_writes_the_stop_the_debounce_still_holds(node, monkeypatch):
    """At the node's stop the output is let go (stop_status_poller) and the
    write the debounce holds goes then (persist_owed) — never left to a timer
    the process takes with it; with nothing owed, it writes nothing. The
    debounce held for the test's whole life: every write here is one
    persist_owed made."""
    from playback import manager as manager_mod
    mgr = node["mgr"]
    monkeypatch.delattr(mgr, "_schedule_persist")             # the debounce as it runs
    monkeypatch.setattr(manager_mod, "_PERSIST_AFTER_S", 3600.0)
    _album(node)
    _heard(node, 2, 10.0)                                      # a listen's start: owed
    mgr.persist_owed()
    assert _stored(node)["heard"] == {"slot": 1, "second": 10.0, "length": 200.0, "open": False}
    _heard(node, 2, 61.0)                                      # it plays on: nothing owed
    mgr.persist_owed()
    assert _stored(node)["heard"]["second"] == 10.0
    mgr.activate(None, stop_old=False)                         # let go mid-play: owed
    mgr.persist_owed()
    stored = _stored(node)["heard"]
    assert stored.pop("listen")["second"] == 61.0
    assert stored == {"slot": 1, "second": 61.0, "length": 200.0, "open": False}
