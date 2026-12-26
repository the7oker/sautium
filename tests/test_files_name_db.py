"""The name an album has in its files, where the page calls it otherwise
(ALBUM-WORD-1, B-666): album_identity.files_name, and `files_name` of
routers/albums.get_album.

Sautium calls an album by MusicBrainz's name and leaves the tags alone. The
page says the tags' name only where a person would take the two for different
ones, of the files it lists: another copy picked, its own name.

The endpoint on a real PostgreSQL, the module's scratch database."""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("mutagen.flac")

from album_identity import LOOSE_NAME, files_name, same_name  # noqa: E402
from tests.test_disc_names_db import (  # noqa: E402,F401
    BAND, _disc, _import, cur, library, pytestmark, shelf, template)


# ---------------------------------------------------------------------------
# Two names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,tag", [
    ("Harbour", "HARBOUR"), ("Night–Boat", "Night Boat"), ("Équinoxe", "Equinoxe"), ("Don’t Go", "Don't Go!"),
    ("Harbour", "Harbour (Remastered 2011)"), ("Harbour", "Harbour [2011, Japan, 24-96]"), ("Harbour", "Harbour EP"),
    ("Harbour", "Harbour - Original Motion Picture Soundtrack"), ("Picture Album", "Picture Album (Remastered 2017)"),
    ("Harbour", "Harbour (CD1)"), ("Harbour", "Harbour CD2 The Concert"), ("Harbour (Live)", "Harbour"),
    ("Harbour: The Lost Sessions", "Harbour"), ("Harbour / Tides", "Tides / Harbour"),
    ("Harbour", "Aurora - Harbour"), ("The Best of Aurora", "Best Of"), ("Salt & Paper", "Salt and Paper"),
    ("Harbour, Volume 2", "Harbour Vol.2"), ("Harbour III", "Harbour 3"), ("Harbour Two", "Harbour II"),
    ("Harbour 3: The Ferry", "Harbour, Volume 3"), ("Tomorrow Already", "Tommorow Already"),
    ("1984", "1984 (Deluxe Edition)")])
def test_a_person_takes_them_for_one(title, tag):
    assert same_name(title, tag, [BAND]) and same_name(tag, title, [BAND])
    assert files_name([tag] * 9, title, [BAND]) is None


@pytest.mark.parametrize("title,tag", [
    ("Harbour", "The Legendary Harbour"), ("Aurora", "The Legendary Aurora"), ("Aurora II", "Lanterns"),
    ("Aurora", "The Blue Album"), ("Трава біля дому", "Trava bilya domu"), ("The Concerts in Rome", "I concerti a Roma"),
    ("Harbour, Volume 1", "Harbour"), ("Harbour, Volume 1", "Harbour Vol. 2"), ("Harbour II", "Harbour 3"),
    ("2013", "2014"), ("The Harbour Sessions", "Harbour Recordings")])
def test_a_person_takes_them_for_two(title, tag):
    assert not same_name(title, tag, [BAND]) and not same_name(tag, title, [BAND])
    assert files_name([tag] * 9, title, [BAND]) == tag


@pytest.mark.parametrize("tags,name", [
    (["Lanterns (CD1)"] * 2 + ["Lanterns (CD2)"], "Lanterns"),          # the discs of one name
    (["LANTERNS", "Lanterns", "Lanterns"], "Lanterns"),                 # one name, spelt two ways
    (["Lanterns"] * 9 + ["harbour"], None),                             # one of them is called as the page is
    (["Lanterns"] * 9 + ["Slow Ferry"], None),                          # they agree on none
    (["CD1", "CD2"], None), (["Disc 1"], None), (["Unknown Album"], None), ([], None)])
def test_the_one_name_of_many_files(tags, name):
    assert files_name(tags, "Harbour", [BAND]) == name == files_name(tags[::-1], "Harbour", [BAND])


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

GROUP = str(uuid.uuid4())


def _renamed(cur, title, *folders):
    """The canon's work: the copies in these folders are one album, and it is
    called `title`. Returns (its id, {folder: its copy})."""
    cur.execute("SELECT id, album_id::text, directory_path FROM album_variants")
    copies = {path.rsplit("/", 1)[-1]: (copy, album) for copy, album, path in cur.fetchall()}
    album = copies[folders[0]][1]
    cur.execute("UPDATE album_variants SET album_id = %s WHERE id = ANY(%s)", (album, [copies[f][0] for f in folders]))
    cur.execute("UPDATE albums SET title = %s, musicbrainz_id = %s WHERE id = %s", (title, GROUP, album))
    return album, {f: copies[f][0] for f in folders}


def _page(album, copy=None):
    from routers.albums import get_album
    return get_album(album, variant_id=copy)


def test_the_page_says_the_name_the_files_have(cur, shelf):
    _import(_disc(shelf, 1, "The Legendary Harbour", "a"))
    album, _ = _renamed(cur, "Harbour", "a")
    page = _page(album)
    assert (page["title"], page["files_name"], page["release_group"]) == ("Harbour", "The Legendary Harbour", GROUP)


def test_the_name_is_the_shown_copys(cur, shelf):
    """The tracklist is of the better copy until the other is picked, and so
    is the name; its own title says nothing."""
    songs = ("One", "Two")
    better = _disc(shelf, 1, "Live at the Pier", "better", songs)
    for _folder, f in better:
        f.update(sample_rate=96000, bit_depth=24)
    _import(better, _disc(shelf, 1, "Harbour", "plain", songs))
    album, copy = _renamed(cur, "Harbour", "better", "plain")
    assert len(_page(album)["tracks"]) == 2
    assert [_page(album, c)["files_name"] for c in (None, copy["better"], copy["plain"])] == [
        "Live at the Pier", "Live at the Pier", None]


def test_a_disc_named_its_own_way_is_named_by_its_header_alone(cur, shelf):
    _import(_disc(shelf, 1, "Sunrise", "CD1"), _disc(shelf, 2, "Sunset", "CD2"))
    album, _ = _renamed(cur, "Harbour", "CD1", "CD2")
    page = _page(album)
    assert page["files_name"] is None and page["disc_names"] == {1: "Sunrise", 2: "Sunset"}


def test_two_discs_of_one_name_say_it_once(cur, shelf):
    _import(_disc(shelf, 1, "Lanterns (CD1)", "CD1"), _disc(shelf, 2, "Lanterns (CD2)", "CD2"))
    album, _ = _renamed(cur, "Harbour", "CD1", "CD2")
    page = _page(album)
    assert page["files_name"] == "Lanterns" and page["disc_names"] == {}


def test_an_album_with_no_name_of_its_own_says_none(cur, shelf):
    """Files with no album tag, and an artist's loose tracks."""
    _import(_disc(shelf, 1, None, "Lanterns"), [
        (folder, {**f, "track_number": None}) for folder, f in _disc(shelf, 1, None, BAND, ("Three",))])
    album, _ = _renamed(cur, "Harbour", "Lanterns")
    assert _page(album)["files_name"] is None
    cur.execute("SELECT id::text FROM albums WHERE title = %s", (LOOSE_NAME,))
    page = _page(cur.fetchone()[0])
    assert page["loose_artist_id"] and page["files_name"] is None
