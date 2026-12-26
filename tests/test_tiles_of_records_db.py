"""One tile of an artist's shelf is one record, by the songs (TILE-GROUP-1).

Until 2026-12-26 a title made two albums one: a record and its remixes, two
records of one name, stood behind one tile though MusicBrainz has a group for
each. A title asks now, and the songs of the files answer
(release_groups._records); and a shelf's albums are by their own artists, not
all by the one whose page it is.

On a real PostgreSQL built from the migrations; skipped without a cluster."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from uuid_utils import artist_uuid  # noqa: E402

VELA = "Vela Strand"
SONGS = [(f"Song {n}", 180 + 13 * n) for n in range(1, 11)]
OTHERS = [(f"Tune {n}", 171 + 13 * n) for n in range(1, 11)]
G1, G2 = str(uuid.uuid5(uuid.NAMESPACE_URL, "group 1")), str(uuid.uuid5(uuid.NAMESPACE_URL, "group 2"))


def named(songs, take=""):
    """The songs with MusicBrainz's recordings of them."""
    return [(t, s, str(uuid.uuid5(uuid.NAMESPACE_URL, f"recording {t} {take}"))) for t, s in songs]


class Library:
    def __init__(self, cur):
        self.cur = cur

    def artist(self, name):
        got = str(artist_uuid(name))
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (got, name))
        return got

    def track(self, title, by):
        got = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{by} {title}"))
        self.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s) ON CONFLICT DO NOTHING", (got, title))
        return got

    def album(self, title, songs, group=None, by=(VELA,), guest=None, loose=False):
        """An album with a copy here; a song: (title, seconds[, recording])."""
        album = str(uuid.uuid4())
        self.cur.execute("INSERT INTO albums (id, title, musicbrainz_id, loose) VALUES (%s, %s, %s, %s)",
                         (album, title, group, loose))
        for name in by:
            self.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                             (album, self.artist(name)))
        self.cur.execute("INSERT INTO album_variants (album_id, directory_path, raw_title) VALUES (%s, %s, %s) RETURNING id",
                         (album, f"/music/{album}", title))
        variant = self.cur.fetchone()[0]
        for n, (song, seconds, *recording) in enumerate(songs, 1):
            track = self.track(song, by[0])
            for name, role in [(name, "primary") for name in by] + [(guest, "featured")] * bool(guest):
                self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, %s) "
                                 "ON CONFLICT DO NOTHING", (track, self.artist(name), role))
            self.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, duration_seconds, "
                             "track_number, disc_number, sample_rate, bit_depth, is_lossless, recording_mbid) "
                             "VALUES (%s, %s, %s, %s, %s, 1, 44100, 16, true, %s)",
                             (track, variant, f"/music/{album}/{n:02d}.flac", seconds, n, *(recording or [None])))
        return album

    def shelf(self, name=VELA):
        """His page's tiles, each as the albums it opens: the page of its
        editions, or the album it is."""
        from routers.artists import get_artist
        from routers.release_groups import get_release_group
        tiles = []
        for tile in get_artist(self.artist(name), sort="release_year", mbid=None)["albums"]:
            page = [e["album_id"] for e in get_release_group(tile["group_id"])["editions"]]
            assert len(page) == tile["edition_count"], (tile["title"], page)
            tiles.append(frozenset(page))
        return set(tiles)


