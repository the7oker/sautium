"""PHOTO-FREE-2 (B-560): what an artist wears in his round place, on a real
database — a photo the owner set, a picture in his own folders, one from
Wikimedia Commons, the sleeve of his best-known own album.

The folders' rule (backend/folder_pictures.py) on real files in a temporary
library; Commons' list (backend/commons.py) from a file of its format, and
Wikimedia behind httpx's mock transport — nothing here reaches the network;
the one order (artist_photo_choices), the owner's say, the route and its one
worker (routers/covers.py), the credits; and db_migrate's photo_free_v1."""

import asyncio
import gzip
import io
import logging
import os
import random
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

pytest.importorskip("psycopg2")
import httpx  # noqa: E402
from PIL import Image  # noqa: E402

import artist_photo  # noqa: E402
import commons  # noqa: E402
import folder_pictures  # noqa: E402
from database import get_db_context  # noqa: E402
from desktop import commons_list  # noqa: E402
from tests.mb_fakes import Library, Slice, mbid, slice_fed  # noqa: E402

FR = "c2cd5413-40cd-4840-b1ad-5b762acfb085"     # Space, the French disco group
LV = "63134699-ca51-464b-816d-3f32efd4a093"     # Space, the Liverpool band
VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"


def picture(seed, size=(320, 320), fmt="JPEG", quality=92, **save) -> bytes:
    """A picture of its own look: sixteen blocks a side, by the seed."""
    rnd = random.Random(str(seed))
    img = Image.frombytes("RGB", (16, 16), bytes(rnd.getrandbits(8) for _ in range(16 * 16 * 3)))
    out = io.BytesIO()
    img.resize(size, Image.BICUBIC).save(out, fmt, quality=quality, **save)
    return out.getvalue()


@pytest.fixture
def node(scratch_dsn, monkeypatch, tmp_path):
    from config import settings
    from routers import covers as covers_route
    from routers import settings as settings_router
    import psycopg2.extensions

    class Cursor(psycopg2.extensions.cursor):
        """A cursor the test hangs its helpers on."""
    conn, pool, engine = slice_fed(scratch_dsn, monkeypatch)
    cur = conn.cursor(cursor_factory=Cursor)
    cur.execute("TRUNCATE listening_history, artist_photos, artist_photo_refusals, library_pictures, "
                "commons_pictures, commons_licences CASCADE")
    cur.execute("DELETE FROM covers WHERE id <> '00000000-0000-0000-0000-000000000000'")
    cur.execute("DELETE FROM user_settings WHERE key = 'commons.list'")
    cur.root = tmp_path / "music"
    cur.root.mkdir()
    cur.execute("DELETE FROM library_folders")
    cur.execute("INSERT INTO library_folders (path) VALUES (%s)", (str(cur.root),))
    monkeypatch.setattr(settings, "music_library_path", str(cur.root))
    monkeypatch.setattr(settings, "music_host_path", str(cur.root))
    monkeypatch.setattr(covers_route, "_PHOTO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    monkeypatch.setattr(covers_route, "_photo_worker", None)
    monkeypatch.setattr(covers_route, "_photos_stopped", False)
    monkeypatch.setattr(commons, "_broken", {})
    monkeypatch.setattr(commons, "_served_at", float("-inf"))
    cur.words = []
    monkeypatch.setattr(settings_router, "tell_photos", cur.words.append)
    cur.slice = Slice(cur)
    yield cur
    conn.close()
    pool.closeall()
    engine.dispose()


def _lib(cur, name, *albums, mbids=()):
    """An owned artist, his albums' files under <root>/<folder>."""
    lib = Library(cur, name)
    for folder, title in albums:
        lib.album(title, [(f"{title} {n}", 200) for n in (1, 2)], directory=str(cur.root / folder))
    for m in mbids:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (m, lib.id))
    return lib


def _album_beside(cur, lib, folder, title):
    """An album of his whose tracks lie in `folder` beside another's."""
    lib.album(title, [(f"{title} {n}", 200) for n in (1, 2)], directory=str(cur.root / folder / title))
    cur.execute("UPDATE media_files SET file_path = %s || id || '.flac' WHERE file_path LIKE %s",
                (f"{cur.root / folder}/", f"{cur.root / folder / title}/%"))


def _put(cur, name, data=None):
    path = cur.root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(picture(name) if data is None else data)
    return path


def _walk(cur, *scopes, unread=()):
    """The scan's hand-in and what its end derives, over the folder as it is."""
    from scanner import LibraryScanner
    met, gone = {}, []
    s = LibraryScanner(str(cur.root))
    scopes = list(scopes) or [(str(cur.root), True)]
    s.find_audio_files(scopes=scopes, pictures=met, gone=gone)
    with get_db_context() as db:
        stats = folder_pictures.saw(db, met, scopes, unread, whole=[str(cur.root)])
    artist_photo.recheck()
    return stats


def _file_of(cur, artist_id):
    """The names of the pictures his folders give him, best first."""
    cur.execute("SELECT path FROM artist_photos WHERE artist_id = %s AND source = 'folder' ORDER BY place", (artist_id,))
    return [r[0].rsplit("/", 1)[1] for r in cur.fetchall()]


class _Request:
    def __init__(self, **headers):
        self.headers = {k.replace("_", "-"): v for k, v in headers.items()}


async def _worked():
    from routers import covers as covers_route
    while covers_route._photo_worker is not None and not covers_route._photo_worker.done():
        await covers_route._photo_worker


def _view(artist_id, shown="tile", **headers):
    """A page shows him; what the node had to bring is brought; the answer then."""
    from routers import covers as covers_route

    async def go():
        if (await covers_route.get_artist_photo(_Request(), artist_id, shown=shown)).status_code == 404:
            await covers_route.want_photos([(artist_id, shown == "page")])
        await _worked()
        return await covers_route.get_artist_photo(_Request(**headers), artist_id, shown=shown)
    return asyncio.run(go())


def _worn(artist_id):
    with get_db_context() as db:
        return artist_photo.described(db, artist_id)


# ── the folders' rule ────────────────────────────────────────────────────────

@pytest.mark.parametrize("albums,file", [
    ([("Kitaro/Silk Road", "Silk Road")], "Kitaro/Kitaro.jpg"),
    ([("New Age/Japan/K/1980 - Silk Road", "Silk Road")], "New Age/Kitaro.png"),        # a genre's folder
    ([("Silk Road [FLAC]", "Silk Road")], "kitaro.JPEG"),                               # the library's own
    ([("x/a", "Silk Road"), ("x/b", "Ki")], "x/KITARO.webp"),
])
def test_a_picture_named_as_an_artist_is_his_in_any_layout(node, albums, file):
    lib = _lib(node, "Kitaro", *albums)
    _put(node, file)
    _put(node, "elsewhere/Kitaro.jpg")          # no file of his there or below
    _walk(node)
    assert _file_of(node, lib.id) == [file.rsplit("/", 1)[-1]]


