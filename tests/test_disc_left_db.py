"""A card its files left (DISC-LEFT-1, B-727): the artist's page offered "Disc
10" as a missing album, and its seven songs were the owner's own files, on the
card of the box they are a disc of. Such a card holds a tracklist and no
release group: slots an earlier release wrote of the copy's own tags.

Whichever way the files come to be on another card, the card goes with them,
or into the card that has them, and what the owner gave it goes along. What is
short of any of three things stays: no release of MusicBrainz's, no file on
it, every song of it owned on another card.

Real FLAC files in a temporary folder, on the module's scratch database;
skipped without a cluster or ffmpeg."""

import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")

import scanner  # noqa: E402
from tests.test_album_titles_db import _album, _scan as _import  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _scan, _started, _tag, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from uuid_utils import album_uuid, track_uuid  # noqa: E402

pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode, reason="no ffmpeg")

BAND, BOX = "Aurora", "Harbour Works"
CARD = str(album_uuid("Disc 10", BAND))
MODEL = str(uuid.uuid4())
HIS = {"rating": 4.0, "evenings": ["an evening"], "about": ["of the tenth disc"]}
NOTHING = {"rating": None, "evenings": [], "about": []}


def _disc(template, library, n, folder=BOX):
    """A disc of the box: its folder's name says which, three album tags of its files' no album."""
    return [_flac(template, library / BAND / folder / f"Disc {n}" / f"{i:02d}.flac", f"T{n}-{i}", BAND, tag, track=i)
            for i, tag in enumerate((f"Tide {n}", f"Wind {n}", f"Salt {n}"), 1)]


@pytest.fixture
def box(cur, template, library):
    """Ten folders "Disc 1" … "Disc 10", as a node of October has them: nine
    on the box's card, MusicBrainz's record of it, and the tenth on a card of
    its own, with slots its files' tags wrote, his things on it, its songs
    analysed and heard."""
    _clean(cur)
    cur.execute("DELETE FROM seed_picks")
    cur.execute("DELETE FROM hqp_endpoints")
    _started()
    files = {n: _disc(template, library, n) for n in range(1, 11)}
    _scan()
    cur.execute("SELECT title FROM albums")
    assert cur.fetchall() == [(BOX,)]
    cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'positional'")
    _card(cur, "Disc 10", [f"T10-{i}" for i in (1, 2, 3)])
    cur.execute("UPDATE album_variants SET album_id = %s WHERE directory_path LIKE '%%/Disc 10'", (CARD,))
    cur.execute("UPDATE albums SET user_rating = 4, release_year = 1995, cover_url = 'https://a.cover' WHERE id = %s", (CARD,))
    cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'lastfm', 'of the tenth disc')", (CARD,))
    cur.execute("""WITH s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                              VALUES ('album', 'an evening', %s, now()) RETURNING id)
                   INSERT INTO session_tracks (session_id, position, track_id, album_id)
                   SELECT s.id, t.position, t.track_id, t.album_id FROM s, album_tracks t WHERE t.album_id = %s""", (CARD, CARD))
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed) SELECT track_id, now(), true FROM album_tracks")
    _analysed(cur, CARD)
    return files


def _card(cur, title, songs, artist=BAND, **columns):
    """A card with a slot a song and no copy; a song no file here has is a row of its own."""
    album = str(album_uuid(title, artist))
    cur.execute("INSERT INTO artists (id, name) SELECT uuid_generate_v5(uuid_nil(), %s), %s "
                "WHERE NOT EXISTS (SELECT 1 FROM artists WHERE name = %s)", (artist, artist, artist))
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
    for column, value in columns.items():
        cur.execute(f"UPDATE albums SET {column} = %s WHERE id = %s", (value, album))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists WHERE name = %s",
                (album, artist))
    for n, song in enumerate(songs, 1):
        track = str(track_uuid(song, artist))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (track, song))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) SELECT %s, id, 'primary' FROM artists "
                    "WHERE name = %s ON CONFLICT DO NOTHING", (track, artist))
        cur.execute("INSERT INTO album_tracks (album_id, disc, position, track_id) VALUES (%s, 1, %s, %s)", (album, n, track))
    return album


