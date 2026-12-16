"""LASTFM-WORKER-2 Part B (the owner's word of 2026-12-15): the node's own
copy of Last.fm follows the Worker's clock and a cap of its own
(backend/lastfm_layer.py). An answer is kept until the Worker's word on it,
then the top set and a page ask it again; "not found" and "no bio" hold a
year; what no one here engages with and no page opened within 30 days goes,
and its vectors stay, embedded again only if their text comes back changed;
under the cap, the bottom of the node's own rank goes first. A person's ask
says so to the Worker, the background's does not; the top set is asked by
name, canonised or not. 9.3's step is written here and run by this test
alone.

Last.fm's road is a fake Worker at the node's one door to it
(tests/lastfm_fakes.py); the database is real (conftest.scratch_dsn)."""

import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import background_enrichment  # noqa: E402
import database  # noqa: E402
import lastfm  # noqa: E402
from tests.lastfm_fakes import FakeWorker, artist_info  # noqa: E402

pytestmark = pytest.mark.lastfm_asks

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
    monkeypatch.setattr(lastfm, "_asked", {})
    monkeypatch.setattr(lastfm, "_asking", set())
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("TRUNCATE artists, tracks, albums, genres, tags, external_metadata, lastfm_calls, "
                  "lastfm_shares, listening_history, embedding_models CASCADE")
        c.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'bge', 1024)",
                  (str(uuid.uuid4()),))
        yield c
    conn.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    return FakeWorker().install(monkeypatch)


@pytest.fixture
def woken(monkeypatch):
    from routers import artists as artists_router
    done = threading.Semaphore(0)
    monkeypatch.setattr(artists_router, "wake_artist_clients", lambda ids: done.release())
    return lambda: done.acquire(timeout=30)


def _artist(cur, name: str, owned_secs=None, listened_secs=None) -> str:
    """An artist on a track of his own; a file of it when `owned_secs`, a
    completed listen of it yesterday when `listened_secs` — engaged, either."""
    artist, track = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{name} song"))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (track, artist))
    if owned_secs is not None:
        album = _album(cur, f"{name} album", owned=True)
        cur.execute("UPDATE media_files SET track_id = %s, duration_seconds = %s "
                    "WHERE album_variant_id IN (SELECT id FROM album_variants WHERE album_id = %s)",
                    (track, owned_secs, album))
    if listened_secs is not None:
        cur.execute("INSERT INTO listening_history (track_id, started_at, duration_listened, completed, "
                    "skipped) VALUES (%s, now() - INTERVAL '1 day', %s, TRUE, FALSE)", (track, listened_secs))
    return artist


def _album(cur, title: str, owned: bool) -> str:
    """An album; with a file of a track of its own when `owned`."""
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
    if owned:
        track = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{title} track"))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                    (album, f"/music/{title}"))
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, duration_seconds) "
                    "VALUES (%s, %s, %s, 200)", (track, cur.fetchone()[0], f"/music/{title}/01.flac"))
    return album


def _stub(cur, name: str) -> str:
    """A name with no track: a page's artist no one here engages with."""
    artist = str(uuid.uuid4())
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, name))
    return artist


def _layer(cur, artist: str, *, expires: str, opened=None, tags=("dream pop",), similar=None) -> None:
    """His Last.fm layer as a fetch leaves it: a bio, tags, similars (a stub
    each), every part kept until `expires` (an SQL time), his page opened
    at `opened`."""
    cur.execute(f"""INSERT INTO artist_bios (artist_id, source, summary, content, url, listeners, playcount,
                                             info_expires_at, tags_expires_at, similar_expires_at, opened_at)
                    VALUES (%s, 'lastfm', 'A band.', 'A band from Oulu.', 'https://www.last.fm/music/x', 5, 9,
                            {expires}, {expires}, {expires}, {opened or 'NULL'})""", (artist,))
    for name in tags:
        cur.execute("INSERT INTO tags (id, name) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
                    (str(uuid.uuid4()), name))
        cur.execute("INSERT INTO artist_tags (artist_id, tag_id, weight, source) "
                    "SELECT %s, id, 100, 'lastfm' FROM tags WHERE name = %s", (artist, name))
    for name in similar or ():
        stub = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (stub, name))
        cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%s, %s, 0.5, 'lastfm')", (artist, stub))
    cur.execute("UPDATE artists SET last_similar_sync = now(), bio_gender = 'female', is_vocalist = 'vocal' "
                "WHERE id = %s", (artist,))


