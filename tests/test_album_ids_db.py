"""An album's id is its title and its first artist's name; the scanner makes a
card's with the credit its tags give, and one the canon puts under another
artist takes his (CANON-WHOLE-1, 2026-12-26; canon.occurrence.ids_follow_artists).

A copy tagged "Vesper Lane, Ingrid Moss & The Harbour Choir" is Vesper Lane's by
the reading of its files; its card kept the id the tag's words made, and beside
it stood the album of his that has that title and MusicBrainz's group — a seed
pick, no fold takes one —, owned and missing at once on the artist's page.

On a real PostgreSQL built from the migrations, on a node with the dump and on
one fed by slices; the names are made up. Skipped without a cluster."""

import logging
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from mb_fakes import gid  # noqa: E402
from tests.test_canon_takes_db import node  # noqa: E402,F401
from tests.test_copy_removal_db import library  # noqa: E402,F401
from tests.test_library_reread_db import _flac, _tag, template  # noqa: E402,F401

LEAD, OTHERS = "Vesper Lane", ("Ingrid Moss", "Harbour Choir")
TAG = "Vesper Lane, Ingrid Moss & Harbour Choir"
ALBUM = "Tidewater"
SONGS = [("Movement One", 181), ("Movement Two", 192), ("Movement Three", 243), ("Movement Four", 214)]
GROUP = gid(f"group {ALBUM}")


def _id(artist: str, title: str = ALBUM) -> str:
    from uuid_utils import album_uuid
    return str(album_uuid(title, artist))


def _catalogue(node, title: str = ALBUM, by=(LEAD, *OTHERS)) -> None:  # noqa: F811
    """MusicBrainz's group of the collaboration, one release of it: each song printed under the album's name."""
    credit = node.by(*by)
    node.mb.release(gid(f"release {title}"), title, node.mb.release_group(gid(f"group {title}"), title, credit), credit,
                    [(f"{title}: {t}", s * 1000, gid(f"{title}/{t}")) for t, s in SONGS])


def _row(node, artist: str = LEAD, imported: bool = True, pick: bool = True, group: str = GROUP,  # noqa: F811
         rank: int = 7) -> str:
    """The album no file here is of: a seed's pick, or the mint's phantom. MusicBrainz's tracklist, its credit's
    artists, a genre, a description."""
    from uuid_utils import artist_uuid, track_uuid
    cur, album = node.cur, _id(artist)
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported, release_year) VALUES (%s, %s, %s, %s, 2020)",
                (album, ALBUM, group, imported))
    for name in (LEAD, *OTHERS):
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (str(artist_uuid(name)), name))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (album, str(artist_uuid(name))))
    for n, (t, s) in enumerate(SONGS, 1):
        title = f"{ALBUM}: {t}"
        track = str(track_uuid(title, artist))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (track, str(artist_uuid(artist))))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms, imported) "
                    "VALUES (%s, %s, 1, %s, %s, %s, %s)", (album, track, n, gid(f"{ALBUM}/{t}"), s * 1000, imported))
    cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'curated', 'Three at one tide.')",
                (album,))
    if pick:
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, %s)", (album, rank))
    return album


def _cards(node) -> list:  # noqa: F811
    """Every album row: (id, copies, slots, slots on a file's track, a pick)."""
    node.cur.execute("""
        SELECT a.id::text AS id, (SELECT count(*) FROM album_variants v WHERE v.album_id = a.id) AS copies,
               (SELECT count(*) FROM album_tracks t WHERE t.album_id = a.id) AS slots,
               (SELECT count(*) FROM album_tracks t WHERE t.album_id = a.id
                   AND EXISTS (SELECT 1 FROM media_files f WHERE f.track_id = t.track_id)) AS held,
               EXISTS (SELECT 1 FROM seed_picks s WHERE s.album_id = a.id) AS pick
          FROM albums a ORDER BY 2 DESC, 1""")
    return [tuple(r.values()) for r in node.cur.fetchall()]