def _analysed(cur, album):
    cur.execute("INSERT INTO audio_features (track_id, bpm) SELECT DISTINCT track_id, 90 FROM album_tracks WHERE album_id = %s "
                "ON CONFLICT DO NOTHING", (album,))
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'm', 512) ON CONFLICT DO NOTHING", (MODEL,))
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector)
                   SELECT DISTINCT t.track_id, (SELECT id FROM embedding_models LIMIT 1), array_fill(0.1, ARRAY[512])::vector
                     FROM album_tracks t WHERE t.album_id = %s ON CONFLICT DO NOTHING""", (album,))


def _shelf(cur):
    """{a card's title: (its copies' folders, how many slots)}"""
    cur.execute("""SELECT al.title, array(SELECT regexp_replace(av.directory_path, '.*/', '') FROM album_variants av
                                           WHERE av.album_id = al.id ORDER BY length(av.directory_path), 1),
                          (SELECT count(*) FROM album_tracks t WHERE t.album_id = al.id) FROM albums al ORDER BY 1""")
    return {title: (len(copies), slots) for title, copies, slots in cur.fetchall()}


def _his(cur, title):
    """What the owner gave a card, and what of the songs' own there is."""
    cur.execute("""SELECT al.user_rating::float,
                          array(SELECT s.title FROM listening_sessions s WHERE s.origin_album_id = al.id ORDER BY 1),
                          array(SELECT d.summary FROM album_descriptions d WHERE d.album_id = al.id ORDER BY 1)
                     FROM albums al WHERE al.title = %s""", (title,))
    return dict(zip(HIS, cur.fetchone()))


def _facts(cur):
    """Files, analyses, listens and evenings' songs: how many of each, and the tracks they name."""
    out = {}
    for table in ("media_files", "audio_features", "embeddings", "listening_history", "session_tracks", "tracks"):
        cur.execute(f"SELECT {'id' if table == 'tracks' else 'track_id'}::text FROM {table} ORDER BY 1")
        out[table] = [r[0] for r in cur.fetchall()]
    return out


def _missing(cur, artist=BAND):
    """The albums the artist's page offers as missing."""
    import discography
    cur.execute("SELECT id::text FROM artists WHERE name = %s", (artist,))
    return [a["title"] for a in discography.fetch_new_albums(cur.fetchone()[0])]


def _reconcile(cur, artist=BAND, groups=()):
    import discography
    cur.execute("SELECT id::text FROM artists WHERE name = %s", (artist,))
    discography._reconcile_phantoms(cur.fetchone()[0], list(groups))


def _start():
    import db_migrate
    return db_migrate._fold_left_cards()


def _gone():
    """The owner's yes to the Rescan's question: rows of files that are not there go."""
    scanner.plan_prune()
    plan = scanner.plan_away_removal()
    scanner.prune_missing_files(plan["file_ids"], scanner.prune_counts(plan), plan["uncut_ids"])


# -- the roads ---------------------------------------------------------------------

def _retagged(box, template, library):
    for f in box[10]:
        _tag(f, album="Salt and Wind")
    _scan()
    return "Salt and Wind"


def _retagged_as_the_box(box, template, library):
    for f in box[10]:
        _tag(f, album=BOX)
    _scan()
    return BOX


def _removed_and_back(box, template, library):
    shutil.rmtree(library / BAND / BOX / "Disc 10")
    _scan()
    _gone()
    _disc(template, library, 10)
    _scan()
    return BOX


def _another_copy_first(box, template, library):
    """The library at another path: every copy made anew, the old ones removed after."""
    for n in range(1, 11):
        _disc(template, library, n, "Moved/" + BOX)
    _scan()
    shutil.rmtree(library / BAND / BOX)
    _scan()
    _gone()
    return BOX


ROADS = (_retagged, _retagged_as_the_box, _removed_and_back, _another_copy_first)