def _vectors(cur, artist: str, md5=None) -> None:
    cur.execute("INSERT INTO artist_bio_embeddings (artist_id, model_id, vector, chunk_index, text_rule, "
                "text_md5) SELECT %s, id, %s, 0, 2, %s FROM embedding_models", (artist, VECTOR, md5))


def _has(cur, sql: str, *args) -> int:
    cur.execute(sql, args)
    return cur.fetchone()[0]


def _keep_to_cap(**kw):
    import lastfm_layer
    with database.get_db_context() as db:
        return lastfm_layer.keep_to_cap(db, **kw)


def _due(cur, fragment: str, artist: str) -> bool:
    return _has(cur, f"SELECT count(*) FROM artists a WHERE a.id = %s AND {fragment}", artist) == 1


# -- the clock --------------------------------------------------------------------


def test_the_nodes_cap_is_fifty_megabytes():
    import lastfm_layer
    assert lastfm_layer.LAYER_CAP_BYTES == 50_000_000


def test_a_not_found_and_a_no_bio_hold_a_year(cur):
    """Last.fm's "not found" and its "found, no bio" keep an artist out of
    every ask a year (90 days before), an error 7 days."""
    from sql_queries import ARTIST_BIO_DUE
    for status, days, due in (("not_found", 100, False), ("not_found", 300, False), ("not_found", 370, True),
                              ("success", 200, False), ("success", 370, True),
                              ("error", 6, False), ("error", 8, True)):
        artist = _artist(cur, f"{status} {days}", owned_secs=100)
        cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data, "
                    "fetch_status, updated_at) VALUES ('artist', %s, 'lastfm', 'bio', '{}', %s, "
                    "now() - make_interval(days => %s))", (artist, status, days))
        assert _due(cur, ARTIST_BIO_DUE, artist) is due, (status, days)


def test_an_answer_is_kept_until_the_workers_word_then_the_top_set_asks_it_again(cur, sent):
    """The top set's three calls keep each answer until the Worker's
    expires_at; no pass asks before it, the first pass after it asks the
    three again — a refreshed copy, never a static one."""
    artist = _artist(cur, "Slowdive", owned_secs=300)
    sent.artists["Slowdive"] = artist_info("Slowdive")
    until = (datetime.now(timezone.utc) + timedelta(days=20)).replace(hour=0, minute=0, second=0, microsecond=0)
    sent.expires_at = until.isoformat().replace("+00:00", "Z")

    background_enrichment._step_missing_artists(30)
    assert sent.methods() == ["artist.getInfo", "artist.getTopTags", "artist.getSimilar"]
    cur.execute("SELECT info_expires_at, tags_expires_at, similar_expires_at FROM artist_bios "
                "WHERE artist_id = %s", (artist,))
    assert cur.fetchone() == (until, until, until)

    background_enrichment._step_missing_artists(30)
    assert len(sent.log) == 3

    cur.execute("UPDATE artist_bios SET tags_expires_at = now() - INTERVAL '1 hour' WHERE artist_id = %s",
                (artist,))
    sent.top_tags = [{"name": "dream pop", "count": 100, "url": "https://www.last.fm/tag/dream+pop"}]
    background_enrichment._step_missing_artists(30)
    assert sent.methods()[3:] == ["artist.getTopTags"]
    # the refreshed answer is the copy: a tag Last.fm no longer gives goes
    cur.execute("SELECT t.name FROM artist_tags x JOIN tags t ON t.id = x.tag_id WHERE x.artist_id = %s",
                (artist,))
    assert [r[0] for r in cur.fetchall()] == ["dream pop"]

    cur.execute("UPDATE artist_bios SET info_expires_at = now() - INTERVAL '1 hour', "
                "similar_expires_at = now() - INTERVAL '1 hour' WHERE artist_id = %s", (artist,))
    background_enrichment._step_missing_artists(30)
    assert sent.methods()[4:] == ["artist.getInfo", "artist.getSimilar"]


def test_an_answer_the_worker_did_not_date_is_kept_a_day(cur, sent):
    """An answer with no expires_at (or one under a day) is kept a day: the
    background never asks it again at every pass."""
    artist = _artist(cur, "Lush", owned_secs=300)
    sent.artists["Lush"] = artist_info("Lush")
    background_enrichment._step_missing_artists(30)
    assert _has(cur, "SELECT count(*) FROM artist_bios WHERE artist_id = %s AND info_expires_at "
                     "BETWEEN now() + INTERVAL '23 hours' AND now() + INTERVAL '25 hours'", artist) == 1
    background_enrichment._step_missing_artists(30)
    assert len(sent.log) == 3


