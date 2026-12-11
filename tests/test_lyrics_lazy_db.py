"""Lyrics since LYRICS-2 (2026-12-11, the owner's decisions on LYRICS-1's R1
and R3): Genius is gone, with what it gave the node, and a text is asked of
LRCLIB when a person plays or opens its track — the whole library only by
his switch, off unless he turns it on.

The data step (`db_migrate._remove_genius_lyrics`, `genius_lyrics_removed_v1`)
takes Genius's rows and every lyric vector that may be made of them, and puts
a track whose lyrics were Genius's alone back to "no lyrics yet": LRCLIB's old
miss would otherwise keep it out for good. The lazy rule: a play
(PlaybackManager._ask_lyrics), an open (GET /api/player/lyrics) and a stream's
lyrics enricher ask through lrclib.ask; the background's step asks nothing
until the switch is on, and then waits while HQPlayer plays here, as every
self-initiated pass does — a play's ask never waits.

LRCLIB is tests/test_lrclib.py's fake; the database is real — the module's
scratch database (conftest.scratch_dsn)."""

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

httpx = pytest.importorskip("httpx")

import database  # noqa: E402
import lrclib  # noqa: E402
from tests.test_lrclib import FakeLrclib, _record  # noqa: E402

VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import psycopg2
    import psycopg2.pool
    import db_pool
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(lrclib, "_next_at", 0.0)
    monkeypatch.setattr(lrclib, "_paused_until", 0.0)
    monkeypatch.setattr(lrclib, "PACE_S", 0.0)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, albums, external_metadata, embedding_models, "
                  "external_api_cooldown, user_settings CASCADE")
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def lrclib_fake(monkeypatch):
    """Every LrclibService the code makes answers from this fake."""
    fake = FakeLrclib()
    made = lrclib.LrclibService.__init__

    def init(self):
        made(self)
        self.client.close()
        self.client = httpx.Client(base_url=lrclib.LRCLIB_BASE_URL,
                                   transport=httpx.MockTransport(fake))
    monkeypatch.setattr(lrclib.LrclibService, "__init__", init)
    return fake


def _owned(cur, title: str, artist: str = "An Artist", album: str = "An Album",
           duration: int = 200) -> tuple:
    """An owned track: its id and its file's id."""
    track, art, alb = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (str(art), artist))
    cur.execute("SELECT id FROM artists WHERE name = %s", (artist,))
    art = cur.fetchone()[0]
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (str(track), title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (str(track), art))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (str(alb), album))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (str(alb), f"/music/{title}"))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, duration_seconds) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (str(track), cur.fetchone()[0], f"/music/{title}/01.flac", duration))
    return str(track), cur.fetchone()[0]


def _lyric(cur, track: str, source: str, text=None, instrumental=False):
    cur.execute("INSERT INTO track_lyrics (track_id, source, plain_lyrics, instrumental) "
                "VALUES (%s, %s, %s, %s)", (track, source, text, instrumental))


def _verdict(cur, track: str, source: str, status: str):
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, "
                "data, fetch_status) VALUES ('track', %s, %s, 'lyrics', '{}', %s)",
                (track, source, status))


def _vector(cur, track: str, model: str):
    cur.execute("INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index) "
                "VALUES (%s, %s, %s, 0)", (track, model, VECTOR))


def _model(cur) -> str:
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'bge-m3', 1024)",
                (model,))
    return model


def _ledger(cur, track: str):
    cur.execute("SELECT fetch_status::text FROM external_metadata WHERE entity_type = 'track' "
                "AND entity_id = %s AND source = 'lrclib' AND metadata_type = 'lyrics'", (track,))
    row = cur.fetchone()
    return row[0] if row else None


def _asked(fake) -> list:
    return [params["track_name"] for path, params in fake.requests if path == "/api/get"]


def _step(dsn: str) -> dict:
    import psycopg2
    import db_migrate
    conn = psycopg2.connect(dsn)
    try:
        return db_migrate._remove_genius_lyrics(conn)
    finally:
        conn.close()


# ── the Genius step ─────────────────────────────────────────────────────────

