"""Placing imported scrobbles on canonical tracks (backend/canon/scrobbles.py).

On a real PostgreSQL — a throwaway database built from the migrations, the
connection pool and the SQLAlchemy sessions pointed at it — with a hand-built
MusicBrainz catalogue: two namesakes called Sade, each with their own songs.
Skipped where there is no cluster.
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")
scrobbles = pytest.importorskip("canon.scrobbles")

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_scrobble_canon_test"
T0 = datetime(2026, 9, 20, 18, 0, tzinfo=timezone.utc)
SADE, OTHER_SADE = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
KISS_REC, SMOOTH_REC = "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444"


@pytest.fixture(scope="module")
def dsn():
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the scrobble canon test: {e}")
    admin.autocommit = True
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, DBNAME)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DBNAME}")
    conn = psycopg2.connect(dbname=DBNAME, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


@pytest.fixture
def db(dsn, monkeypatch):
    import database
    import db_pool
    import mb_backend
    from sqlalchemy.orm import sessionmaker
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=dsn, options="-c timezone=UTC")
    engine = database.make_engine(dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    conn = psycopg2.connect(dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("""TRUNCATE pending_scrobbles, pending_scrobble_artists, tracks, albums,
                                artists, mb_artist, mb_artist_credit_name, mb_recording, mb_track,
                                mb_release_group, mb_release CASCADE""")
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '"x"')
                       ON CONFLICT (key) DO NOTHING""")
        # Two namesakes. Sade (1) sings Kiss of Life and Smooth Operator; the
        # other Sade (2) has a song of her own.
        cur.execute("""INSERT INTO mb_artist (id, gid, name) VALUES
                         (1, %s, 'Sade'), (2, %s, 'Sade')""", (SADE, OTHER_SADE))
        cur.execute("""INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name)
                       VALUES (10, 0, 1, 'Sade'), (20, 0, 2, 'Sade')""")
        cur.execute("""INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES
                         (100, %s, 'Kiss of Life', 10, 330000),
                         (101, %s, 'Smooth Operator', 10, 298000),
                         (200, %s, 'Nothing Like Hers', 20, 200000)""",
                    (KISS_REC, SMOOTH_REC, str(uuid.uuid4())))
        cur.execute("""INSERT INTO mb_track (id, gid, recording, name, artist_credit) VALUES
                         (1000, %s, 100, 'Kiss of Life', 10),
                         (1001, %s, 101, 'Smooth Operator', 10)""",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _wait(cur, minutes, title, artist="Sade", album=None):
    import lastfm_history
    nk = lastfm_history.name_key(artist)
    cur.execute("INSERT INTO pending_scrobble_artists (name_key) VALUES (%s) ON CONFLICT DO NOTHING",
                (nk,))
    cur.execute("""INSERT INTO pending_scrobbles (played_at, artist, title, album, name_key)
                   VALUES (%s, %s, %s, %s, %s)""",
                (T0 + timedelta(minutes=minutes), artist, title, album, nk))


def _wait_lb(cur, minutes, title, artist="Sade", recording=None, artist_mbid=None):
    """A listen of the ListenBrainz history, waiting: the client's MBIDs
    with it (listenbrainz_history.item)."""
    import lastfm_history
    nk = lastfm_history.name_key(artist)
    cur.execute("INSERT INTO pending_scrobble_artists (name_key) VALUES (%s) ON CONFLICT DO NOTHING",
                (nk,))
    cur.execute("""INSERT INTO pending_scrobbles (played_at, artist, title, name_key, artist_mbid,
                                                  recording_mbid, source)
                   VALUES (%s, %s, %s, %s, %s, %s, 'listenbrainz')""",
                (T0 + timedelta(minutes=minutes), artist, title, nk, artist_mbid, recording))


def _slot(cur, track_id, title, seconds, recording=None, album="Love Deluxe"):
    album_id = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (track_id, title))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album_id, album))
    cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid, length_ms)
                   VALUES (%s, %s, 1, %s, %s)""", (album_id, track_id, recording, seconds * 1000))


def _performer(cur, track_id, name, mbid=None, composer=False):
    """`name` on the track — as its performer, or only as its composer (a
    credit, never an artist role)."""
    from uuid_utils import artist_uuid
    artist = str(artist_uuid(name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (artist, name))
    if mbid:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user') "
                    "ON CONFLICT DO NOTHING", (mbid, artist))
    if composer:
        cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                    "VALUES (%s, 'composer', %s, 'tag', 0)", (track_id, artist))
    else:
        cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (track_id, artist))


def _listens(cur):
    cur.execute("SELECT track_id::text, started_at, duration_listened, source "
                "FROM listening_history ORDER BY started_at")
    return cur.fetchall()


def test_stage_a_places_known_tracks_once_and_leaves_echoes(db):
    from uuid_utils import track_uuid
    known = str(track_uuid("Kiss of Life", "Sade"))
    with db.cursor() as cur:
        _slot(cur, known, "Kiss of Life", 330)
        _wait(cur, 0, "Kiss of Life - 2011 Remaster")
        # Two scrobblers reported the same play five seconds apart.
        _wait(cur, 0.08, "Kiss of Life")
        # Played here, then read back from Last.fm a second off.
        cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at,
                                                      duration_listened, completed, skipped)
                       VALUES (%s, %s, %s, 330, TRUE, FALSE)""",
                    (known, T0 + timedelta(minutes=30), T0 + timedelta(minutes=36)))
        _wait(cur, 30.02, "Kiss of Life")

    assert scrobbles.drop_echoes() == 1
    assert scrobbles.bind_known(None) == [T0]

    with db.cursor() as cur:
        assert _listens(cur) == [(known, T0, 330, "lastfm"),
                                 (known, T0 + timedelta(minutes=30), 330, "sautium")]
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT play_count FROM local_play_stats WHERE track_id = %s", (known,))
        assert cur.fetchone() == (2,)