def test_an_alias_and_every_script_and_unicode_form_name_him(node):
    """MusicBrainz's alias, our Latin spelling, a name written with combining
    marks by the disk (macOS) and with whole letters by the tag."""
    m = mbid()
    kitaro = _lib(node, "喜多郎", ("K/Silk Road", "Silk Road"), mbids=[m])
    node.slice.artist(m, "喜多郎", aliases=("Kitaro",))
    tsoi = _lib(node, "Цой", ("T/Album", "Album"))
    node.execute("UPDATE artists SET name_latin = 'Tsoy' WHERE id = %s", (tsoi.id,))
    bjork = _lib(node, "Björk", ("B/Post", "Post"))
    kino = _lib(node, "Кино", ("Kino/Ночь", "Ночь"))
    _put(node, "K/Kitaro.jpg")
    _put(node, "T/../Tsoy.jpg")
    _put(node, unicodedata.normalize("NFD", "Björk.jpg"))
    _put(node, unicodedata.normalize("NFD", "Kino/../Кино.jpg"))
    _walk(node)
    assert [len(_file_of(node, a.id)) for a in (kitaro, tsoi, bjork, kino)] == [1, 1, 1, 1]


def _duo(cur, folder="Jazz/Duo"):
    """An album of two primary artists, a third featured on a track."""
    ella, louis, oscar = (_lib(cur, n) for n in ("Ella Fitzgerald", "Louis Armstrong", "Oscar Peterson"))
    ella.album("Ella and Louis", [("Moonlight", 200), ("April", 210)], directory=str(cur.root / folder))
    cur.execute("INSERT INTO track_artists SELECT track_id, %s, 'primary' FROM track_artists WHERE artist_id = %s",
                (louis.id, ella.id))
    cur.execute("INSERT INTO track_artists SELECT track_id, %s, 'featured' FROM track_artists WHERE artist_id = %s LIMIT 1",
                (oscar.id, ella.id))
    return ella, louis, oscar


def test_an_album_of_several_artists_gives_each_the_picture_of_his_name(node):
    ella, louis, oscar = _duo(node)
    for name in ("Ella Fitzgerald.jpg", "Louis Armstrong.jpg", "Oscar Peterson.jpg", "Duo.jpg"):
        _put(node, f"Jazz/{name}")
    _put(node, "Jazz/artist.jpg")               # whose? nobody's
    _walk(node)
    assert _file_of(node, ella.id) == ["Ella Fitzgerald.jpg"]
    assert _file_of(node, louis.id) == ["Louis Armstrong.jpg"]
    assert _file_of(node, oscar.id) == ["Oscar Peterson.jpg"]


def test_a_composer_s_picture_is_his_by_his_credits(node):
    band = _lib(node, "The English Concert", ("Classical/Concertos", "Concertos"))
    vivaldi = _lib(node, "Antonio Vivaldi")
    node.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                 "SELECT track_id, 'composer', %s, 'tag', 1 FROM track_artists WHERE artist_id = %s",
                 (vivaldi.id, band.id))
    _put(node, "Classical/Antonio Vivaldi.jpg")
    _put(node, "Classical/artist.jpg")          # the one primary artist's, not the composer's
    _walk(node)
    assert _file_of(node, vivaldi.id) == ["Antonio Vivaldi.jpg"]
    assert _file_of(node, band.id) == ["artist.jpg"]


def test_artist_jpg_is_the_one_primary_artist_s_and_nobody_s_under_two(node):
    sade = _lib(node, "Sade", ("Sade/Promise", "Promise"), ("Sade/Diamond Life", "Diamond Life"))
    abba = _lib(node, "ABBA", ("ABBA/Arrival", "Arrival"))
    _put(node, "Sade/Artist.JPG")
    _put(node, "ABBA/Arrival/artist.png")       # in the album's folder, as other players read it too
    _put(node, "artist.jpg")                    # above both
    _walk(node)
    assert _file_of(node, sade.id) == ["Artist.JPG"]
    assert _file_of(node, abba.id) == ["artist.png"]


def test_a_self_titled_album_s_sleeve_is_no_photo(node):
    """Beside the tracks of a real album with no music below, never; above
    its discs the picture itself tells: the sleeve's image is a sleeve, made
    smaller and saved again too, and any other is a photo."""
    yello = _lib(node, "Yello", ("Yello", "Yello"))
    _put(node, "Yello/Yello.jpg")
    _walk(node)
    assert _file_of(node, yello.id) == []

    clark = _lib(node, "Clark", ("Clark/CD1", "Clark"), ("Clark/CD2", "Clark 2"))
    _put(node, "Clark/CD1/cover.jpg", picture("sleeve", (600, 600)))
    _put(node, "Clark/Clark.jpg", picture("sleeve", (300, 300), quality=60))
    _walk(node)
    assert _file_of(node, clark.id) == ["Clark.jpg"]        # by the names alone they cannot be told apart
    node.execute("SELECT id FROM media_files WHERE file_path LIKE '%%/Clark/CD1/%%' ORDER BY id LIMIT 1")
    file_id = node.fetchone()[0]
    _touch_files(node)
    from covers import SENTINEL_COVER_ID, look_on_disk
    assert look_on_disk(get_db_context, file_id)[file_id] != SENTINEL_COVER_ID
    assert _view(clark.id).status_code == 404
    _put(node, "Clark/Clark.jpg", picture("his face"))
    _walk(node)
    assert _view(clark.id).status_code == 200


def _touch_files(cur):
    """The library's files on the disk: empty, for a reader that looks beside them."""
    cur.execute("SELECT file_path FROM media_files")
    for (p,) in cur.fetchall():
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        Path(p).touch()


def test_in_a_flat_folder_of_several_albums_his_picture_counts(node):
    """Five of her albums in one folder: the picture is no one album's sleeve.
    An album's editions and discs are one album, whatever says so — the title
    or MusicBrainz's group — and one album's folder keeps the check."""
    sade = _lib(node, "Sade")

    def flat(folder, *titles):
        for t in titles:
            _album_beside(node, sade, folder, t)
        _put(node, f"{folder}/Sade.jpg")
    flat("one", "Promise")
    flat("editions", "Diamond Life", "Diamond Life (Deluxe Edition)", "Diamond Life (Disc 2)")
    flat("group", "Night Songs", "By Another Title")
    node.execute("UPDATE albums SET musicbrainz_id = %s WHERE title IN ('Night Songs', 'By Another Title')", (mbid(),))
    _walk(node)
    assert _file_of(node, sade.id) == []
    flat("five", "Promise", "Stronger Than Pride", "Love Deluxe", "Lovers Rock", "Soldier of Love")
    _walk(node)
    node.execute("SELECT path FROM artist_photos WHERE artist_id = %s", (sade.id,))
    assert [r[0] for r in node.fetchall()] == [str(node.root / "five/Sade.jpg")]