def _due(node) -> int:  # noqa: F811
    """How many artists of files a Scan that brings nothing has the canon ask."""
    node.cur.execute("""SELECT count(DISTINCT ar.id) AS n FROM artists ar JOIN track_artists ta ON ta.artist_id = ar.id AND ta.role = 'primary'
                          JOIN owned_files f ON f.track_id = ta.track_id
                         WHERE ar.last_mb_sync IS NULL OR f.content_at > ar.last_mb_sync""")
    return node.cur.fetchone()["n"]


def _rest(node) -> None:  # noqa: F811
    """Passes until nobody is due: a scan's own, and the background's after it."""
    for _ in range(5):
        node.canon()
        if not _due(node):
            return
    node.cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL")
    raise AssertionError(f"the canon does not come to rest: {[r['name'] for r in node.cur.fetchall()]}")


@pytest.mark.parametrize("imported, pick", ((True, True), (False, True), (False, False)),
                         ids=("the seed's pick", "the master's pick", "the mint's phantom"))
def test_the_card_is_the_album_that_has_its_artists_id(node, imported, pick):  # noqa: F811
    """One row, the pick's own, with the copy and every slot on its files. Red
    before for both picks: the copy's card beside a pick no file is of."""
    _catalogue(node)
    album = _row(node, imported=imported, pick=pick)
    node.bring(TAG, ALBUM, SONGS)
    assert _cards(node)[0][:2] == (_id(TAG), 1)     # until the canon has read whose the files are
    # at the first pass (on slices his name waits for MusicBrainz's answers), and at rest
    for passes in (node.canon,) * (not node.fake) + (lambda: _rest(node),):
        passes()
        assert _cards(node) == [(album, 1, 4, 4, pick)]
        node.cur.execute("SELECT array_agg(ar.name ORDER BY ar.name) AS names FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id")
        # an owned album's artists are its files', a pick's the seed's
        assert node.cur.fetchone()["names"] == (sorted([LEAD, *OTHERS]) if pick else [LEAD])


def test_a_card_nothing_has_the_id_of_takes_it(node):  # noqa: F811
    """No pick, no phantom: what comes later by that name finds the card."""
    _catalogue(node)
    node.bring(TAG, ALBUM, SONGS)
    _rest(node)
    assert _cards(node) == [(_id(LEAD), 1, 0, 0, False)]
    for _ in range(2):                  # the seed, and the same seed again
        album = _row_lands(node)
        node.whole_pass()
        assert _cards(node) == [(album, 1, 4, 4, True)]


def _row_lands(node) -> str:  # noqa: F811
    """The seed's pick by its own import, on a node that has the files."""
    import seed_import
    from uuid_utils import artist_uuid, track_uuid
    album, artist = _id(LEAD), str(artist_uuid(LEAD))
    tracks = [(str(track_uuid(f"{ALBUM}: {t}", LEAD)), f"{ALBUM}: {t}", n, t, s) for n, (t, s) in enumerate(SONGS, 1)]
    seed_import.insert_structural(node.cur.connection, {
        "artists": [{"id": artist, "name": LEAD, "artist_type": "unknown", "gender": "unknown", "is_vocalist": None}],
        "albums": [{"id": album, "title": ALBUM, "release_year": 2020, "label": None, "catalog_number": None,
                    "total_tracks": 4, "loose": False, "musicbrainz_id": GROUP, "mb_match_confidence": None, "cover_url": None}],
        "tracks": [{"id": i, "title": title, "occurrence": 1} for i, title, _n, _t, _s in tracks],
        "album_tracks": [{"album_id": album, "track_id": i, "disc": 1, "position": n,
                          "recording_mbid": gid(f"{ALBUM}/{t}"), "length_ms": s * 1000} for i, _title, n, t, s in tracks],
        "track_artists": [{"track_id": i, "artist_id": artist, "role": "primary"} for i, *_x in tracks],
        "album_artists": [{"album_id": album, "artist_id": artist, "role": "primary", "mbid": None}],
        "seed_picks": [{"album_id": album, "tier": 1, "rank": 7}]}, whole_picks=True)
    return album