def test_stage_a_prime_places_a_listen_on_the_track_its_recording_names(db):
    """A ListenBrainz listen whose recording a track here carries is placed
    on it when its title is that track's and its artist one of the track's
    performers — here by the artist MBID, the credit spelled otherwise: a
    wrong MBID a client sent places nothing."""
    slot_track = str(uuid.uuid4())
    with db.cursor() as cur:
        _slot(cur, slot_track, "Kiss of Life", 330, recording=KISS_REC)
        _performer(cur, slot_track, "Sade", mbid=SADE)
        _wait_lb(cur, 0, "Kiss Of Life", artist="Sade Adu", recording=KISS_REC, artist_mbid=SADE)
        _wait_lb(cur, 10, "Smooth Operator", artist="Sade Adu", recording=KISS_REC, artist_mbid=SADE)

    assert scrobbles.bind_known(None) == [T0]

    with db.cursor() as cur:
        assert _listens(cur) == [(slot_track, T0, 330, "listenbrainz")]
        cur.execute("SELECT title, source FROM pending_scrobbles")
        assert cur.fetchall() == [("Smooth Operator", "listenbrainz")]


def test_stage_a_prime_takes_the_performer_by_name(db):
    slot_track = str(uuid.uuid4())
    with db.cursor() as cur:
        _slot(cur, slot_track, "Kiss of Life", 330, recording=KISS_REC)
        _performer(cur, slot_track, "Sade")
        _wait_lb(cur, 0, "Kiss of Life", artist="Sade feat. Somebody", recording=KISS_REC)

    assert scrobbles.bind_known(None) == [T0]


def test_stage_a_prime_places_no_cover_and_no_namesake_song_on_another_artists_track(db):
    """The design session's Q4 (2026-12-05): a cover mapped to the original's
    recording, a same-titled song of another artist, and a listen naming only
    the track's composer — none is placed on the track its MBID names, and
    none is an engagement of that track's artist."""
    cohen, intro, buckley = (str(uuid.uuid4()) for _ in range(3))
    hallelujah, intro_rec, buckley_rec = (str(uuid.uuid4()) for _ in range(3))
    with db.cursor() as cur:
        _slot(cur, cohen, "Hallelujah", 280, recording=hallelujah, album="Various Positions")
        _performer(cur, cohen, "Leonard Cohen", mbid=str(uuid.uuid4()))
        _slot(cur, intro, "Intro", 90, recording=intro_rec, album="xx")
        _performer(cur, intro, "The xx")
        _slot(cur, buckley, "Hallelujah", 413, recording=buckley_rec, album="Grace")
        _performer(cur, buckley, "Jeff Buckley")
        _performer(cur, buckley, "Leonard Cohen", composer=True)
        _wait_lb(cur, 0, "Hallelujah", artist="Pentatonix", recording=hallelujah)
        _wait_lb(cur, 10, "Intro", artist="M83", recording=intro_rec)
        _wait_lb(cur, 20, "Hallelujah", artist="Leonard Cohen", recording=buckley_rec)

    assert scrobbles.bind_known(None) == []

    with db.cursor() as cur:
        assert _listens(cur) == []
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (3,)


def test_a_recording_mbid_no_track_here_carries_mints_nothing_on_its_own(db, monkeypatch):
    """ListenBrainz's word names no entity: a listen whose recording MBID
    (and artist MBID) MusicBrainz knows, under a credit that names no artist
    here or in MusicBrainz, mints no artist, no track and no listen."""
    import background_enrichment
    monkeypatch.setattr(background_enrichment, "wake", lambda reason="": None)
    monkeypatch.setattr(background_enrichment, "wake_db_steps", lambda reason="": None)
    with db.cursor() as cur:
        _wait_lb(cur, 0, "Kiss of Life", artist="Somebody Else", recording=KISS_REC, artist_mbid=SADE)

    scrobbles.run_pass({"full": True, "names": [], "artists": []})

    with db.cursor() as cur:
        assert _listens(cur) == []
        cur.execute("SELECT (SELECT count(*) FROM tracks), (SELECT count(*) FROM artists), "
                    "(SELECT count(*) FROM pending_scrobbles)")
        assert cur.fetchone() == (0, 0, 1)