def test_beside_an_artist_s_loose_tracks_his_picture_counts(node):
    lib = _lib(node, "Aero Chord", ("Aero Chord", "Aero Chord"))
    node.execute("UPDATE albums SET loose = TRUE")
    _put(node, "Aero Chord/Aero Chord.jpg")
    _walk(node)
    assert _file_of(node, lib.id) == ["Aero Chord.jpg"]


def test_an_album_s_sleeve_by_its_name_is_nobody_s_photo(node):
    for name in ("Cover", "Folder", "Front"):
        lib = _lib(node, name, (f"{name}/LP {name}", f"LP {name}"))
        _put(node, f"{name}/{name}.jpg")
        _walk(node)
        assert _file_of(node, lib.id) == [], name


def test_an_alias_two_artists_of_the_folder_share_names_neither(node):
    a, b = _lib(node, "One", ("X/A", "A")), _lib(node, "Two", ("X/B", "B"))
    c = _lib(node, "Three", ("Y/C", "C"))
    node.execute("UPDATE artists SET name_latin = 'Shared' WHERE id IN (%s, %s, %s)", (a.id, b.id, c.id))
    _put(node, "X/Shared.jpg")
    _put(node, "Y/Shared.jpg")
    _walk(node)
    assert (_file_of(node, a.id), _file_of(node, b.id), _file_of(node, c.id)) == ([], [], ["Shared.jpg"])


def test_of_several_pictures_the_exact_name_first_then_the_larger_file(node):
    lib = _lib(node, "Sade", ("S/Sade/Promise", "Promise"))
    node.execute("UPDATE artists SET name_latin = 'Sadé Adu' WHERE id = %s", (lib.id,))
    _put(node, "S/Sade/artist.jpg", picture("c", (900, 900)))
    _put(node, "S/Sade Adu.jpg", picture("d", (800, 800)))
    _put(node, "S/Sade.jpg", picture("a", (200, 200)))
    _put(node, "S/Sade/sade.png", picture("b", (400, 400), "PNG"))
    _walk(node)
    assert _file_of(node, lib.id) == ["sade.png", "Sade.jpg", "Sade Adu.jpg", "artist.jpg"]


def test_a_picture_added_changed_or_removed_is_followed_at_the_next_walk(node):
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    path = _put(node, "Sade/Sade.jpg")
    assert _walk(node) == {"seen": 1, "changed": 1, "gone": 0, "covers": 0}
    assert node.words == [{lib.id: node.words[0][lib.id]}] and node.words[0][lib.id]    # the pages are told
    first = _view(lib.id)
    assert first.status_code == 200
    assert _walk(node) == {"seen": 1, "changed": 0, "gone": 0, "covers": 0}      # nothing read, nothing told
    assert len(node.words) == 2                                     # the walk's word and the picture's

    path.write_bytes(picture("another"))
    os.utime(path, ns=(1, 1))
    assert _walk(node)["changed"] == 1
    assert _view(lib.id).body != first.body
    node.execute("SELECT count(*) FROM covers WHERE bytes > 0")
    assert node.fetchone()[0] == 1                                  # the bytes of before went

    path.unlink()
    assert _walk(node, (str(node.root / "Sade"), False))["gone"] == 1
    assert _view(lib.id).status_code == 404 and node.words[-1] == {lib.id: None}
    node.execute("SELECT count(*) FROM covers WHERE bytes > 0")
    assert node.fetchone()[0] == 0


def test_derivations_on_two_threads_and_a_walk_between_them_take_turns(node, monkeypatch, caplog):
    """A scan's end and the canon's each derive on a thread of their own, and a
    walk hands in pictures meanwhile: whoever comes second reads what the first
    wrote, and none fails."""
    libs = [_lib(node, f"Artist {n}", (f"{n}/A{n}", f"A{n}")) for n in range(4)]
    real = folder_pictures.matches
    monkeypatch.setattr(folder_pictures, "matches", lambda *a: (real(*a), time.sleep(0.15))[0])
    met = {str(node.root / f"{n}/Artist {n}.jpg"): folder_pictures.Seen(1, 1) for n in range(4)}

    def walk(seen):
        with get_db_context() as db:
            folder_pictures.saw(db, seen, [(str(node.root), True)], (), whole=[str(node.root)])
    walk(met)
    with caplog.at_level(logging.INFO, logger="artist_photo"):
        threads = [threading.Thread(target=artist_photo.recheck) for _ in range(3)]
        threads.insert(2, threading.Thread(target=walk, args=({p: s for p, s in met.items() if "/3/" not in p},)))
        for t in threads:
            t.start()
            time.sleep(0.03)
        for t in threads:
            t.join(20)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [len(_file_of(node, lib.id)) for lib in libs] == [1, 1, 1, 0]


def test_a_folder_the_walk_could_not_read_says_nothing_of_its_pictures(node):
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    path = _put(node, "Sade/Sade.jpg")
    _walk(node)
    path.unlink()
    assert _walk(node, unread=[str(node.root / "Sade")])["gone"] == 0
    assert _file_of(node, lib.id) == ["Sade.jpg"]


def test_a_picture_before_its_artist_s_files_is_his_once_they_are_here(node):
    """No walk again: the library's word derives it from what the walk met."""
    _put(node, "Sade/Sade.jpg")
    _walk(node)
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    assert artist_photo.recheck() == 1 and _file_of(node, lib.id) == ["Sade.jpg"]
    node.execute("DELETE FROM media_files")
    assert artist_photo.recheck() == 1 and _file_of(node, lib.id) == []


def test_a_file_that_is_no_picture_is_not_read_twice(node, caplog):
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    path = _put(node, "Sade/Sade.jpg", b"not a picture")
    _put(node, "Sade/artist.jpg")
    _walk(node)
    with caplog.at_level(logging.INFO, logger="artist_photo"):
        assert _view(lib.id).status_code == 200             # the next one he has
        assert _view(lib.id).status_code == 200
    assert [r.getMessage() for r in caplog.records] == [f"artist photo: {path} is no picture this node reads"]


# ── the walk itself ──────────────────────────────────────────────────────────