def test_it_stays_one_card_whatever_comes_after(node):  # noqa: F811
    """The same folder scanned again, a file that arrives in it, a second copy
    in another folder, one under the plain name: the scanner makes the tag's id
    each time a folder is new, and each time the canon gives it back. Then a
    Scan with nothing new has nobody to ask, and whole passes change no row."""
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS[:3])
    node.canon()
    for bring, copies in ((lambda: node.bring(TAG, ALBUM, SONGS[:3]), 1), (lambda: node.bring(TAG, ALBUM, SONGS), 1),
                          (lambda: node.bring(TAG, ALBUM, SONGS, folder="Tidewater, the vinyl"), 2),
                          (lambda: node.bring(LEAD, ALBUM, SONGS), 3)):
        bring()
        _rest(node)
        assert [c[:2] for c in _cards(node)] == [(album, copies)]
    assert _cards(node) == [(album, 3, 4, 4, True)]
    node.cur.execute("SELECT id::text, updated_at::text FROM albums")
    before = node.cur.fetchall()
    node.whole_pass()
    node.whole_pass()
    node.cur.execute("SELECT id::text, updated_at::text FROM albums")
    assert node.cur.fetchall() == before


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg")
def test_files_read_again_and_tagged_otherwise_find_their_album(node, tmp_path, template):  # noqa: F811
    """The scanner's own walk of files on the disk: read again whole, a song
    more, one tagged with the plain name and then all, the album's title
    changed and put back. One card each time, no copy apart from its files."""
    import library_root
    import scanner
    _catalogue(node)
    node.cur.execute("UPDATE mb_track SET length = 3000")
    node.cur.execute("UPDATE mb_recording SET length = 3000")
    album = _row(node)
    folder = tmp_path / "music" / "Vesper" / "tide"
    (tmp_path / "music").mkdir(exist_ok=True)
    files = [_flac(template, folder / f"{n:02d}.flac", t, TAG, ALBUM, albumartist=TAG, track=n)
             for n, (t, _s) in enumerate(SONGS[:3], 1)]
    library_root.apply()

    def scan(**kw):
        scanner.LibraryScanner().scan_and_import(**kw)
        _rest(node)
        return [c[:2] for c in _cards(node) if c[1]]
    assert scan() == [(album, 1)]
    assert scan(skip_existing=False) == [(album, 1)]
    files.append(_flac(template, folder / "04.flac", SONGS[3][0], TAG, ALBUM, albumartist=TAG, track=4))
    assert scan() == [(album, 1)]
    _tag(files[0], artist=LEAD, albumartist=LEAD)
    assert scan() == [(album, 1)]       # (by its tag another album's copy, until the canon has read it)
    for f in files[1:]:
        _tag(f, artist=LEAD, albumartist=LEAD)
    assert scan() == [(album, 1)]
    for f in files:
        _tag(f, artist=TAG, albumartist=TAG, album="Ebb")
    away = scan()
    assert len(away) == 1 and away[0][1] == 1
    for f in files:
        _tag(f, artist=TAG, albumartist=TAG, album=ALBUM)
    assert scan() == [(album, 1)]
    assert scan(skip_existing=False) == [(album, 1)]
    assert [c for c in _cards(node)] == [(album, 1, 4, 4, True)]