def test_stage_d_takes_a_recording_mbid_only_with_its_title(db):
    """Inside the resolved artist's catalogue a ListenBrainz recording MBID
    ranks first only where the title is the listen's: a client's wrong MBID
    (Kiss of Life's, on a listen of Smooth Operator) neither binds the
    listen to Kiss of Life nor mints it."""
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _wait_lb(cur, 0, "Smooth Operator", recording=KISS_REC)
        _wait(cur, 5, "Kiss of Life")
    resolved = scrobbles.resolve_names()["artists"]
    kiss = str(uuid.uuid4())
    with db.cursor() as cur:
        _slot(cur, kiss, "Kiss of Life", 330, recording=KISS_REC)

    scrobbles.bind_catalogue(resolved)

    with db.cursor() as cur:
        assert _listens(cur) == [(str(track_uuid("Smooth Operator", "Sade")), T0, 298, "listenbrainz"),
                                 (kiss, T0 + timedelta(minutes=5), 330, "lastfm")]


def test_one_listen_in_both_histories_is_one_listen_under_the_first_placed(db):
    from uuid_utils import track_uuid
    known = str(track_uuid("Kiss of Life", "Sade"))
    with db.cursor() as cur:
        _slot(cur, known, "Kiss of Life", 330)
        _wait(cur, 0, "Kiss of Life")
        # The same play in the ListenBrainz history, three seconds off
        _wait_lb(cur, 0.05, "Kiss of Life", recording=KISS_REC)

    assert scrobbles.bind_known(None) == [T0]

    with db.cursor() as cur:
        assert _listens(cur) == [(known, T0, 330, "lastfm")]
        cur.execute("SELECT count(*) FROM pending_scrobbles")
        assert cur.fetchone() == (0,)
        # Read again from either history, it never enters the waiting room
        again = {"played_at": T0 + timedelta(seconds=2), "artist": "Sade", "title": "Kiss of Life",
                 "album": None, "recording_mbid": KISS_REC}
        assert scrobbles.enter_waiting_room(cur, [again], "listenbrainz") == []
        assert scrobbles.enter_waiting_room(cur, [again], "lastfm") == []


def _long(n: int, letter: int) -> str:
    """`n` characters no compression makes small, from the block at `letter`."""
    import random
    r = random.Random(n + letter)
    return "".join(chr(letter + r.randrange(0x3000)) for _ in range(n))


@pytest.mark.parametrize("source", ["lastfm", "listenbrainz"])
@pytest.mark.parametrize("artist, title", [(_long(460, 0x4E00), _long(460, 0x5E00)),
                                           (_long(500, 0x20000), _long(500, 0x21000)),
                                           (_long(20, 0x4E00), _long(500, 0x20000))])
def test_a_listen_of_very_long_names_stops_no_import(db, source, artist, title):
    """Names of three- and four-byte letters may be longer than the waiting
    room's key holds: the listen comes in, cut to it, with the ones around
    it, and is the same listen when the history is read again."""
    import lastfm
    import listenbrainz_history
    at = int(T0.timestamp())
    heard = [("Sade", "Kiss of Life"), (artist, title), ("Ж" * 500, "Щ" * 500)]
    if source == "lastfm":
        page = lastfm._recent_tracks({"total": 3, "listens": [
            {"played_at": at + 60 * i, "artist": a, "title": t} for i, (a, t) in enumerate(heard)]})["items"]
    else:
        page = [listenbrainz_history.item({"listened_at": at + 60 * i, "track_metadata": {
            "artist_name": a, "track_name": t}}) for i, (a, t) in enumerate(heard)]
    with db.cursor() as cur:
        assert len(scrobbles.enter_waiting_room(cur, page, source)) == 3
        assert scrobbles.enter_waiting_room(cur, page, source) == []
        cur.execute("SELECT artist, title FROM pending_scrobbles ORDER BY played_at")
        first, cut, last = cur.fetchall()
    assert (first, last) == (heard[0], heard[2])
    assert artist.startswith(cut[0]) and title.startswith(cut[1])
    assert len("".join(cut).encode()) > 1500


def test_stage_b_takes_the_namesake_the_evidence_names(db):
    with db.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        _wait(cur, 5, "Smooth Operator - Single Version")
        _wait(cur, 10, "A Song Nobody Recorded")

    stats = scrobbles.resolve_names()

    assert stats["resolved"] == 1
    with db.cursor() as cur:
        cur.execute("""SELECT a.name, am.mbid::text, am.confidence
                         FROM pending_scrobble_artists n
                         JOIN artists a ON a.id = n.artist_id
                         JOIN artist_mbids am ON am.artist_id = a.id""")
        assert cur.fetchall() == [("Sade", SADE, "phantom")]