def test_the_walk_meets_pictures_and_opens_none(node):
    from scanner import LibraryScanner
    for name in ("A/A.jpg", "A/cover.jpg", "A/Front.png", "A/._A.jpg", "A/notes.txt", "A/b.webp", "A/c.gif"):
        _put(node, name)
    met = {}
    audio, cues, unread = LibraryScanner(str(node.root)).find_audio_files(pictures=met)
    assert (audio, cues, unread) == ([], [], [])
    assert {Path(p).name for p in met} == {"A.jpg", "b.webp", "cover.jpg", "Front.png"}
    assert met[str(node.root / "A/A.jpg")].bytes == (node.root / "A/A.jpg").stat().st_size


def test_a_library_no_walk_has_handed_its_pictures_in_owes_one(node):
    from scanner import TAGS_READ_REV, reread_due
    node.execute("UPDATE library_folders SET tags_read_rev = %s", (TAGS_READ_REV,))
    assert reread_due(str(node.root))           # the update's first start
    _walk(node)
    assert not reread_due(str(node.root))


# ── Commons ──────────────────────────────────────────────────────────────────

BY = ("CC BY 2.0", "https://creativecommons.org/licenses/by/2.0/")
PD = ("public domain", "")


def _list_file(tmp_path, rows, name="list.tsv.gz"):
    """A list as the builder writes it: (mbid, file, licence, credit, title)."""
    licences = list(dict.fromkeys(r[2] for r in rows))
    text = f"{commons_list.MAGIC}\t{commons_list.FORMAT}\t2026-12-22\t{len(licences)}\t{len(rows)}\n"
    text += "".join(f"L\t{n}\t{lic[0]}\t{lic[1]}\n" for n, lic in enumerate(licences, 1))
    text += "".join(f"P\t{m}\t{f}\t{licences.index(lic) + 1}\t{c}\t{t}\n" for m, f, lic, c, t in rows)
    path = tmp_path / name
    path.write_bytes(gzip.compress(text.encode()))
    return path


class Wikimedia:
    """Wikimedia's image host behind httpx: `answers` file → (status, headers)."""

    def __init__(self, monkeypatch):
        self.asked, self.agents, self.answers = [], set(), {}
        real = httpx.Client
        monkeypatch.setattr(commons.httpx, "Client",
                            lambda **kw: real(transport=httpx.MockTransport(self), headers=kw.get("headers"),
                                              follow_redirects=kw.get("follow_redirects", False)))

    def __call__(self, request):
        assert request.url.host == "upload.wikimedia.org"
        name = request.url.path.rsplit("/", 1)[1].split("px-", 1)[1]
        self.asked.append(name)
        self.agents.add(request.headers["user-agent"])
        said = self.answers.get(name, 200)
        if isinstance(said, Exception):
            raise said
        status, headers = said if isinstance(said, tuple) else (said, {})
        body = picture(name) if status == 200 else b""
        return httpx.Response(status, content=body, headers={"content-type": "image/jpeg", **headers})


@pytest.fixture
def wikimedia(node, monkeypatch):
    return Wikimedia(monkeypatch)


def _load(tmp_path, *rows):
    return commons.load_list(_list_file(tmp_path, rows), "sha")


def test_a_picture_from_commons_comes_once_with_its_credit(node, wikimedia, tmp_path):
    m = mbid()
    lib = _lib(node, "Chris Rea", ("CR/Road", "Road"), mbids=[m])
    assert _load(tmp_path, (m, "Chris Rea 2010.jpg", BY, "Dave Walker", "")) == {
        "pictures": 1, "licences": 1, "taken_back": 0}
    answer = _view(lib.id)
    assert (answer.status_code, answer.media_type) == (200, "image/webp")
    assert answer.headers["cache-control"] == "private, no-cache"
    assert _view(lib.id, if_none_match=answer.headers["etag"]).status_code == 304
    assert wikimedia.asked == ["Chris_Rea_2010.jpg"]                # once; the node keeps it
    assert wikimedia.agents == {"Sautium/1.0 ( https://sautium.net )"}
    said = _worn(lib.id)
    assert node.words == [{lib.id: said["picture"]}]
    assert said == {"source": "commons", "picture": said["picture"], "can_refuse": True, "can_revert": False,
                    "credit": {"by": "Dave Walker", "licence": BY[0], "licence_url": BY[1], "title": "Chris Rea 2010",
                               "page": "https://commons.wikimedia.org/wiki/File:Chris_Rea_2010.jpg", "cropped": True}}


def test_no_picture_from_commons_can_be_kept_without_its_credit(node, wikimedia, tmp_path):
    """The reference is the database's own; and a list that no longer names
    the file takes the picture and its bytes back."""
    import psycopg2.errors
    m = mbid()
    lib = _lib(node, "Chris Rea", ("CR/Road", "Road"), mbids=[m])
    _load(tmp_path, (m, "A.jpg", BY, "Dave Walker", ""))
    _view(lib.id)
    node.execute("SELECT cover_id::text FROM artist_photos")
    cover = node.fetchone()[0]
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        node.execute("UPDATE artist_photos SET file = 'B.jpg'")
    assert _load(tmp_path, (m, "B.jpg", PD, "", ""))["taken_back"] == 1
    node.execute("SELECT count(*) FROM artist_photos")
    assert node.fetchone()[0] == 0
    node.execute("SELECT count(*) FROM covers WHERE id = %s", (cover,))
    assert node.fetchone()[0] == 0
    node.execute("SELECT name, url FROM commons_licences")
    assert node.fetchall() == [("public domain", None)]
    assert _view(lib.id).status_code == 200                         # the new one comes
    credit = _worn(lib.id)["credit"]
    assert (credit["by"], credit["licence"], credit["cropped"]) == (None, "public domain", False)


def test_a_list_not_whole_is_not_taken(node, tmp_path):
    m = mbid()
    _load(tmp_path, (m, "A.jpg", BY, "X", ""))
    broken = {
        "a credit missing": (m, "B.jpg", BY, "", ""), "a name that is a path": (m, "../B.jpg", BY, "X", ""),
        "no MBID": ("nobody", "B.jpg", BY, "X", ""), "a drawing": (m, "B.svg", BY, "X", ""),
        "another licence's text": (m, "B.jpg", ("CC BY 2.0", "https://evil.example/by/"), "X", "")}
    for why, row in broken.items():
        with pytest.raises(ValueError):
            _load(tmp_path, row)
        node.execute("SELECT file FROM commons_pictures")
        assert node.fetchall() == [("A.jpg",)], why
    path = _list_file(tmp_path, [(m, "B.jpg", BY, "X", "")])
    path.write_bytes(gzip.compress(gzip.decompress(path.read_bytes()).replace(b"\t1\n", b"\t2\n", 1)))
    with pytest.raises(ValueError):
        commons.load_list(path, "sha")          # it says two and holds one
    node.execute("SELECT file FROM commons_pictures")
    assert node.fetchall() == [("A.jpg",)]