def test_all_that_hung_on_the_card_is_on_the_album(node):  # noqa: F811
    """The evenings begun from it and their songs, a listen, its rating, its
    genre; the pick keeps its description and its place among the picks, and
    MusicBrainz's credit is read for a card with files."""
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS)
    cur, card = node.cur, _id(TAG)
    cur.execute("UPDATE albums SET user_rating = 4.5 WHERE id = %s", (card,))
    cur.execute("INSERT INTO genres (id, name) VALUES (gen_random_uuid(), 'tidal') "
                "ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id::text AS id")
    cur.execute("INSERT INTO album_genres (album_id, genre_id, source, count) VALUES (%s, %s, 'filetag', 4)",
                (card, cur.fetchone()["id"]))
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, track_count, ended_at) "
                "VALUES ('album', %s, 4, now()) RETURNING id::text AS id", (card,))
    evening = cur.fetchone()["id"]
    cur.execute("INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id) "
                "SELECT %s, track_number, track_id, id, %s FROM media_files", (evening, card))
    cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed, source) "
                "SELECT track_id, id, now() - track_number * interval '1 hour', true, 'sautium' FROM media_files")
    _rest(node)
    assert _cards(node) == [(album, 1, 4, 4, True)]
    from credits import derive_album_credits
    derive_album_credits([album])           # what the copy's move told its listener (album_credits_copy_due)
    cur.execute("""SELECT (SELECT user_rating FROM albums) AS rating, (SELECT count(*) FROM listening_history) AS listens,
                          (SELECT origin_album_id::text FROM listening_sessions) AS evening,
                          (SELECT count(*) FROM session_tracks st JOIN media_files f ON f.id = st.media_file_id
                                                                    AND f.track_id = st.track_id
                            WHERE st.album_id = %(a)s) AS songs,
                          (SELECT count(*) FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                            WHERE ag.album_id = %(a)s AND g.name = 'tidal') AS genre,
                          (SELECT summary FROM album_descriptions WHERE album_id = %(a)s) AS words,
                          (SELECT rank FROM seed_picks) AS rank,
                          (SELECT array_agg(name ORDER BY position) FROM album_credits WHERE album_id = %(a)s) AS credited""",
                {"a": album})
    assert dict(cur.fetchone()) == {"rating": 4.5, "listens": 4, "evening": album, "songs": 4, "genre": 1,
                                    "words": "Three at one tide.", "rank": 7, "credited": [LEAD, *OTHERS]}


def test_the_copy_an_hqplayer_holds_goes_with_the_card(node):  # noqa: F811
    import scanner
    _catalogue(node)
    album = _row(node)
    node.cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    box = node.cur.fetchone()["id"]
    scanner.import_metadata([("/hqp/tide", {
        "file_path": f"/hqp/tide/{n:02d}.flac", "title": t, "artist": TAG, "album_artist": TAG, "album": ALBUM, "year": 2004,
        "track_number": n, "disc_number": 1, "duration_seconds": s, "file_format": "FLAC", "is_lossless": True,
        "sample_rate": 44100, "bit_depth": 16}) for n, (t, s) in enumerate(SONGS, 1)],
        sink=scanner.FileSink("hqplayer", box), stats={})
    _rest(node)
    assert _cards(node)[0][:2] == (album, 1)
    node.bring(TAG, ALBUM, SONGS)
    _rest(node)
    assert _cards(node) == [(album, 2, 4, 4, True)]
    node.cur.execute("SELECT count(*) AS n FROM hqp_library_files f JOIN album_variants v ON v.id = f.album_variant_id "
                     "WHERE v.album_id = %s AND v.hqp_endpoint_id = %s", (album, box))
    assert node.cur.fetchone()["n"] == 4


def test_of_two_ratings_the_album_s_own_stays_and_the_other_is_said(node, caplog):  # noqa: F811
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS)
    node.cur.execute("UPDATE albums SET user_rating = CASE WHEN id = %s THEN 4 ELSE 2.5 END", (album,))
    with caplog.at_level(logging.WARNING, logger="canon.identity"):
        _rest(node)
    node.cur.execute("SELECT id::text AS id, user_rating FROM albums")
    assert [(r["id"], float(r["user_rating"])) for r in node.cur.fetchall()] == [(album, 4.0)]
    assert [m for m in caplog.messages if "rated 4.00 and 2.50" in m]


@pytest.mark.parametrize("case", ("another record of the title", "no group beside a phantom", "a pick itself",
                                  "two first artists", "the AI canon's group", "loose tracks"))