@pytest.mark.parametrize("road", ROADS, ids=lambda r: r.__name__.strip("_"))
def test_a_card_goes_where_its_songs_go(cur, box, template, library, road):
    assert _shelf(cur) == {BOX: (9, 0), "Disc 10": (1, 3)}
    before = _facts(cur)
    to = road(box, template, library)
    assert _shelf(cur) == ({BOX: (10, 0)} if to == BOX else {BOX: (9, 0), to: (1, 0)})
    assert _missing(cur) == []
    assert _his(cur, to) == HIS
    assert _facts(cur) == before
    _scan()
    assert _his(cur, to) == HIS


@pytest.mark.parametrize("road", ROADS, ids=lambda r: r.__name__.strip("_"))
@pytest.mark.parametrize("stands", ("a release group", "a pick", "another node's"))
def test_a_record_that_stands_without_its_copy_stays_behind_it(cur, box, template, library, road, stands):
    if stands == "a pick":
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (CARD,))
    elif stands == "another node's":
        cur.execute("UPDATE albums SET imported = true WHERE id = %s", (CARD,))
    else:
        cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified' WHERE id = %s", (CARD,))
    road(box, template, library)
    _start()
    assert _shelf(cur)["Disc 10"] == (0, 3)
    assert _his(cur, "Disc 10") == HIS


def test_a_card_with_a_song_streamed_alone_stays_behind(cur, box, template, library):
    """A fourth song of the card, no file of it here, heard to the end."""
    song = str(track_uuid("T10-4", BAND))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'T10-4')", (song,))
    cur.execute("INSERT INTO album_tracks (album_id, disc, position, track_id) VALUES (%s, 1, 4, %s)", (CARD, song))
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed) VALUES (%s, now(), true)", (song,))
    _retagged(box, template, library)
    _reconcile(cur)
    assert _shelf(cur)["Disc 10"] == (0, 4)


def test_a_song_nothing_names_keeps_no_card(cur, box, template, library):
    """A slot of a file long gone: the card goes with the files it has yet."""
    song = str(track_uuid("T10-4", BAND))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'T10-4')", (song,))
    cur.execute("INSERT INTO album_tracks (album_id, disc, position, track_id) VALUES (%s, 1, 4, %s)", (CARD, song))
    to = _retagged(box, template, library)
    assert _shelf(cur) == {BOX: (9, 0), to: (1, 0)} and _his(cur, to) == HIS


def test_an_hqplayers_library_forgotten(cur, box, library):
    """The card's copy is one at an HQPlayer; the files of its songs are here, on the box."""
    import hqp_library
    from database import get_db_context
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    _import(_album("/hqp/tenth", "Tenth", [f"T10-{i}" for i in (1, 2, 3)], artist=BAND),
            sink=scanner.FileSink("hqplayer", cur.fetchone()[0]))
    cur.execute("SELECT id FROM albums WHERE title = %s", (BOX,))
    cur.execute("UPDATE album_variants SET album_id = %s WHERE directory_path LIKE '%%/Disc 10'", cur.fetchone())
    cur.execute("UPDATE album_variants SET album_id = %s WHERE directory_path = '/hqp/tenth'", (CARD,))
    cur.execute("DELETE FROM albums WHERE title = 'Tenth'")
    cur.execute("SELECT id FROM hqp_library_files")
    with get_db_context() as db:
        hqp_library._forget(db, [r[0] for r in cur.fetchall()])
        db.commit()
    assert _shelf(cur) == {BOX: (10, 0)} and _his(cur, BOX) == HIS


# -- a node that has such a card already -------------------------------------------

@pytest.fixture
def left(cur, box):
    """As the owner's node had it: the copy on the box's card, the card behind."""
    cur.execute("UPDATE album_variants SET album_id = (SELECT id FROM albums WHERE title = %s) WHERE album_id = %s", (BOX, CARD))
    assert _missing(cur) == ["Disc 10"]


def _the_start(cur):
    assert _start() == 1
    assert _start() == 0


def _the_page(cur):
    _reconcile(cur)


def _any_scan(cur):
    from database import get_db_context
    with get_db_context() as db:
        scanner.name_by_discs(db, [_of(cur, BOX)])
        db.commit()


def _of(cur, title):
    cur.execute("SELECT id::text FROM albums WHERE title = %s", (title,))
    return cur.fetchone()[0]