def test_the_pinned_list_is_fetched_once_and_held_to_its_digest(node, monkeypatch, tmp_path):
    import hashlib
    path = _list_file(tmp_path, [(mbid(), "A.jpg", BY, "X", "")])
    body = path.read_bytes()
    served = {"body": body, "n": 0}
    real = httpx.Client

    def serve(request):
        served["n"] += 1
        return httpx.Response(200, content=served["body"])
    monkeypatch.setattr(commons.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(serve)))
    monkeypatch.setattr(commons, "_list_failed_at", None)
    pin = {"built": "2026-12-22", "url": "https://example.invalid/l", "size": len(body),
           "sha256": hashlib.sha256(body).hexdigest()}
    monkeypatch.setattr(commons, "pin", lambda: pin)
    served["body"] = body[:-1] + b"x"
    assert commons.ensure_list() is False and commons.held() is None
    served["body"] = body + b"x"
    assert commons.ensure_list() is False and commons.held() is None
    served["body"] = body
    assert commons.ensure_list() is True and commons.held() == pin["sha256"]
    assert commons.ensure_list() is True and served["n"] == 3       # held: not asked again
    assert node.words == [{}]                                       # the pages ask for what they miss


def test_what_wikimedia_refuses_waits_and_what_it_has_not_is_not_asked_again(node, wikimedia, tmp_path):
    import api_cooldown
    ms = [mbid() for _ in range(4)]
    libs = [_lib(node, f"Artist {n}", (f"{n}/A{n}", f"A{n}"), mbids=[m]) for n, m in enumerate(ms)]
    _load(tmp_path, *[(m, f"{n}.jpg", BY, "X", "") for n, m in enumerate(ms)])
    wikimedia.answers = {"0.jpg": 404, "1.jpg": (429, {"retry-after": "7200"})}
    assert _view(libs[0].id).status_code == 404 and _view(libs[0].id).status_code == 404
    assert wikimedia.asked == ["0.jpg"]
    assert _view(libs[1].id).status_code == 404
    left = (api_cooldown.cooling_down("wikimedia") - api_cooldown._now()).total_seconds()
    assert 7100 < left <= 7200                                      # the wait it named
    _view(libs[2].id)
    assert wikimedia.asked == ["0.jpg", "1.jpg"]                    # nothing meanwhile
    api_cooldown.clear("wikimedia")
    wikimedia.answers = {"1.jpg": 200, "2.jpg": httpx.ConnectError("no network")}
    assert _view(libs[1].id).status_code == 200
    assert _view(libs[2].id).status_code == 404
    assert api_cooldown.status("wikimedia").strikes == 0            # never reached: no refusal


def test_an_outage_gives_up_no_file_and_a_file_it_cannot_serve_is_given_up(node, wikimedia, tmp_path):
    import api_cooldown
    ms = {n: mbid() for n in "abcd"}
    libs = {n: _lib(node, f"Artist {n}", (f"{n}/A{n}", f"A{n}"), mbids=[m]) for n, m in ms.items()}
    _load(tmp_path, *[(m, f"{n}.jpg", BY, "X", "") for n, m in ms.items()])

    def shown(n):
        api_cooldown.clear("wikimedia")                             # its window has passed
        return _view(libs[n].id).status_code
    wikimedia.answers = {"a.jpg": 503, "b.jpg": 503}
    for _ in range(3):                                              # an outage of three windows
        assert (shown("a"), shown("b")) == (404, 404)
    node.execute("SELECT count(*) FROM commons_pictures WHERE gone")
    assert node.fetchone()[0] == 0
    wikimedia.answers = {"b.jpg": 503}                              # over, but for one file
    assert shown("a") == 200
    assert (shown("b"), shown("b")) == (404, 404)
    node.execute("SELECT file FROM commons_pictures WHERE gone")
    assert node.fetchall() == [("b.jpg",)]
    # an answer about the file alone pauses nobody, a refusal of us does
    api_cooldown.clear("wikimedia")
    wikimedia.answers = {"c.jpg": 414, "d.jpg": 403}
    assert shown("c") == 404 and api_cooldown.cooling_down("wikimedia") is None
    assert shown("d") == 404 and api_cooldown.status("wikimedia").strikes == 1


def test_a_wait_is_read_as_a_number_or_a_date():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    assert commons._asked_wait("120") == 120
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert 3590 < commons._asked_wait(format_datetime(later, usegmt=True)) <= 3600
    assert [commons._asked_wait(s) for s in ("", "soon", "Tue, 22 Dec 2020 10:00:00 GMT")] == [0, 0, 0]


def test_while_music_plays_one_look_for_the_list_waits_and_no_more(monkeypatch):
    """A list that could not be had, and a page of artists without a photo:
    each asks for it again, and one thread is parked, not one a tile."""
    from desktop.p2p import load_meter
    play, looked = threading.Event(), []
    monkeypatch.setattr(load_meter.listening, "hold", lambda *a, **kw: play.wait(10))
    monkeypatch.setattr(commons, "ensure_list", lambda: looked.append(1) or False)
    monkeypatch.setattr(commons, "_loader", None)
    monkeypatch.setattr(commons, "_list_failed_at", float("-inf"))
    before = threading.active_count()
    for _ in range(30):
        commons.missed()
    assert threading.active_count() == before + 1 and looked == []
    play.set()
    commons._loader.join(10)
    assert looked == [1]


def _space(cur):
    """His Space: the French group's album on his shelf, both MBIDs on the one
    name's row, the Liverpool band's albums in the phantom layer alone."""
    s = cur.slice
    fr, lv = s.artist(FR, "Space"), s.artist(LV, "Space")
    fr_credit, lv_credit = s.credit((fr, "Space")), s.credit((lv, "Space"))
    lib = _lib(cur, "Space", ("Space/Magic Fly", "Magic Fly"), mbids=[FR, LV])
    cur.execute("UPDATE album_artists SET mbid = %s", (FR,))
    return lib, fr_credit, lv_credit


def test_on_a_row_of_namesakes_commons_gives_the_face_his_library_names(node, wikimedia, tmp_path):
    lib, _, _ = _space(node)
    _load(tmp_path, (FR, "French.jpg", BY, "X", ""), (LV, "Liverpool.jpg", BY, "Y", ""))
    assert _view(lib.id).status_code == 200 and wikimedia.asked == ["French.jpg"]
    with get_db_context() as db:
        assert artist_photo.photo_mbid(db, lib.id) == FR
    # the shelf names the other now: the face gives way at the library's word
    node.execute("UPDATE album_artists SET mbid = %s", (LV,))
    assert artist_photo.recheck() == 1 and node.words[-1] == {lib.id: None}
    assert _view(lib.id).status_code == 200 and wikimedia.asked == ["French.jpg", "Liverpool.jpg"]