def test_stage_b_waits_rather_than_pour_a_namesake_onto_an_artist(db):
    from uuid_utils import artist_uuid
    with db.cursor() as cur:
        # This node's Sade row already stands for the OTHER Sade.
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Sade')", (str(artist_uuid("Sade")),))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user')",
                    (OTHER_SADE, str(artist_uuid("Sade"))))
        _wait(cur, 0, "Kiss of Life")

    stats = scrobbles.resolve_names()

    assert stats["resolved"] == 0 and stats["undecided"] == 1
    with db.cursor() as cur:
        cur.execute("SELECT artist_id FROM pending_scrobble_artists")
        assert cur.fetchone() == (None,)


def test_what_follows_the_canon_follows_a_batch_of_names_once_and_the_pictures_only_what_was_written(db, monkeypatch):
    """The canon's lock is let go after each name; what follows its release
    followed each name — the pictures' re-check alone, a second on a library
    with thousands, was nine tenths of the pass (until 2026-12-25)."""
    import canon
    said = []
    monkeypatch.setattr(canon, "_on_algo_released", {})
    monkeypatch.setattr(canon, "_on_algo_wrote", {})
    canon.on_algo_released("resume", lambda: said.append("over"))
    canon.on_algo_released("pictures", lambda: said.append("written"), wrote=True)
    others = ("Fela Kuti", "Nobody Known", "Yello")
    with db.cursor() as cur:
        for i, name in enumerate(others):
            _wait(cur, 10 * i, f"A Song of {name}", name)
        _wait(cur, 90, "Kiss of Life")
        for n, name in ((3, "Fela Kuti"), (4, "Yello")):
            cur.execute("INSERT INTO mb_artist (id, gid, name) VALUES (%s, %s, %s)", (n, str(uuid.uuid4()), name))
            cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) "
                        "VALUES (%s, 0, %s, %s)", (10 * n, n, name))
            cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, 200000)",
                        (100 * n, str(uuid.uuid4()), f"A Song of {name}", 10 * n))
    stats = scrobbles.resolve_names()
    assert (stats["resolved"], stats["not_in_mb"]) == (3, 1) and said == ["over", "written"]

    with db.cursor() as cur:            # a name the node has bound already: decided again, nothing written
        cur.execute("UPDATE pending_scrobble_artists SET artist_id = NULL, checked_at = NULL")
    said.clear()
    assert scrobbles.resolve_names()["resolved"] == 3 and said == ["over"]

    said.clear()
    with canon.algo_pass():
        with canon.algo_canon() as run:         # one that says nothing of itself is a word to everyone
            assert run
        assert said == []
        with canon.algo_canon() as run:
            run.wrote = False
    assert said == ["over", "written"]


def test_stage_d_places_through_the_catalogue(db):
    with db.cursor() as cur:
        _wait(cur, 0, "Kiss of Life (Live at the Albert Hall)")
        _wait(cur, 5, "Smooth Operator - Single Version")
        _wait(cur, 10, "Kiss Of Life")
        _wait(cur, 15, "A Song Nobody Recorded")
    resolved = scrobbles.resolve_names()["artists"]
    with db.cursor() as cur:
        # The mint gave Kiss of Life a slot (under MB's own title); Smooth
        # Operator's album was never minted — its recording gets a track.
        _slot(cur, str(uuid.uuid4()), "Kiss of Life", 330, recording=KISS_REC)

    stats = scrobbles.bind_catalogue(resolved)
    assert scrobbles.bind_catalogue() == {"bound": 0, "tracks_minted": 0, "not_minted": 0,
                                          "not_in_catalogue": 0, "newest": None}

    assert stats == {"bound": 2, "tracks_minted": 1, "not_minted": 0, "not_in_catalogue": 2,
                     "newest": T0 + timedelta(minutes=10)}
    from uuid_utils import track_uuid
    smooth = str(track_uuid("Smooth Operator", "Sade"))
    with db.cursor() as cur:
        assert [(t, s, d) for t, s, d, _ in _listens(cur)][0] == \
            (smooth, T0 + timedelta(minutes=5), 298)
        assert [(s, d) for _, s, d, _ in _listens(cur)][1] == (T0 + timedelta(minutes=10), 330)
        cur.execute("""SELECT t.title, a.name, ta.role FROM tracks t
                         JOIN track_artists ta ON ta.track_id = t.id
                         JOIN artists a ON a.id = ta.artist_id WHERE t.id = %s""", (smooth,))
        assert cur.fetchall() == [("Smooth Operator", "Sade", "primary")]
        cur.execute("SELECT title FROM pending_scrobbles ORDER BY played_at")
        assert [r[0] for r in cur.fetchall()] == ["Kiss of Life (Live at the Albert Hall)",
                                                  "A Song Nobody Recorded"]
        cur.execute("SELECT checked_at IS NOT NULL FROM pending_scrobble_artists")
        assert cur.fetchone() == (True,)