def test_a_card_whose_artist_or_record_is_not_settled_stays_as_it_is(node, case):  # noqa: F811
    from canon.occurrence import ids_of_a_tag
    import database
    if case != "no group beside a phantom":
        _catalogue(node)
    node.bring(TAG, ALBUM, SONGS)
    _row(node, imported=False, pick=False, group=gid("another record") if case == "another record of the title" else GROUP)
    cur, card = node.cur, _id(TAG)
    from uuid_utils import artist_uuid
    cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s", (str(artist_uuid(LEAD)), card))
    cur.execute("DELETE FROM track_artists WHERE track_id IN (SELECT track_id FROM media_files) AND role = 'primary'")
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) SELECT DISTINCT track_id, %s::uuid, 'primary'::credit_role FROM media_files",
                (str(artist_uuid(LEAD)),))
    if case != "no group beside a phantom":
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' WHERE id = %s", (GROUP, card))
    with database.SessionLocal() as db:
        due = ids_of_a_tag(db)
    if case in ("another record of the title", "no group beside a phantom"):
        assert due == []
        return
    assert due == [(card, _id(LEAD))]       # but for what the case says of the card
    if case == "a pick itself":
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 9)", (card,))
    elif case == "two first artists":
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (card, str(artist_uuid(OTHERS[0]))))
        with database.SessionLocal() as db:     # whom no file credits: the settle takes him off
            assert ids_of_a_tag(db) == [(card, _id(LEAD))]
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) SELECT min(track_id::text)::uuid, %s, 'primary' FROM media_files",
                    (str(artist_uuid(OTHERS[0])),))
    elif case == "the AI canon's group":
        cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE id = %s", (card,))
    else:
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL, loose = true WHERE id = %s", (card,))
    with database.SessionLocal() as db:
        assert ids_of_a_tag(db) == []


def test_the_card_stays_while_musicbrainz_has_not_answered(node):  # noqa: F811
    """On a node fed by slices the reading of the credit and the group wait
    for its word: so does the id."""
    from canon import content
    if not node.fake:
        pytest.skip("the dump answers at once")
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS)
    content.canonicalize_pending()
    assert _cards(node) == [(_id(TAG), 1, 0, 0, False), (album, 0, 4, 0, True)]
    _rest(node)
    assert _cards(node) == [(album, 1, 4, 4, True)]


def test_a_copy_on_its_groups_own_id_is_its_files_artists(node):  # noqa: F811
    """A copy tagged with the one name comes to the phantom's id by itself, and
    finds MusicBrainz's three there: they are no artists of an owned album,
    whose deal the first of them by id would hold — the next copy, tagged with
    all three, is one card with it."""
    _catalogue(node)
    album = _row(node, imported=False, pick=False)
    node.bring(LEAD, ALBUM, SONGS)
    _rest(node)
    assert _cards(node) == [(album, 1, 4, 4, False)]
    node.cur.execute("SELECT array_agg(ar.name) AS names FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id")
    assert node.cur.fetchone()["names"] == [LEAD]
    node.bring(TAG, ALBUM, SONGS)
    _rest(node)
    assert _cards(node) == [(album, 2, 4, 4, False)]


def test_two_records_of_one_title_stay_two(node):  # noqa: F811
    """A copy of each, one tagged with the collaboration's credit: their one
    id is the first's, and neither takes the other in, pass after pass."""
    _catalogue(node)
    solo = [("Low Water", 131), ("Salt", 162), ("Kingfisher", 173), ("Wheat", 144)]
    node.mb.release(gid("solo"), ALBUM, node.mb.release_group(gid("group solo"), ALBUM, node.by(LEAD)), node.by(LEAD),
                    [(t, s * 1000, gid(f"solo/{t}")) for t, s in solo])
    node.bring(LEAD, ALBUM, solo)
    _rest(node)
    node.bring(TAG, ALBUM, SONGS)
    _rest(node)
    node.whole_pass()
    cards = _cards(node)
    assert [c[1] for c in cards] == [1, 1]
    node.whole_pass()
    assert _cards(node) == cards
    node.cur.execute("SELECT count(DISTINCT musicbrainz_id) AS n FROM albums")
    assert node.cur.fetchone()["n"] == 2