def test_a_row_of_namesakes_with_nothing_of_his_wears_no_face_from_commons(node, wikimedia, tmp_path):
    lib, _, _ = _space(node)
    node.execute("DELETE FROM media_files")
    _load(tmp_path, (FR, "French.jpg", BY, "X", ""), (LV, "Liverpool.jpg", BY, "Y", ""))
    assert _view(lib.id).status_code == 404 and wikimedia.asked == []


# ── the order and the owner's say ────────────────────────────────────────────

def test_the_owner_s_photo_then_his_folders_then_commons(node, wikimedia, tmp_path):
    m = mbid()
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"), mbids=[m])
    _load(tmp_path, (m, "Sade.jpg", BY, "X", ""))
    assert _view(lib.id).status_code == 200 and _worn(lib.id)["source"] == "commons"
    _put(node, "Sade/Sade.jpg")
    _walk(node)
    _view(lib.id)
    folder = _worn(lib.id)
    assert (folder["source"], folder["credit"]) == ("folder", None)
    with get_db_context() as db:
        assert artist_photo.credits(db) == []           # not shown: not listed
        assert artist_photo.set_own(db, lib.id, picture("mine"))
    own = _worn(lib.id)
    assert (own["source"], own["can_refuse"], own["can_revert"]) == ("owner", False, True)

    with get_db_context() as db:
        assert not artist_photo.refuse(db, lib.id, own["picture"])
        artist_photo.automatic(db, lib.id)
    assert _worn(lib.id) == folder
    with get_db_context() as db:
        assert not artist_photo.refuse(db, lib.id, own["picture"])      # not what he wears: nothing refused
        assert artist_photo.refuse(db, lib.id, folder["picture"])
    now = _worn(lib.id)
    assert (now["source"], now["can_revert"]) == ("commons", True)
    with get_db_context() as db:
        assert [c["artist"] for c in artist_photo.credits(db)] == ["Sade"]
        assert artist_photo.refuse(db, lib.id, now["picture"])
    assert _view(lib.id).status_code == 404 and _worn(lib.id)["source"] is None
    assert wikimedia.asked == ["Sade.jpg"]              # refused is not asked for again

    # the refusal names the picture: the same file elsewhere stays refused,
    # another put in its place is worn
    (node.root / "Sade/Sade.jpg").rename(node.root / "Sade.jpg")
    _walk(node)
    assert _view(lib.id).status_code == 404
    _put(node, "Sade.jpg", picture("a better one"))
    _walk(node)
    assert _view(lib.id).status_code == 200
    with get_db_context() as db:
        artist_photo.automatic(db, lib.id)
    assert _worn(lib.id)["can_revert"] is False


def test_a_better_copy_of_the_same_picture_replaces_the_one_set_before(node):
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    with get_db_context() as db:
        small = artist_photo.set_own(db, lib.id, picture("me", (200, 200)))
        large = artist_photo.set_own(db, lib.id, picture("me", (800, 800)))
    node.execute("SELECT id::text, width FROM covers WHERE bytes > 0")
    assert small != large and node.fetchall() == [(large, 800)]


def test_an_artist_merged_into_another_takes_the_owner_s_word_along(node):
    """The canon folds two spellings into one row: the photo the owner set and
    what he refused are the kept row's."""
    from canon.identity import recanonicalize_artist
    old, kept = _lib(node, "Sade Adu"), _lib(node, "Sade", ("Sade/Promise", "Promise"))
    no = str(uuid.uuid4())
    node.execute("INSERT INTO artist_photo_refusals (artist_id, cover_id) VALUES (%s, %s)", (old.id, no))
    with get_db_context() as db:
        own = artist_photo.set_own(db, old.id, picture("me"))
        assert recanonicalize_artist(db, old.id, "Sade") == kept.id
    assert _worn(kept.id)["picture"] == own
    node.execute("SELECT artist_id::text, cover_id::text FROM artist_photo_refusals")
    assert node.fetchall() == [(kept.id, no)]


def test_the_tag_cleaning_s_own_merge_takes_the_owner_s_word_along(node):
    from canon.migrations import _clean_all_artist_names
    dirty, clean = _lib(node, "Sade/VARIOUS"), _lib(node, "Sade", ("Sade/Promise", "Promise"))
    assert dirty.id != clean.id
    with get_db_context() as db:
        own = artist_photo.set_own(db, dirty.id, picture("me"))
        assert _clean_all_artist_names(db)["merged"] == 1
    assert _worn(clean.id)["picture"] == own


@pytest.fixture
def client(node):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import artists
    app = FastAPI()
    app.include_router(artists.router)
    return TestClient(app)


def test_change_photo_keeps_the_picture_and_nothing_the_camera_wrote(node, client):
    """A phone's photo lies on its side with the place in it: the WebP kept
    stands upright and says nothing."""
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    exif = Image.Exif()
    exif[0x0112], exif[0x010F] = 6, "CameraMaker"       # turned a quarter; the maker
    exif.get_ifd(0x8825)[1] = "N"                       # GPS
    data = picture("me", (400, 200), exif=exif, comment=b"home address")
    r = client.post(f"/api/artists/{lib.id}/photo", content=data)
    assert r.status_code == 200 and r.json()["source"] == "owner"
    node.execute("SELECT data, width, height, source_path FROM covers WHERE id = %s", (r.json()["picture"],))
    kept, width, height, _ = node.fetchone()
    assert (width, height) == (200, 400)
    img = Image.open(io.BytesIO(bytes(kept)))
    assert img.format == "WEBP" and not dict(img.getexif()) and not {"exif", "xmp", "icc_profile"} & set(img.info)
    assert b"CameraMaker" not in bytes(kept) and b"home address" not in bytes(kept)
    assert node.words[-1] == {lib.id: r.json()["picture"]}

    again = client.post(f"/api/artists/{lib.id}/photo", content=picture("me too"))
    node.execute("SELECT id::text FROM covers WHERE bytes > 0")
    assert node.fetchall() == [(again.json()["picture"],)]      # the one of before is let go