def test_genius_goes_with_every_vector_that_may_be_its_own_once(cur, lrclib_fake, scratch_dsn):
    model = _model(cur)
    alone, _ = _owned(cur, "Only Genius Had It")           # Genius's text, LRCLIB's old miss
    _lyric(cur, alone, "genius", "A line Genius had.")
    _verdict(cur, alone, "lrclib", "not_found")
    _verdict(cur, alone, "genius", "success")
    _vector(cur, alone, model)
    both, _ = _owned(cur, "Both Had It")                    # texts from both, one vector
    _lyric(cur, both, "lrclib", "A line LRCLIB had.")
    _lyric(cur, both, "genius", "A longer line Genius had, the one embedded.")
    _verdict(cur, both, "lrclib", "success")
    _vector(cur, both, model)
    lrc, _ = _owned(cur, "Only LRCLIB Had It")
    _lyric(cur, lrc, "lrclib", "Another line LRCLIB had.")
    _verdict(cur, lrc, "lrclib", "success")
    _vector(cur, lrc, model)
    mark, _ = _owned(cur, "Genius Called It Instrumental")  # a mark, no text, no vector
    _lyric(cur, mark, "genius", None, instrumental=True)
    _verdict(cur, mark, "lrclib", "error")
    miss, _ = _owned(cur, "Nobody Had It")
    _verdict(cur, miss, "lrclib", "not_found")
    _verdict(cur, miss, "genius", "not_found")
    cur.execute("INSERT INTO external_api_cooldown (source, cooldown_until, reason) "
                "VALUES ('genius', now() + interval '1 hour', 'HTTP 429')")

    assert _step(scratch_dsn) == {"rows": 3, "texts": 2, "vectors": 2, "chunks": 2,
                       "tracks_without_lyrics": 2, "lrclib_verdicts_cleared": 2,
                       "fetch_states": 2}

    cur.execute("SELECT track_id::text, source FROM track_lyrics ORDER BY 1, 2")
    assert sorted(cur.fetchall()) == sorted([(both, "lrclib"), (lrc, "lrclib")])
    cur.execute("SELECT track_id::text FROM lyrics_embeddings")
    assert [r[0] for r in cur.fetchall()] == [lrc]
    # the tracks whose lyrics were Genius's alone have none yet, and no verdict
    # keeps them out; LRCLIB's own word on the others stands
    assert (_ledger(cur, alone), _ledger(cur, mark)) == (None, None)
    assert (_ledger(cur, both), _ledger(cur, lrc), _ledger(cur, miss)) == (
        "success", "success", "not_found")
    cur.execute("SELECT count(*) FROM external_metadata WHERE source = 'genius'")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM external_api_cooldown")
    assert cur.fetchone()[0] == 0

    # the track with LRCLIB's text too has its vector made again, from it
    import lyrics_embeddings
    from sqlalchemy import text
    with database.SessionLocal() as db:
        pending = db.execute(text(lyrics_embeddings.pending_sql())).fetchall()
    assert [(str(r.track_id), r.plain_lyrics) for r in pending] == [(both, "A line LRCLIB had.")]

    # again: nothing left to take
    assert _step(scratch_dsn) == {"rows": 0, "texts": 0, "vectors": 0, "chunks": 0,
                       "tracks_without_lyrics": 0, "lrclib_verdicts_cleared": 0,
                       "fetch_states": 0}

    # a track whose lyrics were Genius's alone is due: its play asks LRCLIB
    lrclib_fake.records.append(_record("Only Genius Had It", "An Artist", "An Album", 200,
                                       plain="A line LRCLIB has now."))
    assert lrclib.ask(alone, "Only Genius Had It", "An Artist", "An Album", 200) == "plain"
    assert _asked(lrclib_fake) == ["Only Genius Had It"]


# ── the lazy rule ───────────────────────────────────────────────────────────

def test_a_play_asks_the_track_it_plays_once_and_never_what_it_holds(cur, lrclib_fake):
    from playback.manager import PlaybackManager
    from playback.queue import QueueItem
    lrclib_fake.records.append(_record("A Played Song", "An Artist", "An Album", 200,
                                       synced="[00:01.00] A line"))
    played, file_id = _owned(cur, "A Played Song")
    held, _ = _owned(cur, "A Song With Lyrics")
    _lyric(cur, held, "lrclib", "Its line.")
    missed, _ = _owned(cur, "A Song LRCLIB Lacks")
    _verdict(cur, missed, "lrclib", "not_found")

    manager = types.SimpleNamespace(_lyrics_key=None)

    def play(track, title, excerpt=False):
        PlaybackManager._ask_lyrics(manager, QueueItem(
            track_id=track, media_file_id=None, source={"kind": "track"}, title=title,
            artist="An Artist", album="An Album", duration_seconds=30.0 if excerpt else 200.0,
            excerpt=excerpt))

    for _ in range(3):                                   # the status ticks of one play
        play(played, "A Played Song")
    play(held, "A Song With Lyrics")
    play(missed, "A Song LRCLIB Lacks")
    deadline = time.monotonic() + 5
    while _ledger(cur, played) != "success" and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.1)
    assert _asked(lrclib_fake) == ["A Played Song"]
    assert [p.get("duration") for path, p in lrclib_fake.requests] == ["200"]
    cur.execute("SELECT synced_lyrics FROM track_lyrics WHERE track_id = %s", (played,))
    assert cur.fetchone()[0] == "[00:01.00] A line"