def test_a_refresh_last_fm_answers_not_found_keeps_the_copy_and_waits_out_the_verdict(cur, sent):
    """An expired copy whose refresh Last.fm answers "not found" stays as it
    was, and is not asked again every pass: the verdict's year holds every
    part of it."""
    artist = _artist(cur, "Gone Band", owned_secs=300)
    _layer(cur, artist, expires="now() - INTERVAL '1 day'")
    background_enrichment._step_missing_artists(30)
    assert sent.methods() == ["artist.getInfo"]
    background_enrichment._step_missing_artists(30)
    assert len(sent.log) == 1
    assert _has(cur, "SELECT count(*) FROM artist_bios WHERE artist_id = %s AND summary = 'A band.'", artist) == 1


def test_an_opened_page_says_a_person_waits_and_a_show_and_the_background_do_not(cur, sent):
    """A page is what a person waits for (lastfm.PAGE); Now Playing and the
    queue's next item are shown, not asked: they would spend the key's
    person claims at the Worker on what no one opened."""
    sent.artists["Ride"] = artist_info("Ride")
    for lane in (lastfm.PAGE, lastfm.PERSON, lastfm.BACKGROUND):
        lastfm.LastFmService(lane).get_artist_info("Ride", ("info",))
    assert sent.persons == [True, False, False]


def test_the_top_set_is_asked_by_name_canonised_or_not(cur, sent):
    """Canonisation is no gate and no key (the design session's call of
    2026-12-16): a canonised artist of the top set is asked by his name, as
    one who is not; his MBID only by B-407's narrow second ask."""
    canonised = _artist(cur, "Cocteau Twins", owned_secs=500)
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence, name) "
                "VALUES (%s, %s, 'name_exact', 'Cocteau Twins')", (str(uuid.uuid4()), canonised))
    _artist(cur, "Pale Saints", owned_secs=400)
    sent.artists.update({n: artist_info(n) for n in ("Cocteau Twins", "Pale Saints")})
    background_enrichment._step_missing_artists(30)
    asked = [req for path, req in sent.requests if path == "/v1/artist/info"]
    assert asked == [{"artist": "Cocteau Twins"}, {"artist": "Pale Saints"}]


# -- what is embedded again ----------------------------------------------------------


def test_a_bio_is_embedded_again_only_when_its_text_changed(cur, sent):
    """A vector made before the digest reads as made from the stored text;
    a refresh that brings the same text leaves it, one that changed the text
    makes the bio due for the vectors' step again."""
    import enrichment_embeddings
    artist = _artist(cur, "Chapterhouse", owned_secs=300)
    sent.artists["Chapterhouse"] = artist_info("Chapterhouse", summary="A band.", content="A band from Reading.")

    def pending() -> bool:
        pending_sql = enrichment_embeddings.bio_pending_sql().replace(":rule", "%(rule)s")
        cur.execute(f"SELECT count(*) FROM ({pending_sql}) p WHERE p.artist_id = %(a)s",
                    {"a": artist, "rule": enrichment_embeddings.BIO_TEXT_RULE})
        return cur.fetchone()[0] == 1

    with database.get_db_context() as db:
        lastfm.LastFmService(lastfm.BACKGROUND).enrich_artist(db, artist, "Chapterhouse", ("info",))
    assert pending()
    _vectors(cur, artist)                       # made before the digest was kept
    assert not pending()

    with database.get_db_context() as db:       # the same text again
        lastfm.LastFmService(lastfm.BACKGROUND).enrich_artist(db, artist, "Chapterhouse", ("info",))
    assert not pending()

    sent.artists["Chapterhouse"] = artist_info("Chapterhouse", summary="A band.",
                                               content="A band from Reading, who split in 1994.")
    with database.get_db_context() as db:
        lastfm.LastFmService(lastfm.BACKGROUND).enrich_artist(db, artist, "Chapterhouse", ("info",))
    assert pending()


# -- the cap ----------------------------------------------------------------------------