def test_what_the_signature_check_admits_is_what_the_route_reads():
    """The body is read and bounded before the route runs (auth_hmac)."""
    import auth_hmac
    from routers import artists, profile
    assert auth_hmac.SIGNED_BODIES["cap"] >= max(artists._PHOTO_MAX_BYTES, profile._AVATAR_MAX_BYTES)
    js = (REPO / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
    assert "PHOTO_MAX_BYTES = 20 * 1024 * 1024;" in js and artists._PHOTO_MAX_BYTES == 20 * 1024 * 1024


def test_change_photo_refuses_what_is_no_picture_and_what_is_too_much(node, client, monkeypatch):
    from routers import artists
    lib = _lib(node, "Sade", ("Sade/Promise", "Promise"))
    url = f"/api/artists/{lib.id}/photo"
    bomb = io.BytesIO()
    Image.new("1", (10000, 10000)).save(bomb, "PNG")            # 100 MP in a few KB
    for data in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"%!PS-Adobe-3.0 EPSF-3.0", bomb.getvalue()):
        r = client.post(url, content=data)
        assert r.status_code == 422, data[:20]
        assert r.json()["detail"].startswith("This file is not a picture")
    monkeypatch.setattr(artists, "_PHOTO_MAX_BYTES", 1000)
    assert client.post(url, content=picture("x")).status_code == 413
    assert client.post(f"/api/artists/{uuid.uuid4()}/photo", content=picture("x")).status_code == 404
    node.execute("SELECT count(*) FROM artist_photos")
    assert node.fetchone()[0] == 0


def test_the_controls_and_the_credits_over_http(node, client, wikimedia, tmp_path):
    m = mbid()
    lib = _lib(node, "Chris Rea", ("CR/Road", "Road"), mbids=[m])
    _load(tmp_path, (m, "A.jpg", BY, "Dave Walker", "On stage"))
    _view(lib.id)
    url = f"/api/artists/{lib.id}/photo"
    now = client.get(url).json()
    assert client.get("/api/artists/picture-credits").json() == {"pictures": [
        {"artist_id": lib.id, "artist": "Chris Rea", **now["credit"]}]}
    assert now["credit"]["title"] == "On stage"
    refused = client.post(f"{url}/refuse", json={"picture": now["picture"]}).json()
    assert (refused["source"], refused["can_revert"]) == (None, True)
    assert client.get("/api/artists/picture-credits").json() == {"pictures": []}
    assert client.post(f"{url}/automatic").json() == now
    assert client.get(f"/api/artists/{uuid.uuid4()}/photo").status_code == 404


# ── the sleeve in his place ──────────────────────────────────────────────────

def _own(cur, lib):
    with get_db_context() as db:
        rows = artist_photo.own_albums(db, lib.id)
        titles = []
        for r in rows:
            cur.execute("SELECT al.title FROM albums al LEFT JOIN album_variants av ON av.album_id = al.id "
                        "LEFT JOIN media_files mf ON mf.album_variant_id = av.id "
                        "WHERE mf.id = %s OR al.cover_url = %s LIMIT 1", (r.media_file_id, r.cover_url))
            titles.append(cur.fetchone()[0])
        return titles


def test_the_sleeve_is_his_best_known_own_album_s(node):
    lib = _lib(node, "Sade", ("S/Promise", "Promise"), ("S/Diamond Life", "Diamond Life"), ("S/Best Of", "Best Of"),
               ("S/Loose", "Loose"), ("S/Split", "Split"))
    other = _lib(node, "Other")
    node.execute("UPDATE albums SET loose = TRUE WHERE title = 'Loose'")
    node.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT id, %s, 'primary' FROM albums "
                 "WHERE title = 'Split'", (other.id,))
    # MusicBrainz calls the third a compilation; ListenBrainz knows the second best
    rg = mbid()
    gid = node.slice.release_group(rg, "Best Of", node.slice.credit((node.slice.artist(mbid(), "Sade"), "Sade")))
    node.execute("INSERT INTO mb_release_group_secondary_type (id, name) VALUES (1, 'Compilation') ON CONFLICT DO NOTHING")
    node.execute("INSERT INTO mb_release_group_secondary_type_join (release_group, secondary_type) VALUES (%s, 1)", (gid,))
    node.execute("UPDATE albums SET musicbrainz_id = %s WHERE title = 'Best Of'", (rg,))
    for title, listens in (("Promise", 10), ("Diamond Life", 900), ("Best Of", 5000), ("Split", 9000)):
        rec = mbid()
        node.execute("INSERT INTO track_mbids (track_id, recording_mbid, confidence) SELECT id, %s, 'name_exact' "
                     "FROM tracks WHERE title = %s", (rec, f"{title} 1"))
        node.execute("INSERT INTO lb_recording (recording_mbid, listen_count, user_count, dump_version) "
                     "VALUES (%s, %s, 1, '20261101-000000')",
                     (rec, listens))
    unowned = str(uuid.uuid4())
    node.execute("INSERT INTO albums (id, title, cover_url) VALUES (%s, 'Love Deluxe', 'x')", (unowned,))
    node.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (unowned, lib.id))
    assert _own(node, lib) == ["Diamond Life", "Promise", "Love Deluxe"]       # the owner's albums first
    assert _own(node, other) == []


def test_the_sleeve_of_an_artist_not_owned_is_the_archive_s_and_the_next_where_there_is_none(node, monkeypatch):
    from routers import covers as covers_route
    lib = _lib(node, "Chris Rea")
    urls = []
    for title in ("One", "Two"):
        rg = mbid()
        urls.append(covers_route.CAA_FRONT_URL.format(rg=rg))
        album = str(uuid.uuid4())
        node.execute("INSERT INTO albums (id, title, musicbrainz_id, cover_url) VALUES (%s, %s, %s, %s)",
                     (album, title, rg, urls[-1]))
        node.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (album, lib.id))
    asked = []
    first = {}
    slow = {"s": 0.0}

    async def look(source, url):
        asked.append(url)
        first.setdefault("url", url)
        await asyncio.sleep(slow["s"])
        return (404, "", b"") if url == first["url"] else (200, "image/jpeg", b"sleeve")
    monkeypatch.setattr(covers_route, "_art_lookup", look)
    answer = asyncio.run(covers_route.get_own_album_cover(lib.id))
    assert (answer.status_code, answer.body, sorted(asked)) == (200, b"sleeve", sorted(urls))
    assert answer.headers["cache-control"] == "private, max-age=86400"
    nobody = _lib(node, "Nobody")
    assert asyncio.run(covers_route.get_own_album_cover(nobody.id)).status_code == 404
    # an archive slower than a page's patience holds no request: "not yet" at
    # once to every page that asks, one look, and the pages are told when it came
    monkeypatch.setattr(covers_route, "_SLEEVE_PATIENCE", 0.05)
    slow["s"], asked[:] = 0.2, []

    async def pages():
        early = await asyncio.gather(*(covers_route.get_own_album_cover(lib.id) for _ in range(3)))
        while covers_route._sleeves:
            await asyncio.sleep(0.01)
        return early
    assert [(r.status_code, r.headers["cache-control"]) for r in asyncio.run(pages())] == [(404, "no-store")] * 3
    assert len(asked) == 2 and node.words == [{lib.id: "sleeve"}] and not covers_route._sleeves_late
    # it is no photo of his: nothing is stored as one
    node.execute("SELECT count(*) FROM artist_photos")
    assert node.fetchone()[0] == 0