@pytest.mark.parametrize("title", ("Heron", "Ebb"), ids=("his other card's title", "the title of a card of his that is away"))
def test_a_card_that_comes_to_another_artist_is_dealt_with_his(node, tmp_path, template, title):  # noqa: F811
    """An album tagged with a title a card of his has: the scanner's new card
    is the tag's credit's, the canon deals that one's cards, and the settle
    then puts the album under him. The id his name makes is taken, so nothing
    else asked him, and two cards of one title stood on his page until a pass
    had some other reason to (the late deals of CANON-WHOLE-1)."""
    import library_root
    import scanner
    for name in (ALBUM, "Heron", "Ebb"):
        _catalogue(node, name)
    node.cur.execute("UPDATE mb_track SET length = 3000")
    node.cur.execute("UPDATE mb_recording SET length = 3000")
    music = tmp_path / "music" / "Vesper"
    files = {name: [_flac(template, music / name / f"{n:02d}.flac", f"{name}: {t}", TAG, name, albumartist=TAG, track=n)
                    for n, (t, _s) in enumerate(SONGS, 1)] for name in (ALBUM, "Heron", "Ebb")}
    library_root.apply()

    def cards():
        node.cur.execute("SELECT title, musicbrainz_id::text AS grp, id::text AS id FROM albums ORDER BY id")
        return [tuple(r.values()) for r in node.cur.fetchall()]

    def scan():
        reader = scanner.LibraryScanner()
        reader.scan_and_import()
        scanner.set_aside_missing(reader.last_scopes, reader.last_disk_paths, reader.last_unread, reader.last_gone,
                                  reader.last_began)
        _rest(node)
    scan()
    if title == "Ebb":
        shutil.rmtree(music / "Ebb")
        scan()
    for f in files[ALBUM]:
        _tag(f, album=title)
    scan()
    at_rest = cards()
    assert len({name for name, *_x in at_rest}) == len(at_rest) == 3, at_rest
    node.whole_pass()
    assert cards() == at_rest


def test_a_copy_musicbrainz_knows_nothing_of_joins_the_copies_of_its_tag(node):  # noqa: F811
    """A second copy of other lengths, bound by nothing: by the tag's id it was
    one card with the first, and it is where the first went."""
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS)
    _rest(node)
    node.bring(TAG, ALBUM, [(f"{t} (from the tape)", s * 2) for t, s in SONGS], folder="Tidewater, the tape")
    _rest(node)
    assert [c[:2] for c in _cards(node)] == [(album, 2)]


def test_an_album_musicbrainz_has_not_keeps_the_tag_s_id(node):  # noqa: F811
    """With no group: its second copy finds it by that id."""
    node.by(LEAD), node.by(OTHERS[0]), node.by(OTHERS[1])
    for folder in (None, "Tidewater, the tape"):
        node.bring(TAG, ALBUM, SONGS, folder=folder)
        _rest(node)
    assert [c[:2] for c in _cards(node)] == [(_id(TAG), 2)]


def test_various_artists_is_nobody(node):  # noqa: F811
    """A compilation tagged "VA of Pärnu", of a group and under Various
    Artists, whose name with a title says no record."""
    from canon.match import SPECIAL_PURPOSE_ARTISTS
    from canon.occurrence import ids_of_a_tag
    from uuid_utils import artist_uuid
    import database
    cur, va = node.cur, str(artist_uuid("Various Artists"))
    node.bring("VA of Pärnu", "Summer", [(t, s, f"Singer {i}") for i, (t, s) in enumerate(SONGS)])
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Various Artists') ON CONFLICT DO NOTHING", (va,))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified') "
                "ON CONFLICT DO NOTHING", (SPECIAL_PURPOSE_ARTISTS[0], va))
    cur.execute("UPDATE album_artists SET artist_id = %s WHERE role = 'primary'", (va,))
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified'", (GROUP,))
    with database.SessionLocal() as db:
        assert ids_of_a_tag(db) == []
    cur.execute("DELETE FROM artist_mbids WHERE artist_id = %s", (va,))
    with database.SessionLocal() as db:
        assert ids_of_a_tag(db) == [(_id("VA of Pärnu", "Summer"), _id("Various Artists", "Summer"))]


def test_the_ids_are_given_under_the_derives_lock(node, monkeypatch):  # noqa: F811
    """Taken before the first row is written: an import beside it takes the
    lock and then the rows, and each would wait for the other."""
    from canon import occurrence
    from credits import CREDITS_LOCK_KEY
    from database import get_db_context
    from sqlalchemy import text
    first, held = occurrence._artists_of_files, []

    def of_files(db, albums):
        held.append(db.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                                    "AND granted AND ((classid::bigint << 32) | objid::bigint) = :k"), {"k": CREDITS_LOCK_KEY}).scalar())
        return first(db, albums)
    monkeypatch.setattr(occurrence, "_artists_of_files", of_files)
    with get_db_context() as db:
        occurrence.ids_follow_artists(db, [])
    assert held == [1]