def test_stage_d_leaves_a_guest_spot_and_an_untimed_recording_waiting(db):
    with db.cursor() as cur:
        # Sade sings second on another artist's record, and one recording of
        # her own has no length in MB.
        cur.execute("INSERT INTO mb_artist (id, gid, name) VALUES (3, %s, 'A Host')",
                    (str(uuid.uuid4()),))
        cur.execute("""INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name)
                       VALUES (30, 0, 3, 'A Host'), (30, 1, 1, 'Sade')""")
        cur.execute("""INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES
                         (103, %s, 'Duet Song', 30, 200000),
                         (104, %s, 'Untimed Song', 10, NULL)""",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
        _wait(cur, 0, "Duet Song")
        _wait(cur, 5, "Untimed Song")
    resolved = scrobbles.resolve_names()["artists"]

    stats = scrobbles.bind_catalogue(resolved)

    assert (stats["bound"], stats["tracks_minted"], stats["not_minted"]) == (0, 0, 2)


def test_the_waiting_room_tells_the_queue_from_what_cannot_be_placed(db):
    with db.cursor() as cur:
        _wait(cur, 0, "Kiss of Life")
        _wait(cur, 5, "A Song Nobody Recorded")
        _wait(cur, 10, "Anything", artist="Nobody MusicBrainz Knows")
    assert scrobbles.waiting_breakdown() == {"queue": 3, "no_artist": 0, "no_title": 0}

    resolved = scrobbles.resolve_names()["artists"]
    with db.cursor() as cur:
        # The mint ran: the artist's discography is here, a placement is due.
        cur.execute("UPDATE artists SET last_album_sync = now() WHERE id = ANY(%s::uuid[])",
                    (resolved,))
        _slot(cur, str(uuid.uuid4()), "Kiss of Life", 330, recording=KISS_REC)
    assert scrobbles.waiting_breakdown() == {"queue": 2, "no_artist": 1, "no_title": 0}

    scrobbles.bind_catalogue(resolved)
    assert scrobbles.waiting_breakdown() == {"queue": 0, "no_artist": 1, "no_title": 1}


def test_a_store_annotation_is_not_part_of_the_title():
    assert scrobbles._title_variants("Fade to grey (as originally performed by Visage)")[-1] \
        == "Fade to grey"
    assert "Rip It Up" in scrobbles._title_variants("Rip It Up-1956")
    assert "Nature Boy" in scrobbles._title_variants("Nature Boy (1972)")
    assert scrobbles._title_variants("1979") == ["1979"]


def test_stage_d_compares_titles_by_their_folded_key(db):
    paradise = str(uuid.uuid4())
    with db.cursor() as cur:
        cur.execute("""INSERT INTO mb_recording (id, gid, name, artist_credit, length)
                       VALUES (102, %s, 'Paradise Café', 10, 250000)""", (paradise,))
        cur.execute("""INSERT INTO mb_track (id, gid, recording, name, artist_credit)
                       VALUES (1002, %s, 102, 'Paradise Café', 10)""", (str(uuid.uuid4()),))
        _wait(cur, 0, "Kiss of Life (as originally performed by Sade)")
        _wait(cur, 5, "KISS OF LIFE-1992")
        _wait(cur, 10, "Paradise Cafe")
    resolved = scrobbles.resolve_names()["artists"]
    with db.cursor() as cur:
        _slot(cur, str(uuid.uuid4()), "Kiss of Life", 330, recording=KISS_REC)
        _slot(cur, str(uuid.uuid4()), "Paradise Café", 250, recording=paradise, album="Promise")

    stats = scrobbles.bind_catalogue(resolved)

    assert (stats["bound"], stats["not_in_catalogue"], stats["not_minted"]) == (3, 0, 0)


def test_a_pass_resolves_places_and_wakes_what_feeds_on_listens(db, monkeypatch):
    import background_enrichment
    from uuid_utils import artist_uuid
    woken = []
    monkeypatch.setattr(background_enrichment, "wake", lambda reason="": woken.append(reason))
    monkeypatch.setattr(background_enrichment, "wake_db_steps", lambda reason="": woken.append(reason))
    sade = str(artist_uuid("Sade"))
    with db.cursor() as cur:
        # A Sade row this node already shelved (no anchor yet); its album's
        # slot carries the recording under a track id no name derives.
        cur.execute("INSERT INTO artists (id, name, last_album_sync) VALUES (%s, 'Sade', now())",
                    (sade,))
        slot_track = str(uuid.uuid4())
        _slot(cur, slot_track, "Kiss of Life", 330, recording=KISS_REC)
        cur.execute("INSERT INTO album_artists (album_id, artist_id) SELECT album_id, %s "
                    "FROM album_tracks", (sade,))
        _wait(cur, 0, "Kiss of Life - Single Version")

    drain = scrobbles.run_pass({"full": True, "names": [], "artists": []})

    assert drain is False
    with db.cursor() as cur:
        assert [(t, s) for t, _, _, s in _listens(cur)] == [(slot_track, "lastfm")]
        cur.execute("SELECT count(*) FROM pending_scrobble_artists")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT artist_id::text FROM artist_mbids WHERE mbid = %s", (SADE,))
        assert cur.fetchone() == (sade,)
    assert woken == ["history import", "history import"]


def test_imported_listens_become_album_mix_and_track_cards(db):
    from playback.sessions import rebuild_imported_sessions
    from psycopg2.extras import RealDictCursor
    record, compilation, other = (str(uuid.uuid4()) for _ in range(3))
    t = [str(uuid.uuid4()) for _ in range(6)]
    with db.cursor() as cur:
        cur.execute("""INSERT INTO albums (id, title) VALUES (%s, 'Love Deluxe'),
                         (%s, 'Now That''s Music'), (%s, 'Other Record')""",
                    (record, compilation, other))
        for n, track in enumerate(t):
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"Song {n}"))
        for n, track in enumerate(t[:4]):
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                        "VALUES (%s, %s, %s, 200000)", (record, track, n + 1))
        for n, track in enumerate(t[:2]):   # the compilation lists two of them
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                        "VALUES (%s, %s, %s, 200000)", (compilation, track, n + 1))
        for n, track in enumerate(t[4:]):
            cur.execute("INSERT INTO album_tracks (album_id, track_id, position, length_ms) "
                        "VALUES (%s, %s, %s, 200000)", (other, track, n + 1))

        def imported(track, minutes):
            cur.execute("""INSERT INTO listening_history (track_id, started_at, ended_at,
                                                          duration_listened, completed, source)
                           VALUES (%s, %s, %s, 200, TRUE, 'lastfm')""",
                        (track, T0 + timedelta(minutes=minutes),
                         T0 + timedelta(minutes=minutes + 3.33)))

        # One sitting: three songs off the record, then one off another.
        for minutes, track in ((0, t[0]), (4, t[1]), (8, t[2]), (12, t[4])):
            imported(track, minutes)
        # Two hours later, one song alone.
        imported(t[5], 140)

    def rebuild():
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            return rebuild_imported_sessions(cur)

    assert rebuild() == 3
    with db.cursor() as cur:
        cur.execute("""SELECT id, origin, origin_album_id::text, title, track_count, source
                         FROM listening_sessions ORDER BY started_at""")
        cards = cur.fetchall()
    assert [(c[1], c[2], c[3], c[4], c[5]) for c in cards] == [
        ("album", record, "Love Deluxe", 3, "lastfm"),
        ("track", None, "Song 4", 1, "lastfm"),
        ("track", None, "Song 5", 1, "lastfm"),
    ]
    assert rebuild() == 3
    # Listens that changed long before the window leave its cards alone.
    with db.cursor(cursor_factory=RealDictCursor) as cur:
        assert rebuild_imported_sessions(cur, touched=T0 - timedelta(days=400)) == 0
    with db.cursor() as cur:
        cur.execute("SELECT id FROM listening_sessions ORDER BY started_at")
        assert [r[0] for r in cur.fetchall()] == [c[0] for c in cards]