def test_while_a_dump_load_holds_musicbrainz_no_sleeve_is_looked_for(node, monkeypatch):
    """The tables that say what is a compilation are being replaced: a reader
    would wait for the whole load."""
    import contextlib
    import canon
    from routers import covers as covers_route
    lib = _lib(node, "Sade", ("S/Promise", "Promise"))
    monkeypatch.setattr(canon, "_dump_lock_held", lambda: contextlib.nullcontext(False))
    answer = asyncio.run(covers_route.get_own_album_cover(lib.id))
    assert (answer.status_code, answer.headers["cache-control"]) == (404, "public, max-age=60")


def test_an_album_whose_file_cannot_be_read_leaves_the_next(node, monkeypatch):
    from routers import covers as covers_route
    lib = _lib(node, "Sade", ("S/Promise", "Promise"), ("S/Diamond Life", "Diamond Life"))
    asked = []

    async def by_media(file_id):
        asked.append(file_id)
        if len(asked) == 1:
            raise covers_route.HTTPException(status_code=500, detail="cover resolution failed")
        return covers_route.Response(content=b"sleeve", media_type="image/webp")
    monkeypatch.setattr(covers_route, "get_cover_by_media", by_media)
    answer = asyncio.run(covers_route.get_own_album_cover(lib.id))
    assert (answer.status_code, answer.body, len(asked)) == (200, b"sleeve", 2)


def test_the_photo_of_an_artist_who_is_gone_is_let_go(node):
    lib, kept = _lib(node, "Gone"), _lib(node, "Kept", ("K/One", "One"))
    with get_db_context() as db:
        artist_photo.set_own(db, lib.id, picture("gone"))
        own = artist_photo.set_own(db, kept.id, picture("kept"))
    node.execute("DELETE FROM artists WHERE id = %s", (lib.id,))
    artist_photo.recheck()
    node.execute("SELECT id::text FROM covers WHERE bytes > 0")
    assert node.fetchall() == [(own,)]


# ── the step at the update ───────────────────────────────────────────────────

def _cover(cur, path):
    from covers import ingest_cover
    with get_db_context() as db:
        return str(ingest_cover(db, picture(path), source_type="external", source_path=path))


def test_the_photos_of_before_go_once_and_nothing_that_is_worn(node, scratch_dsn):
    """photo_free_v1 on a node as 0.3.18 left it and on one from before
    2026-12-21, whose photos were bytes."""
    import psycopg2
    import db_migrate
    for delta in ("122_artist_photo_ids.sql", "129_artist_photo_live.sql"):
        node.execute((REPO / "desktop" / "migrations" / delta).read_text(encoding="utf-8"))
    a, b = _lib(node, "A", ("A/One", "One")), _lib(node, "B")
    node.execute("INSERT INTO artist_photo_picks (artist_id, provider_artist_id, picture, owned_mbids) "
                 "VALUES (%s, 27, decode(%s, 'hex'), '{}'), (%s, NULL, NULL, '{}')", (a.id, "ab" * 16, b.id))
    node.execute("ALTER TABLE artists ADD COLUMN photo_cover_id UUID")
    old = {n: _cover(node, n) for n in ("lastfm-artist:A", "lastfm-artist:B", "lastfm-artist:C",
                                        "artist-photo:9", "caa:kept", "worn-by-column")}
    node.execute("UPDATE artists SET photo_cover_id = %s WHERE id = %s", (old["worn-by-column"], a.id))
    node.execute("UPDATE media_files SET cover_id = %s", (old["lastfm-artist:C"],))      # a file wears it
    node.execute("INSERT INTO mbws_artists (mbid, name) VALUES (%s, 'A')", (FR,))
    node.execute("INSERT INTO mbws_artist_urls (artist, url) VALUES (%s, 'https://www.deezer.com/artist/27'), "
                 "(%s, 'https://a.bandcamp.com/')", (FR, FR))
    conn = psycopg2.connect(scratch_dsn)
    out = db_migrate._photo_free(conn)
    conn.commit()
    assert out == {"picks": 2, "addresses": 1, "links": 1, "lastfm_images": 2, "stored_photos": 2, "megabytes": 0}
    node.execute("SELECT source_path FROM covers WHERE bytes > 0 ORDER BY 1")
    assert [r[0] for r in node.fetchall()] == ["caa:kept", "lastfm-artist:C"]
    node.execute("SELECT to_regclass('artist_photo_picks'), to_regtype('photo_matcher'), "
                 "(SELECT count(*) FROM information_schema.columns WHERE column_name = 'photo_cover_id')")
    assert node.fetchone() == (None, None, 0)
    node.execute("SELECT url FROM mbws_artist_urls")
    assert node.fetchall() == [("https://a.bandcamp.com/",)]
    assert db_migrate._photo_free(conn) == {"picks": 0, "addresses": 0, "links": 0, "lastfm_images": 0,
                                            "stored_photos": 0, "megabytes": 0}
    conn.commit()
    conn.close()


def test_every_reference_to_a_cover_is_asked_before_one_goes(node):
    from covers import _WORN_BY
    node.execute("""SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c
                      JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                     WHERE c.contype = 'f' AND c.confrelid = 'covers'::regclass""")
    assert sorted(node.fetchall()) == sorted(_WORN_BY)


def test_what_the_owners_folders_hold_stays_on_this_node():
    """No table of the photos, nor of the files a scan left out, is among what
    the node seals, syncs, carries, shares or seeds."""
    tables = ("artist_photos", "artist_photo_refusals", "library_pictures", "commons_pictures", "library_left_out")
    for path in [*(REPO / "desktop" / "p2p").glob("*.py"), REPO / "backend" / "share.py",
                 REPO / "backend" / "seed_export.py", REPO / "backend" / "seed_import.py"]:
        said = path.read_text(encoding="utf-8")
        assert not [t for t in tables if t in said], path.name


def test_a_name_key_holds_words_apart_and_scripts_together():
    from name_key import name_key
    assert name_key("R.E.M.") == "r e m" != name_key("Rem")
    assert name_key("Beyoncé") == name_key("BEYONCE") == name_key(unicodedata.normalize("NFD", "Beyoncé"))
    assert name_key("巫娜") != name_key("陈悦") and name_key("巫娜")
    assert name_key("!!!") == "!!!" and name_key("AC/DC") == name_key("ac dc")