def _left_out_of_a_share(node) -> set:  # noqa: F811
    """The albums another node would not take of this one's: no name in the file makes their ids."""
    import share
    names = share._Names()
    for section, sql in (("artists", "SELECT id::text AS id, name FROM artists"),
                         ("albums", "SELECT id::text AS id, title, loose FROM albums"),
                         ("album_artists", "SELECT album_id::text AS album_id, artist_id::text AS artist_id, role FROM album_artists")):
        node.cur.execute(sql)
        names.read(section, [dict(r) for r in node.cur.fetchall()])
    return names.misnamed()["albums"]


@pytest.mark.parametrize("second", (False, True), ids=("under one artist", "and under a second no file credits"))
def test_the_start_step_wakes_the_artists_of_such_cards_once(node, second):  # noqa: F811
    """A node whose canon ran before: the card under its artist, the id the
    tag's, which a share's reader takes for a wrong one. The step only wakes;
    the pass gives the id, and the step run again finds none. A second artist
    of the card whom no file credits is no reason to leave it: the pass takes
    him off (READ-CANON-WHOLE-1, finding 5)."""
    import db_migrate
    from uuid_utils import artist_uuid
    _catalogue(node)
    album = _row(node)
    node.by("Oak Assembly")
    node.bring(TAG, ALBUM, SONGS)
    node.bring("Oak Assembly", "Harbour", SONGS)
    with pytest.MonkeyPatch.context() as mp:
        from canon import occurrence
        mp.setattr(occurrence, "ids_follow_artists", lambda db, copies, credited: (0, set()))
        _rest(node)
    assert (album, 1) not in [c[:2] for c in _cards(node)]
    if second:
        node.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                         (_id(TAG), str(artist_uuid(OTHERS[0]))))
    assert _left_out_of_a_share(node) == {_id(TAG)}
    assert db_migrate._wake_under_a_tags_id(node.cur.connection) == {"albums": 1, "artists": 1}
    node.cur.execute("SELECT id::text AS id FROM artists WHERE last_mb_sync IS NULL AND id = %s", (str(artist_uuid(LEAD)),))
    assert node.cur.fetchone()
    _rest(node)
    assert (album, 1, 4, 4, True) in _cards(node)
    assert db_migrate._wake_under_a_tags_id(node.cur.connection) == {"albums": 0, "artists": 0}
    assert _left_out_of_a_share(node) == set()


def test_a_start_wakes_them_once(node, scratch_dsn, monkeypatch):  # noqa: F811
    """Both one-time steps of CANON-WHOLE-1, by the start itself: the copy a
    release before bound song by song, and the card under its tag's id."""
    from urllib.parse import urlparse
    import db_migrate
    import seed_import
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(host=url.hostname, port=url.port, user=url.username, password=url.password,
                           db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, f"postgres_{key}", value)
    steps, marked = ("whole_copies_v1", "album_ids_v1"), db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, name: marked(c, name) if name in steps else True)
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    _catalogue(node)
    album = _row(node)
    node.bring(TAG, ALBUM, SONGS)
    with pytest.MonkeyPatch.context() as mp:
        from canon import occurrence
        mp.setattr(occurrence, "ids_follow_artists", lambda db, copies, credited: (0, set()))
        _rest(node)
    node.cur.execute("UPDATE media_files SET recording_mbid = NULL WHERE track_number = 2")
    node.cur.execute("UPDATE artists SET last_mb_sync = now()")
    node.cur.execute("DELETE FROM _schema_migrations WHERE filename = ANY(%s)", (list(steps),))
    first = db_migrate.apply_pending()
    # (the second finds his artist due already)
    assert (first["whole_copies_woken"], first["album_ids_woken"]) == ({"copies": 1, "artists": 1}, {"albums": 1, "artists": 0})
    _rest(node)
    assert (album, 1, 4, 4, True) in _cards(node)
    node.cur.execute("SELECT count(*) AS n FROM media_files WHERE recording_mbid IS NULL")
    assert node.cur.fetchone()["n"] == 0
    assert not {"whole_copies_woken", "album_ids_woken"} & db_migrate.apply_pending().keys()