def test_stage_b_draws_its_names_at_random_never_most_scrobbled_first(db, monkeypatch):
    """What follows a decision — MusicBrainz's answers, the listens placed,
    the lanes that feed on them — must not go in the owner's ranking."""
    with db.cursor() as cur:
        for i in range(9):
            _wait(cur, i, f"Song {i}", artist="Heard Often")
        _wait(cur, 100, "A Song", artist="Heard Once")
    monkeypatch.setattr(scrobbles, "_evidence", lambda keys: {})     # decided at once, placed nowhere
    firsts = set()
    for _ in range(30):
        with db.cursor() as cur:
            cur.execute("UPDATE pending_scrobble_artists SET checked_at = NULL")
        scrobbles.resolve_names(limit=1)
        with db.cursor() as cur:
            cur.execute("SELECT name_key FROM pending_scrobble_artists WHERE checked_at IS NOT NULL")
            firsts |= {r[0] for r in cur.fetchall()}
    assert firsts == {"heard often", "heard once"}


def test_stage_c_mints_at_random_never_most_scrobbled_first(db, monkeypatch):
    import discography
    often, once = str(uuid.uuid4()), str(uuid.uuid4())
    with db.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Heard Often'), (%s, 'Heard Once')",
                    (often, once))
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES "
                    "(gen_random_uuid(), %s, 'phantom'), (gen_random_uuid(), %s, 'phantom')", (often, once))
        for i in range(9):
            _wait(cur, i, f"Song {i}", artist="Heard Often")
        _wait(cur, 100, "A Song", artist="Heard Once")
        cur.execute("UPDATE pending_scrobble_artists SET artist_id = CASE name_key "
                    "WHEN 'heard often' THEN %s::uuid ELSE %s::uuid END", (often, once))
    minted = []
    monkeypatch.setattr(discography, "sync_artist_discography",
                        lambda artist_id, name, priority=None: minted.append(name) or {"status": "no_source"})
    firsts = set()
    for _ in range(30):
        minted.clear()
        scrobbles.mint_resolved(limit=1)
        firsts.add(minted[0])
    assert firsts == {"Heard Often", "Heard Once"}