def test_the_cap_removes_an_unengaged_artists_expired_layer_and_keeps_the_rest(cur):
    engaged = _artist(cur, "Engaged", owned_secs=300)
    opened = _stub(cur, "Opened")
    gone = _stub(cur, "Gone")
    fresh = _stub(cur, "Fresh")
    _layer(cur, engaged, expires="now() - INTERVAL '40 days'")
    _layer(cur, opened, expires="now() - INTERVAL '40 days'", opened="now() - INTERVAL '5 days'")
    _layer(cur, gone, expires="now() - INTERVAL '1 day'", opened="now() - INTERVAL '31 days'",
           similar=("Stub of Gone",))
    _layer(cur, fresh, expires="now() + INTERVAL '1 day'")
    for artist in (engaged, opened, gone, fresh):
        _vectors(cur, artist)
    # similars stored before any bio row (the top set's backfill), answered 31 days ago
    loose = _stub(cur, "Loose")
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Stub of Loose')", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                "SELECT %s, id, 0.5, 'lastfm' FROM artists WHERE name = 'Stub of Loose'", (loose,))
    cur.execute("UPDATE artists SET last_similar_sync = now() - INTERVAL '31 days' WHERE id = %s", (loose,))
    owned_genre, phantom_genre, opened_genre = (str(uuid.uuid4()) for _ in range(3))
    for genre, name, album, at in ((owned_genre, "shoegaze", _album(cur, "Owned", True), None),
                                   (phantom_genre, "dream pop", _album(cur, "Phantom", False), None),
                                   (opened_genre, "noise pop", _album(cur, "Phantom 2", False),
                                    "now() - INTERVAL '2 days'")):
        cur.execute("INSERT INTO genres (id, name) VALUES (%s, %s)", (genre, name))
        cur.execute("INSERT INTO album_genres (album_id, genre_id, source) VALUES (%s, %s, 'mb')", (album, genre))
        cur.execute(f"INSERT INTO genre_descriptions (genre_id, source, summary, expires_at, opened_at) "
                    f"VALUES (%s, 'lastfm', 'A genre.', now() - INTERVAL '1 day', {at or 'NULL'})", (genre,))

    out = _keep_to_cap()
    assert (out["artists"], out["genres"], out["evicted"]) == (2, 1, 0)
    assert _has(cur, "SELECT count(*) FROM similar_artists WHERE artist_id = %s", loose) == 0

    cur.execute("SELECT artist_id FROM artist_bios")
    assert {r[0] for r in cur.fetchall()} == {engaged, opened, fresh}
    assert _has(cur, "SELECT count(*) FROM artist_tags WHERE artist_id = %s", gone) == 0
    assert _has(cur, "SELECT count(*) FROM similar_artists WHERE artist_id = %s", gone) == 0
    assert _has(cur, "SELECT count(*) FROM artists WHERE name = 'Stub of Gone'") == 1
    assert _has(cur, "SELECT last_similar_sync IS NULL FROM artists WHERE id = %s", gone)
    # what was derived from it stays: his vectors (their text's digest pinned), his gender and voice
    assert _has(cur, "SELECT count(*) FROM artist_bio_embeddings WHERE artist_id = %s AND text_md5 = "
                     "md5('A band.' || E'\\n' || 'A band from Oulu.')::uuid", gone) == 1
    assert _has(cur, "SELECT bio_gender = 'female' AND is_vocalist = 'vocal' FROM artists WHERE id = %s", gone)
    cur.execute("SELECT genre_id FROM genre_descriptions")
    assert {r[0] for r in cur.fetchall()} == {owned_genre, opened_genre}
    # idempotent
    again = _keep_to_cap()
    assert (again["artists"], again["genres"], again["evicted"], again["bytes"]) == (0, 0, 0, out["bytes"])


def test_under_the_cap_the_bottom_of_the_rank_goes_first(cur):
    """Past the cap, whole items go from the bottom of the node's own rank:
    the top set's last first (here every artist is in it: the floor)."""
    import lastfm_layer
    names = ("Most Heard", "Heard", "Least Heard")
    artists = [_artist(cur, n, owned_secs=100, listened_secs=secs) for n, secs in zip(names, (900, 500, 100))]
    for artist in artists:
        _layer(cur, artist, expires="now() + INTERVAL '10 days'")
    with database.get_db_context() as db:
        each = lastfm_layer.layer_bytes(db) // 3
    assert _keep_to_cap(cap=2 * each)["evicted"] == 1
    cur.execute("SELECT a.name FROM artist_bios ab JOIN artists a ON a.id = ab.artist_id ORDER BY a.name")
    assert [r[0] for r in cur.fetchall()] == ["Heard", "Most Heard"]