def test_an_excerpt_is_asked_by_its_names_not_the_clips_length(cur, lrclib_fake):
    from playback.manager import PlaybackManager
    from playback.queue import QueueItem
    track, _ = _owned(cur, "An Excerpted Song")
    PlaybackManager._ask_lyrics(types.SimpleNamespace(_lyrics_key=None), QueueItem(
        track_id=track, media_file_id=None, source={"kind": "proxy", "token": "t"},
        title="An Excerpted Song", artist="An Artist", album="An Album",
        duration_seconds=30.0, excerpt=True))
    deadline = time.monotonic() + 5
    while not lrclib_fake.requests and time.monotonic() < deadline:
        time.sleep(0.02)
    assert lrclib_fake.requests[0] == ("/api/get", {"track_name": "An Excerpted Song",
                                                    "artist_name": "An Artist",
                                                    "album_name": "An Album"})


def test_an_open_asks_the_track_it_opens(cur, lrclib_fake):
    from routers import player
    lrclib_fake.records.append(_record("An Opened Song", "An Artist", "An Album", 200,
                                       plain="An opened line."))
    track, file_id = _owned(cur, "An Opened Song")
    answer = player.get_lyrics(file_id)
    assert (answer["track_id"], answer["source"], answer["plain_lyrics"]) == (
        track, "lrclib", "An opened line.")
    assert player.get_lyrics(file_id)["plain_lyrics"] == "An opened line."
    assert _asked(lrclib_fake) == ["An Opened Song"]


def test_the_background_asks_nothing_until_the_whole_library_switch_is_on(cur, lrclib_fake):
    import background_enrichment
    from routers import settings
    for title in ("First Song", "Second Song"):
        _owned(cur, title)
    assert settings.lyrics_whole_library_on() is False
    assert background_enrichment._step_lyrics(50) == {}
    assert lrclib_fake.requests == []

    assert settings.set_lyrics(settings.LyricsReq(whole_library=True))["whole_library"] is True
    stats = background_enrichment._step_lyrics(50)
    assert stats == {"processed": 2, "found": 0, "not_found": 2, "errors": 0}
    assert sorted(_asked(lrclib_fake)) == ["First Song", "Second Song"]

    settings.set_lyrics(settings.LyricsReq(whole_library=False))
    _owned(cur, "Third Song")
    assert background_enrichment._step_lyrics(50) == {}
    assert len(_asked(lrclib_fake)) == 2


def test_the_whole_library_waits_while_hqplayer_plays_and_a_play_does_not(cur, lrclib_fake,
                                                                          monkeypatch):
    """CLAUDE.md: background work waits at an item's seam while HQPlayer
    plays on this machine; a person's own play never waits."""
    import background_enrichment
    from desktop.p2p import load_meter
    from routers import settings
    monkeypatch.setattr(background_enrichment, "_said", lambda line: None)
    monkeypatch.setattr(background_enrichment, "_waiting", lambda held: None)
    _owned(cur, "A Library Song")
    played, _ = _owned(cur, "A Played Song")
    settings.set_lyrics(settings.LyricsReq(whole_library=True))
    load_meter.listening.set(True, source="test")
    try:
        drained = {}
        runner = threading.Thread(target=lambda: drained.update(background_enrichment._step_lyrics(50)))
        runner.start()
        assert lrclib.ask(played, "A Played Song", "An Artist", "An Album", 200) == "not_found"
        time.sleep(0.2)
        assert _asked(lrclib_fake) == ["A Played Song"] and runner.is_alive()
    finally:
        load_meter.listening.set(False, source="test")
    runner.join(5)
    assert not runner.is_alive()
    assert drained["processed"] == 1 and _asked(lrclib_fake) == ["A Played Song", "A Library Song"]


def test_a_stream_and_its_play_ask_once_and_a_cooling_source_is_not_asked(cur, lrclib_fake,
                                                                          monkeypatch):
    """The stream's lyrics enricher asks through the play's own lrclib.ask:
    one ask a track at a time, the second caller given the first's answer.
    While LRCLIB cools down nothing is sent and nothing recorded."""
    import api_cooldown
    from datetime import datetime, timedelta, timezone
    track, _ = _owned(cur, "A Streamed Song")
    gate = threading.Event()
    real_get = lrclib.LrclibService.get_lyrics

    def slow_get(self, *a, **k):
        gate.wait(5)
        return real_get(self, *a, **k)
    monkeypatch.setattr(lrclib.LrclibService, "get_lyrics", slow_get)
    answers = []
    callers = [threading.Thread(target=lambda: answers.append(
        lrclib.ask(track, "A Streamed Song", "An Artist", "An Album", 200))) for _ in range(2)]
    for c in callers:
        c.start()
    time.sleep(0.2)
    gate.set()
    for c in callers:
        c.join(5)
    assert answers == ["not_found", "not_found"] and _asked(lrclib_fake) == ["A Streamed Song"]

    other, _ = _owned(cur, "A Song Asked While Cooling")
    monkeypatch.setitem(api_cooldown._cache, "lrclib",
                        datetime.now(timezone.utc) + timedelta(minutes=30))
    assert lrclib.ask(other, "A Song Asked While Cooling", "An Artist") == "waiting"
    assert _ledger(cur, other) is None and len(lrclib_fake.requests) == 2