def test_the_similar_artists_of_the_top_set_are_fetched_in_random_order(db, monkeypatch):
    """After an imported history the queue is the history's artists: their
    stubs minted in the order of the owner's latest listens would enter the
    MB slice stream's pool in it. Both are in the top set (LASTFM-LAZY-1):
    listened to within its 90 days."""
    import lastfm
    recent, old = str(uuid.uuid4()), str(uuid.uuid4())
    with db.cursor() as cur:
        for aid, name, days in ((recent, "Heard Lately", 1), (old, "Heard Long Ago", 80)):
            track = str(uuid.uuid4())
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'a song')", (track,))
            cur.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (%s, %s)", (track, aid))
            cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, skipped, source)
                           VALUES (%s, now() - %s * interval '1 day', TRUE, FALSE, 'lastfm')""",
                        (track, days))
    fetched = []

    class _LastFm:
        def __init__(self, lane):
            assert lane is lastfm.BACKGROUND

        def fetch_and_store_similar(self, db, artist_id, name):
            fetched.append(name)
            return {"stored": 0, "status": "ok"}

    monkeypatch.setattr(lastfm, "LastFmService", _LastFm)
    firsts = set()
    for _ in range(30):
        fetched.clear()
        lastfm.backfill_similar(limit=1)
        firsts.add(fetched[0])
    assert firsts == {"Heard Lately", "Heard Long Ago"}



BARRY, WHOLE, DUET_REC = (str(uuid.uuid4()) for _ in range(3))


def _duet(cur, whole=None):
    """MusicBrainz credits "Duet" to Sade and Barry Low, two artists; `whole`
    registers one more artist by that name."""
    cur.execute("INSERT INTO mb_artist (id, gid, name) VALUES (3, %s, 'Barry Low'), (5, %s, 'Cleo')",
                (BARRY, str(uuid.uuid4())))
    cur.execute("INSERT INTO mb_artist_credit_name (artist_credit, position, artist, name) "
                "VALUES (30, 0, 1, 'Sade'), (30, 1, 3, 'Barry Low')")
    cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                "VALUES (300, %s, 'Duet', 30, 240000)", (DUET_REC,))
    if whole:
        cur.execute("INSERT INTO mb_artist (id, gid, name) VALUES (4, %s, %s)", (WHOLE, whole))


def _pass(monkeypatch, full=True):
    import lastfm_history
    import mb_backend
    monkeypatch.setattr(scrobbles, "_after_binding", lambda **kw: None)
    monkeypatch.setattr(lastfm_history, "resume_below_budget", lambda: None)
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    return scrobbles.run_pass({"full": full, "names": [], "artists": []})


JOINED = ["Sade & Barry Low", "Sade, Barry Low", "Sade and Barry Low", "Sade with Barry Low",
          "Sade & Barry Low feat. Cleo", "Sade feat. Barry Low & Cleo", "Sade ft. Barry Low",
          "Sade vs. Barry Low", "Sade pres. Barry Low", "Sade meets Barry Low", "Sade aka Barry Low"]


@pytest.mark.parametrize("credit", JOINED)
def test_a_joined_credit_is_on_the_track_a_file_tagged_so_is_on(db, credit):
    """The song is here, on the track of a file of that tag: the reading that
    names the file's artist names the credit's (B-623)."""
    from canon.occurrence import _ArtistReading
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _duet(cur)
        assert _ArtistReading()._cut(credit.split(" feat.")[0])[0] == "Sade"
        _slot(cur, str(track_uuid("Duet", "Sade")), "Duet", 240)
        _wait(cur, 0, "Duet", artist=credit)
    assert len(scrobbles.bind_known(None)) == 1
    with db.cursor() as cur:
        assert [t for t, *_ in _listens(cur)] == [str(track_uuid("Duet", "Sade"))]


@pytest.mark.parametrize("credit", JOINED)
def test_a_joined_credit_is_resolved_as_its_first_artist(db, monkeypatch, credit):
    """Nothing here carries the song: MusicBrainz's catalogue of the first
    artist gives it, and the page no longer says MusicBrainz cannot place it."""
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _duet(cur)
        _wait(cur, 0, "Duet", artist=credit)
    _pass(monkeypatch)
    with db.cursor() as cur:
        assert [t for t, *_ in _listens(cur)] == [str(track_uuid("Duet", "Sade"))]
    assert scrobbles.waiting_breakdown() == {"queue": 0, "no_artist": 0, "no_title": 0}


@pytest.mark.parametrize("whole,credit", [("Sade & Barry Low", "Sade & Barry Low"),
                                          ("Sade and Barry Low", "Sade & Barry Low"),
                                          ("Sade, Barry Low", "Sade, Barry Low"),
                                          (None, "Sade & Nobody Known"),
                                          (None, "Sade, Nobody Known & Barry Low")])
def test_a_band_of_that_name_and_an_unknown_part_are_not_cut(db, monkeypatch, whole, credit):
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _duet(cur, whole)
        _slot(cur, str(track_uuid("Duet", "Sade")), "Duet", 240)
        _wait(cur, 0, "Duet", artist=credit)
    _pass(monkeypatch)
    with db.cursor() as cur:
        assert _listens(cur) == []
        cur.execute("SELECT artist_id FROM pending_scrobble_artists")
        assert cur.fetchone() == (None,)


def test_a_dump_that_lands_has_the_waiting_credits_read_again(db, monkeypatch):
    """The song is here, on the track of a file so tagged, by a title
    MusicBrainz does not have: only its credit places it, and that could not be
    read before MusicBrainz's names were here. The dump's end names nothing."""
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _slot(cur, str(track_uuid("Home Tape", "Sade")), "Home Tape", 240)
        _wait(cur, 0, "Home Tape", artist="Sade & Barry Low")
        cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")
    _pass(monkeypatch)
    with db.cursor() as cur:
        assert _listens(cur) == []
        _duet(cur)
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"x\"')")
    _pass(monkeypatch, full=False)
    with db.cursor() as cur:
        assert [t for t, *_ in _listens(cur)] == [str(track_uuid("Home Tape", "Sade"))]


def test_a_pass_while_a_dump_is_loaded_waits_for_none_of_its_tables(db, dsn, monkeypatch):
    """The loader holds a table for as long as its copy takes; a pass that
    waited for it would hold the listens lock as long. A guest's credit is cut
    without MusicBrainz and is placed meanwhile."""
    import threading
    from mb_dump_load import MB_LOAD_LOCK_KEY
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        _duet(cur)
        _slot(cur, str(track_uuid("Duet", "Sade")), "Duet", 240)
        _wait(cur, 0, "Duet", artist="Sade & Barry Low")
        _wait(cur, 9, "Duet", artist="Sade feat. Barry Low")
    loader = psycopg2.connect(dsn)
    run = threading.Thread(target=_pass, args=(monkeypatch,), daemon=True)
    try:
        with loader.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (MB_LOAD_LOCK_KEY,))
            cur.execute("LOCK TABLE mb_artist, mb_artist_alias IN ACCESS EXCLUSIVE MODE")
            run.start()
            run.join(15)
            rested = not run.is_alive()
    finally:
        loader.close()
        run.join(15)
    assert rested
    with db.cursor() as cur:
        assert len(_listens(cur)) == 1
    _pass(monkeypatch, full=False)
    with db.cursor() as cur:
        assert len(_listens(cur)) == 2


def test_the_names_tried_before_are_due_once_more(db):
    """scrobble_credit_v1: every waiting name, tried before the update, is
    tried again once — and a second run of the step changes nothing more."""
    import db_migrate
    with db.cursor() as cur:
        _duet(cur)
        _wait(cur, 0, "Duet", artist="Sade & Barry Low")
        _wait(cur, 9, "Kiss of Life")
        cur.execute("UPDATE pending_scrobble_artists SET checked_at = now()")
    db.autocommit = False
    try:
        assert db_migrate._reopen_waiting_scrobble_names(db) == 2
        assert db_migrate._reopen_waiting_scrobble_names(db) == 0
    finally:
        db.autocommit = True
    assert scrobbles.resolve_names()["resolved"] == 2


def test_a_song_heard_under_two_printed_names_is_one_track_of_its_own_id(db):
    """MusicBrainz names the recording "Smooth Operator" and prints it as
    "Smooth Operator (2011 Remaster)" too: heard under both, it is one track,
    its id made of the title it stands with — the one the file is on when the
    owner adds it. A print that says more than a remaster keeps its words."""
    from uuid_utils import track_uuid
    with db.cursor() as cur:
        cur.execute("INSERT INTO mb_track (id, gid, recording, name, artist_credit) VALUES "
                    "(1002, %s, 101, 'Smooth Operator (2011 Remaster)', 10), "
                    "(1003, %s, 100, 'Kiss of Life (Single Mix)', 10)", (str(uuid.uuid4()), str(uuid.uuid4())))
        _wait(cur, 0, "Smooth Operator")
        _wait(cur, 60, "Smooth Operator (2011 Remaster)")
        _wait(cur, 120, "Smooth Operator - 2011 Remaster")
        _wait(cur, 180, "Kiss of Life (Single Mix)")
    resolved = scrobbles.resolve_names()["artists"]
    assert scrobbles.bind_catalogue(resolved)["bound"] == 4
    with db.cursor() as cur:
        cur.execute("SELECT id::text, title FROM tracks ORDER BY title")
        assert cur.fetchall() == [(str(track_uuid(t, "Sade")), t)
                                  for t in ("Kiss of Life (Single Mix)", "Smooth Operator")]