@pytest.fixture
def library(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    import routers.artists
    monkeypatch.setattr(routers.artists, "_is_discography_stale", lambda last: False, raising=False)
    with conn.cursor() as cur:
        yield Library(cur)
    conn.close()
    pool.closeall()
    engine.dispose()


LONGER = [(t, s + 40) for t, s in SONGS]


@pytest.mark.parametrize("one, other, tiles", [
    # two groups of MusicBrainz's
    (("Tides", SONGS, G1), ("Tides (2003)", OTHERS, G2), 2),
    (("Tides", named(SONGS), G1), ("Tides: The Remixes", named(SONGS, "remix"), G2), 2),
    (("Tides", SONGS, G1), ("Tides (Single)", SONGS[:1], G2), 2),
    (("Tides", SONGS, G1), ("Tides (Bonus Sessions)", SONGS[:5] + OTHERS[:5], G2), 2),
    (("Tides", SONGS[:3], G1), ("Tides: Complete Recordings", SONGS, G2), 2),
    (("Tides", SONGS, G1), ("Tides (Remastered)", SONGS + OTHERS[:2], G2), 1),
    (("Tides (Disc 1)", SONGS, G1), ("Tides (Disc 2)", OTHERS, G2), 2),
    # one of the two in none
    (("Tides", SONGS, G1), ("Tides (Deluxe Edition)", SONGS + OTHERS[:5], None), 1),
    (("Tides", SONGS, G1), ("Tides (Bonus Sessions)", SONGS[:4] + OTHERS[:6], None), 2),
    (("Tides", SONGS, G1), ("Tides (Live)", LONGER, None), 2),
    (("Tides", SONGS, G1), ("Tides — Another Song", OTHERS, None), 2),
    # both in none
    (("Tides", SONGS, None), ("Tides [2003]", OTHERS, None), 2),
    (("Tides", SONGS, None), ("Tides (Deluxe Edition)", SONGS, None), 1),
    (("Tides, Disc 1", SONGS, None), ("Tides, Disc 2", OTHERS, None), 1),
    (("Tides Vol. 1", SONGS, None), ("Tides Vol. 2", OTHERS, None), 2),
    # what a song is: a recording where both files have one, its length always
    (("Tides", named(SONGS), None), ("Tides (Instrumentals)", named(SONGS, "instrumental"), None), 2),
    (("Tides", named(SONGS), None), ("Tides (Remastered)", SONGS, None), 1),
    (("Tides", named(SONGS), None), ("Tides (Live)", named(LONGER), None), 2),
    # one group, whatever is played; and no title, no question
    (("Tides", SONGS, G1), ("The Night Sessions", OTHERS, G1), 1),
    (("Tides", SONGS, None), ("Night", SONGS, None), 2),
])
def test_two_albums_are_one_tile_by_their_songs(library, one, other, tiles):
    ids = {library.album(*one), library.album(*other)}
    shelf = library.shelf()
    assert (len(shelf), set().union(*shelf)) == (tiles, ids)


def test_an_album_with_no_group_goes_to_the_record_it_is_most_like(library):
    """And makes no one record of two that MusicBrainz tells apart."""
    first = library.album("Tides", SONGS, G1)
    second = library.album("Tides (Remastered)", SONGS[:7] + OTHERS[:3], G2)
    deluxe = library.album("Tides (Deluxe Edition)", SONGS[:7] + OTHERS[:4], None)
    assert library.shelf() == {frozenset([first]), frozenset([second, deluxe])}


def test_what_others_made_with_him_is_by_them(library):
    """On a guest's shelf two performers' records of one work, and the discs of
    a compilation: his being on both makes no one record of them. Behind one
    tile one of the two could not be reached, for the page of the editions
    asks each album's own artist."""
    two = {library.album("Goldberg Variations", SONGS, group, by=(by,), guest="Harbour Strings")
           for by, group in (("Kael Morrow", G1), ("Teo Lunde", None))}
    discs = {library.album(f"Night Cinema [CD{n}]", songs, by=("Various Artists",), guest="Harbour Strings")
             for n, songs in ((1, SONGS), (2, OTHERS))}
    assert library.shelf("Harbour Strings") == {frozenset([a]) for a in two | discs}


def test_loose_tracks_are_no_edition(library):
    two = {library.album("Tides", SONGS), library.album("Tides", SONGS, loose=True)}
    assert library.shelf() == {frozenset([a]) for a in two}


def test_any_edition_opens_the_whole_record_and_an_old_address_what_is_left(library):
    """The id of a tile is its primary edition's: links to it outlive the tile."""
    from fastapi import HTTPException
    from routers.release_groups import get_release_group
    by_two = library.album("Tides (Orchestral)", named(OTHERS), G1, by=(VELA, "Harbour Strings"))
    plain = library.album("Tides", SONGS, G1)
    remixes = library.album("Tides (Remixes)", OTHERS, G2)
    # beside the group's edition by its other artist alone
    theirs = library.album("Tides (Orchestral) [Bonus]", named(OTHERS + SONGS[:1]), None, by=("Harbour Strings",))

    def page(album):
        got = get_release_group(album)
        return got["id"], got["name"], {e["album_id"] for e in got["editions"]}
    for album in (by_two, plain, theirs):
        assert page(album) == (plain, "Tides", {by_two, plain, theirs})
    assert page(remixes)[::2] == (remixes, {remixes})
    with pytest.raises(HTTPException) as gone:
        get_release_group(str(uuid.uuid4()))
    assert gone.value.status_code == 404