@pytest.mark.parametrize("by", (_the_start, _the_page, _any_scan), ids=lambda b: b.__name__.strip("_"))
def test_a_card_left_before_goes_into_the_one_that_has_its_songs(cur, left, by):
    before = _facts(cur)
    by(cur)
    assert _missing(cur) == [] and _shelf(cur) == {BOX: (10, 0)}
    assert _his(cur, BOX) == HIS and _facts(cur) == before
    # which record it was is not the other's to say
    cur.execute("SELECT release_year, cover_url, musicbrainz_id IS NOT NULL FROM albums")
    assert cur.fetchall() == [(None, None, True)]
    cur.execute("SELECT count(*) FROM album_artists")
    assert cur.fetchone() == (1,)


def test_the_box_keeps_its_own_rating(cur, left):
    cur.execute("UPDATE albums SET user_rating = 2 WHERE title = %s", (BOX,))
    _start()
    assert _his(cur, BOX) == {**HIS, "rating": 2.0}


def test_songs_on_several_cards_go_to_the_one_with_most(cur, left):
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Best Of')", (str(uuid.uuid4()),))
    cur.execute("""INSERT INTO album_variants (album_id, directory_path, raw_title, raw_artist)
                   SELECT id, '/m/Best Of', title, %s FROM albums WHERE title = 'Best Of' RETURNING id""", (BAND,))
    cur.execute("UPDATE media_files SET album_variant_id = %s WHERE raw_track_name = 'T10-1'", cur.fetchone())
    _start()
    assert _his(cur, BOX) == HIS and _his(cur, "Best Of") == NOTHING


@pytest.mark.parametrize("by", (_start, _reconcile, _scan), ids=("the start", "the page", "a scan"))
def test_cards_none_of_whose_songs_are_here_stay_as_they_are(cur, box, by):
    """Four such stand on the owner's node, one with an evening's songs on it:
    another kind, theirs is not the yes."""
    cards = {"The Best Of": "Various Artists", "remix": "Various Artists", "The Very Best": "Lou", "Raw": "Aux"}
    for title, artist in cards.items():
        album = _card(cur, title, [f"{title} {i}" for i in range(1, 4)], artist=artist)
        _analysed(cur, album)
    cur.execute("INSERT INTO session_tracks (session_id, position, track_id, album_id) SELECT (SELECT id FROM listening_sessions), "
                "10 + position, track_id, album_id FROM album_tracks WHERE album_id = %s", (_of(cur, "The Very Best"),))
    before = _facts(cur)
    if by is _reconcile:
        for artist in sorted(set(cards.values())):
            by(cur, artist)
    else:
        by()
    assert _shelf(cur) == {BOX: (9, 0), "Disc 10": (1, 3), **{title: (0, 3) for title in cards}}
    assert _facts(cur) == before
    cur.execute("SELECT count(*) FROM session_tracks WHERE album_id = %s", (_of(cur, "The Very Best"),))
    assert cur.fetchone() == (3,)


@pytest.mark.parametrize("short_of", ("a song", "no release", "no file", "no pick", "his own"))
def test_a_card_short_of_any_of_the_three_stays(cur, left, short_of):
    group = str(uuid.uuid4())
    if short_of == "a song":
        cur.execute("DELETE FROM media_files WHERE raw_track_name = 'T10-2'")
    elif short_of == "no release":
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' WHERE id = %s", (group, CARD))
    elif short_of == "no file":
        cur.execute("UPDATE album_variants SET album_id = %s WHERE directory_path LIKE '%%/Disc 9'", (CARD,))
    elif short_of == "no pick":
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (CARD,))
    else:
        cur.execute("UPDATE albums SET imported = true WHERE id = %s", (CARD,))
    assert _start() == 0
    _reconcile(cur, groups=[group])
    assert _his(cur, "Disc 10") == HIS and _shelf(cur)["Disc 10"][1] == 3


def test_a_card_with_no_tracklist_is_no_such_card(cur, left):
    """Nothing says whose songs it held."""
    cur.execute("DELETE FROM album_tracks WHERE album_id = %s", (CARD,))
    assert _start() == 0 and _his(cur, "Disc 10") == HIS