def test_an_opened_page_is_marked_whatever_it_asks(cur, sent, woken):
    """A person opened his page: what it shows is kept 30 days from that day,
    a row its own fetch wrote too; past the Worker's word the page asks again."""
    kept = _artist(cur, "Opened Page")
    _layer(cur, kept, expires="now() + INTERVAL '10 days'")
    assert lastfm.ask_page(kept, "Opened Page") is None          # nothing due: nothing asked
    assert sent.log == []

    new = _stub(cur, "Never Asked")
    sent.artists["Never Asked"] = artist_info("Never Asked")
    assert lastfm.ask_page(new, "Never Asked") == "pending"
    assert woken()

    expired = _artist(cur, "Expired Page")
    _layer(cur, expired, expires="now() - INTERVAL '1 hour'")
    sent.artists["Expired Page"] = artist_info("Expired Page")
    assert lastfm.ask_page(expired, "Expired Page") == "pending"
    assert woken()

    assert sent.log[3:] == [("artist.getInfo", "Expired Page"), ("artist.getTopTags", "Expired Page"),
                            ("artist.getSimilar", "Expired Page")]
    cur.execute("SELECT count(*) FROM artist_bios WHERE opened_at > now() - INTERVAL '1 minute' "
                "AND artist_id IN (%s, %s, %s)", (kept, new, expired))
    assert cur.fetchone()[0] == 3

    # the same process, a day later, past the Worker's word again: asked again
    cur.execute("UPDATE artist_bios SET info_expires_at = now() - INTERVAL '1 hour' WHERE artist_id = %s",
                (expired,))
    assert lastfm.ask_page(expired, "Expired Page") is None      # asked today
    lastfm._asked[("page", expired)] -= 86_400
    assert lastfm.ask_page(expired, "Expired Page") == "pending"
    assert woken()
    assert sent.log[6:] == [("artist.getInfo", "Expired Page")]


# -- 9.3 ------------------------------------------------------------------------------------


def test_forget_all_deletes_every_lastfm_row_and_what_was_derived_from_it(cur):
    """9.3's step, run by this test alone: every Last.fm row, the bios' and
    genres' vectors, a track's vector made with its artist's tags or before
    that was marked, the bio's gender and the voice; a track's vector known
    free of Last.fm and MusicBrainz's word stay."""
    import lastfm_layer
    artist = _artist(cur, "Forgotten", owned_secs=300)
    _layer(cur, artist, expires="now() + INTERVAL '10 days'", similar=("A Similar",))
    _vectors(cur, artist)
    genre = str(uuid.uuid4())
    cur.execute("INSERT INTO genres (id, name) VALUES (%s, 'ambient')", (genre,))
    cur.execute("INSERT INTO genre_descriptions (genre_id, source, summary) VALUES (%s, 'lastfm', 'Calm.')",
                (genre,))
    cur.execute("INSERT INTO genre_desc_embeddings (genre_id, model_id, vector) "
                "SELECT %s, id, %s FROM embedding_models", (genre, VECTOR))
    marks = {}
    for mark in (True, None, False):
        track = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'x')", (track,))
        cur.execute("INSERT INTO text_embeddings (track_id, model_id, vector, lastfm_tags) "
                    "SELECT %s, id, %s, %s FROM embedding_models", (track, VECTOR, mark))
        marks[mark] = track
    cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data, "
                "fetch_status) VALUES ('artist', %s, 'lastfm', 'bio', '{}', 'not_found')", (str(uuid.uuid4()),))
    cur.execute("UPDATE artists SET lastfm_mbid = %s WHERE id = %s", (str(uuid.uuid4()), artist))

    with database.get_db_context() as db:
        out = lastfm_layer.forget_all(db)

    assert out["artist_bios"] == 1 and out["genre_descriptions"] == 1
    for table in ("artist_bios", "artist_tags", "similar_artists", "genre_descriptions",
                  "artist_bio_embeddings", "genre_desc_embeddings"):
        assert _has(cur, f"SELECT count(*) FROM {table}") == 0, table
    assert _has(cur, "SELECT count(*) FROM external_metadata WHERE source = 'lastfm'") == 0
    cur.execute("SELECT track_id FROM text_embeddings")
    assert [r[0] for r in cur.fetchall()] == [marks[False]]
    cur.execute("SELECT bio_gender, is_vocalist::text, lastfm_mbid, last_similar_sync FROM artists WHERE id = %s",
                (artist,))
    assert cur.fetchone() == (None, "unknown", None, None)
