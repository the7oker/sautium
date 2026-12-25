"""A cover follows its disk, and nobody waits for it but who asked (DOORS-1).

A disk that does not answer says nothing of what it holds: nothing is kept,
and the next showing looks again. What was found follows the file and the
sleeves of its folder as scans meet them. The archive is asked apart, with no
connection held; a look is one of a copy, however many tiles ask. The writer
of finished listens is no part of whatever else fills the pool.

Real FLAC files and pictures in a temporary folder, on the module's scratch
database (test_library_reread_db's fixtures)."""

import asyncio
import errno
import hashlib
import os
import shutil
import threading
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg2 import pool as pools

from tests.test_library_reread_db import (_clean, _flac, _scan, _tag, cur, library, pytestmark,  # noqa: F401
                                          template)
from tests.test_artist_photo_db import picture

import covers  # noqa: E402
import db_pool  # noqa: E402
import folder_pictures  # noqa: E402
import library_root  # noqa: E402
from database import get_db_context  # noqa: E402
from mutagen.flac import FLAC, Picture  # noqa: E402
from routers import covers as covers_route  # noqa: E402

NONE = str(covers.SENTINEL_COVER_ID)


@pytest.fixture
def node(cur, library, template, monkeypatch, scratch_dsn):  # noqa: F811
    """An empty library; `archive` answers the Cover Art Archive."""
    _clean(cur)
    for table in ("artist_photos", "library_pictures", "media_files", "albums"):
        cur.execute(f"DELETE FROM {table}")
    cur.execute("DELETE FROM covers WHERE id <> %s", (NONE,))
    library_root.apply()
    cur.execute("UPDATE library_folders SET pictures_seen_rev = %s", (folder_pictures.SEEN_REV,))
    node = SimpleNamespace(cur=cur, root=library, dsn=scratch_dsn, held=_held, archive=lambda url: (404, "", b""), asked=[])

    async def fetch_art(source, url, quiet=False):
        node.asked.append(url)
        return node.archive(url)
    for name, fresh in (("_art_cache", OrderedDict()), ("_art_misses", OrderedDict()), ("_art_inflight", {}),
                        ("_art_failures", {}), ("_art_open", set()), ("_looks", {}), ("fetch_art", fetch_art)):
        monkeypatch.setattr(covers_route, name, fresh)

    def album(folder, *embedded, tracks=2):
        """An album's files in a folder, the pictures embedded in each."""
        for n in range(1, tracks + 1):
            f = _flac(template, library / folder / f"{n:02}.flac", f"{folder} {n}", "Aurora", folder, track=n)
            if embedded:
                embed(f, embedded[(n - 1) % len(embedded)])
        return library / folder
    node.album = album
    lanes = {n: pools.ThreadedConnectionPool(1, 2 * db_pool.LANES[n], scratch_dsn)
             for n in ("covers", "looks", "listen")}
    monkeypatch.setattr(db_pool, "_lane_pools", dict(lanes))
    node.lanes = lanes
    yield node
    for lane in lanes.values():
        lane.closeall()


def _held() -> int:
    """Connections in use now, of every pool."""
    import database
    return (database.SessionLocal.kw["bind"].pool.checkedout()
            + sum(len(p._used) for p in (db_pool._pool, *db_pool._lane_pools.values())))


def embed(path: Path, data: bytes = None) -> None:
    f = FLAC(path)
    f.clear_pictures()
    if data is not None:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", data
        f.add_picture(pic)
    f.save()


def files(node, folder=""):
    node.cur.execute("SELECT id FROM media_files WHERE file_path LIKE %s ORDER BY file_path", (f"%/{folder}%",))
    return [r[0] for r in node.cur.fetchall()]


def worn(node, folder=""):
    node.cur.execute("SELECT cover_id::text FROM media_files WHERE file_path LIKE %s ORDER BY file_path",
                     (f"%/{folder}%",))
    return [r[0] for r in node.cur.fetchall()]


def cover_of(data: bytes) -> str:
    return str(covers._cover_uuid(hashlib.blake2b(data, digest_size=32).digest()))


def show(media_file_id, **headers):
    request = SimpleNamespace(headers={k.replace("_", "-"): v for k, v in headers.items()})
    return asyncio.run(covers_route.get_cover_by_media(media_file_id, request))


# ── "not now" is never "none" ────────────────────────────────────────────────

def test_a_disk_away_for_a_moment_takes_no_cover(node, tmp_path):
    folder = node.album("LP")
    red = picture("red")
    (folder / "cover.jpg").write_bytes(red)
    _scan()
    node.cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid()")
    node.archive = lambda url: (200, "image/jpeg", picture("the archive's"))
    first, _ = files(node)

    shutil.move(node.root, tmp_path / "unplugged")
    answer = show(first)
    assert (answer.status_code, answer.headers["cache-control"]) == (404, "public, max-age=60")
    assert worn(node) == [None, None] and node.asked == []      # and nobody else is asked in its place

    shutil.move(tmp_path / "unplugged", node.root)
    assert show(first).status_code == 200
    assert worn(node) == [cover_of(red)] * 2


def test_a_read_that_fails_half_way_is_no_answer(node, monkeypatch):
    """mutagen takes a failed read for the file's end, or for a damaged tag."""
    (node.album("LP", picture("red")) / "cover.jpg").write_bytes(picture("the folder's"))
    _scan()

    class Failing(covers._File):
        """The file whose first read is good: under the next lies a folder."""
        def readinto(self, buffer):
            n = super().readinto(buffer)
            under = os.open("/", os.O_RDONLY)
            os.dup2(under, self.fileno())
            os.close(under)
            return n
    with monkeypatch.context() as m:
        m.setattr(covers, "_File", Failing)
        with pytest.raises(covers.NotNow):
            covers.extract_embedded_cover(node.root / "LP" / "01.flac")
        assert show(files(node)[0]).status_code == 200      # the folder's, for this once
    assert worn(node) == [None, None]
    show(files(node)[0])
    assert worn(node) == [cover_of(picture("red"))] * 2


def test_a_seek_that_fails_is_no_answer_and_one_before_a_short_file_is_none(tmp_path):
    short = tmp_path / "short.mp3"
    short.write_bytes(b"no tag")
    assert covers.extract_embedded_cover(short) is None
    raw = covers._File(str(short))
    with pytest.raises(OSError):
        raw.seek(-128, os.SEEK_END)
    assert raw.failed is None
    reader, writer = os.pipe()
    os.dup2(reader, raw.fileno())               # a seek there fails for itself
    with pytest.raises(OSError):
        raw.seek(0)
    assert raw.failed is not None
    raw.close(), os.close(reader), os.close(writer)


@pytest.mark.parametrize("fails", ["the listing", "the picture"])
def test_a_folder_or_a_sleeve_that_cannot_be_read_is_no_answer(node, monkeypatch, fails):
    folder = node.album("LP")
    (folder / "cover.jpg").write_bytes(picture("red"))
    _scan()

    def refuse(*a, **kw):
        raise OSError(errno.EIO, "Input/output error")
    with monkeypatch.context() as m:
        m.setattr(covers.os, "scandir", refuse) if fails == "the listing" else m.setattr(Path, "read_bytes", refuse)
        assert show(files(node)[0]).status_code == 404
    assert worn(node) == [None, None]
    assert show(files(node)[0]).status_code == 200


def test_where_the_disk_has_none_that_is_known(node):
    node.album("LP")
    _scan()
    answer = show(files(node)[0])
    assert (answer.status_code, answer.headers["cache-control"]) == (404, "public, max-age=300")
    assert worn(node) == [NONE, NONE]


def test_a_source_that_cannot_be_read_gives_way_to_the_next_and_that_is_not_kept(node, monkeypatch):
    """A sleeve this node may not open, a damaged file: the next best is shown,
    and the better one is asked again at the next showing."""
    folder = node.album("LP", picture("its own"))
    embed(folder / "02.flac")
    (folder / "cover.jpg").write_bytes(picture("closed"))
    (folder / "folder.jpg").write_bytes(picture("open"))
    _scan()
    first, second = files(node)
    real, real_read = covers.extract_embedded_cover, Path.read_bytes

    def damaged(path):
        if path.name == "01.flac":
            raise covers.NotNow("01.flac") from OSError(errno.EIO, "Input/output error")
        return real(path)

    def closed(path):
        if path.name == "cover.jpg":
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_read(path)
    with monkeypatch.context() as m:
        m.setattr(covers, "extract_embedded_cover", damaged)
        assert covers.look_on_disk(get_db_context, first) == {first: uuid.UUID(cover_of(picture("closed"))),
                                                              second: uuid.UUID(cover_of(picture("closed")))}
        assert worn(node) == [None, cover_of(picture("closed"))]        # the damaged one's is not kept
        node.cur.execute("UPDATE media_files SET cover_id = NULL")
        m.setattr(Path, "read_bytes", closed)
        assert show(first).status_code == show(second).status_code == 200
        assert covers.look_on_disk(get_db_context, second)[second] == uuid.UUID(cover_of(picture("open")))
        assert worn(node) == [None, None]
    show(first)
    assert worn(node) == [cover_of(picture("its own")), cover_of(picture("closed"))]


def test_albums_of_one_folder_shown_together_take_nothing_from_each_other(node, template):  # noqa: F811
    """A look keeps what it found while another reads the same folder."""
    names = ("Harvest", "Winter", "Rivers", "Lanterns", "Mountains")
    for a, name in enumerate(names):
        for n in (1, 2, 3):
            embed(_flac(template, node.root / "Box" / f"{a}-{n}.flac", f"{name} {n}", "Aurora", name, track=n),
                  picture(name))
    _scan()
    node.cur.execute("SELECT min(id) FROM media_files GROUP BY album_variant_id ORDER BY 1")
    firsts = [r[0] for r in node.cur.fetchall()]
    assert len(firsts) == len(names)

    async def page():
        return await asyncio.gather(*(covers_route.get_cover_by_media(mf) for mf in firsts))
    for _ in range(5):
        node.cur.execute("UPDATE media_files SET cover_id = NULL")
        node.cur.execute("DELETE FROM covers WHERE id <> %s", (NONE,))
        assert [r.status_code for r in asyncio.run(page())] == [200] * len(names)
        assert worn(node) == [cover_of(picture(name)) for name in names for _ in range(3)]


def test_a_picture_that_does_not_decode_gives_way_to_the_next(node):
    folder = node.album("LP", b"no picture at all")
    (folder / "cover.png").write_bytes(b"no picture either")
    good = picture("red")
    (folder / "folder.jpg").write_bytes(good)
    _scan()
    assert show(files(node)[0]).status_code == 200
    assert worn(node) == [cover_of(good)] * 2


# ── a track whose disk has none is shown with its album's ────────────────────

def served(media_file_id, **headers):
    """The status, and whose picture it is (its ETag names it)."""
    answer = show(media_file_id, **headers)
    return answer.status_code, answer.headers.get("etag")


def etag(data: bytes) -> str:
    return f'"{hashlib.blake2b(data, digest_size=32).hexdigest()[:16]}"'


def test_a_damaged_track_is_shown_with_what_its_album_wears_and_follows_it(node):
    red, blue = picture("red"), picture("blue")
    folder = node.album("LP", red, tracks=3)
    _scan()
    node.cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid()")
    (folder / "02.flac").write_bytes(b"fLaC" + b"\0" * 40)
    damaged = files(node)[1]
    assert served(damaged) == (200, etag(red))                  # by the look it asked for itself
    assert worn(node) == [cover_of(red), NONE, cover_of(red)]   # and nothing is kept as its own
    assert served(damaged, if_none_match=etag(red)) == (304, etag(red))
    assert node.asked == []                                     # the archive has nothing to add

    for n in ("01", "03"):
        embed(folder / f"{n}.flac", blue)
    node.cur.execute("UPDATE media_files SET cover_id = NULL WHERE cover_id <> %s", (NONE,))
    assert show(files(node)[0]).status_code == 200
    assert served(damaged) == (200, etag(blue))


def test_the_queue_and_a_session_s_card_show_a_damaged_track_with_its_album_s_cover(node):
    from playback import queue, sessions
    node.album("LP", picture("red"))
    node.album("Bare")
    _scan()
    for mf in files(node):
        show(mf)
    assert worn(node, "LP") == [cover_of(picture("red")), cover_of(picture("red"))]
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE id = %s", (NONE, files(node, "LP")[0]))
    for folder, shown in (("LP", cover_of(picture("red"))), ("Bare", NONE)):
        first = files(node, folder)[0]
        assert [i.cover_id for i in queue.items_for_media_ids([first])] == [shown]
        from psycopg2.extras import RealDictCursor
        with node.cur.connection.cursor(cursor_factory=RealDictCursor) as cur:
            assert sessions._cover_for_track(cur, None, first) == (shown, None)


def test_the_picture_most_of_its_own_copy_wears_comes_first(node):
    one, two, other = picture("one"), picture("two"), picture("the other copy's")
    node.album("LP", two, one, one, None, tracks=4)
    _scan()
    node.cur.execute("SELECT id, album_variant_id FROM media_files ORDER BY file_path")
    rows = node.cur.fetchall()
    # another copy of it, all five files with one picture
    node.album("Else", other, tracks=5)
    _scan()
    node.cur.execute("""UPDATE album_variants SET album_id = (SELECT album_id FROM album_variants WHERE id = %s)""",
                     (rows[0][1],))
    for mf in files(node):
        show(mf)
    assert worn(node, "LP")[3] == NONE and served(rows[3][0]) == (200, etag(one))
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE album_variant_id = %s", (NONE, rows[0][1]))
    assert served(rows[3][0]) == (200, etag(other))             # its own copy has none at all


def test_loose_tracks_share_no_sleeve(node):
    node.album("LP", picture("a single's"), None)
    _scan()
    node.cur.execute("UPDATE albums SET loose = TRUE")
    first, second = files(node)
    assert served(first)[0] == 200 and served(second) == (404, None)


def test_a_track_that_cannot_be_read_now_is_shown_with_its_album_s_and_asked_again(node, monkeypatch, tmp_path):
    red, own = picture("red"), picture("its own")
    folder = node.album("LP", red, own)
    _scan()
    first, second = files(node)
    real = covers.extract_embedded_cover

    def stalls(path):
        if path.name == "02.flac":
            raise covers.NotNow("02.flac") from OSError(errno.EIO, "Input/output error")
        return real(path)
    with monkeypatch.context() as m:
        m.setattr(covers, "extract_embedded_cover", stalls)
        assert served(first) == served(second) == (200, etag(red))
        assert worn(node) == [cover_of(red), None]
    shutil.move(node.root, tmp_path / "unplugged")
    assert served(second) == (200, etag(red))
    shutil.move(tmp_path / "unplugged", node.root)
    assert served(second) == (200, etag(own)) and worn(node) == [cover_of(red), cover_of(own)]


# ── the cover follows its disk ───────────────────────────────────────────────

def test_a_sleeve_that_comes_changes_and_goes_is_followed(node):
    folder = node.album("LP")
    other = node.album("Other", picture("its own"))
    _scan()
    mf = files(node, "LP")[0]
    assert show(mf).status_code == 404 and show(files(node, "Other")[0]).status_code == 200
    kept = worn(node, "Other")

    sleeve, red, blue = folder / "cover.jpg", picture("red"), picture("blue")
    sleeve.write_bytes(red)
    _scan()
    assert worn(node, "LP") == [None, None]             # to look for
    assert show(mf).status_code == 200 and worn(node, "LP") == [cover_of(red)] * 2

    sleeve.write_bytes(blue)
    _scan(scopes=[(_stored(folder), False)])            # as the folder watch asks
    assert show(mf).status_code == 200 and worn(node, "LP") == [cover_of(blue)] * 2

    _scan()                                             # nothing moved: nothing is looked for
    assert worn(node, "LP") == [cover_of(blue)] * 2 and worn(node, "Other") == kept

    sleeve.unlink()
    _scan()
    assert show(mf).status_code == 404 and worn(node, "LP") == [NONE, NONE]
    assert other.exists() and worn(node, "Other") == kept


def _stored(path: Path) -> str:
    from config import settings
    return settings.translate_to_host_path(str(path))


def test_a_sleeve_beside_files_with_pictures_of_their_own_moves_none_of_them(node):
    folder = node.album("LP", picture("its own"))
    twin = node.album("Twin")
    (twin / "cover.jpg").write_bytes(picture("its own"))        # one row of covers, first of the other's file
    _scan()
    for mf in (files(node, "LP")[0], files(node, "Twin")[0]):
        assert show(mf).status_code == 200
    (folder / "cover.jpg").write_bytes(picture("another"))
    (twin / "cover.png").write_bytes(picture("better", fmt="PNG"))
    _scan()
    assert worn(node, "LP") == [cover_of(picture("its own"))] * 2 and worn(node, "Twin") == [None, None]


def test_a_picture_embedded_anew_is_followed_and_a_tag_alone_changes_nothing(node):
    folder = node.album("LP", picture("red"))
    _scan()
    mf = files(node)[0]
    assert show(mf).status_code == 200
    first = worn(node)
    _tag(folder / "01.flac", title="Renamed")
    _scan()
    assert worn(node) == first
    for f in folder.glob("*.flac"):
        embed(f, picture("blue"))
    _scan()
    assert show(mf).status_code == 200 and worn(node) == [cover_of(picture("blue"))] * 2


def test_a_tag_alone_keeps_what_is_not_embedded_too(node):
    """The folder's sleeve, which the walk follows, "none", and the archive's
    front of the album its tags still name."""
    red = picture("red")
    (node.album("Sleeve") / "cover.jpg").write_bytes(red)
    node.album("Front")
    node.album("None")
    embed(node.album("Gone", picture("its own")) / "01.flac")
    _scan()
    for mf in files(node):
        show(mf)
    with get_db_context() as db:
        front = str(covers.ingest_cover(db, picture("front"), "external", "caa:" + str(uuid.uuid4())))
        db.commit()
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE file_path LIKE '%%/Front/%%'", (front,))
    before = {name: worn(node, name) for name in ("Sleeve", "Front", "None")}
    assert before == {"Sleeve": [cover_of(red)] * 2, "Front": [front] * 2, "None": [NONE] * 2}
    for f in node.root.glob("*/*.flac"):
        _tag(f, genre="Jazz")
    embed(node.root / "Gone" / "02.flac")           # its own picture taken out
    _scan()
    assert {name: worn(node, name) for name in before} == before and worn(node, "Gone") == [NONE, None]


def test_the_archives_front_of_an_album_its_tags_name_no_more_goes(node):
    """The front is the album's: put right, a file kept the wrong one beside
    tracks that show the right."""
    folder = node.album("Wrong")
    _scan()
    group, front = str(uuid.uuid4()), picture("the wrong album's")
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s", (group,))
    node.archive = lambda url: (200, "image/jpeg", front) if group in url else (404, "", b"")
    for mf in files(node):
        assert show(mf).status_code == 200
    assert worn(node) == [cover_of(front)] * 2
    for f in folder.glob("*.flac"):
        _tag(f, album="Right")
    _scan()
    assert worn(node) == [None, None]
    node.cur.execute("SELECT count(*) FROM covers WHERE id = %s", (cover_of(front),))
    assert node.cur.fetchone()[0] == 0


def test_a_picture_put_on_as_the_sweep_looks_stays(node):
    """An artist's photo of the same bytes, its transaction still open: waited for, and seen."""
    import psycopg2
    node.album("LP", picture("old"))
    _scan()
    for mf in files(node):
        show(mf)
    old = cover_of(picture("old"))
    other, swept = psycopg2.connect(node.dsn), []
    with other, other.cursor() as cur:
        cur.execute("INSERT INTO artist_photos (artist_id, source, cover_id) "
                    "SELECT id, 'owner', %s FROM artists WHERE name = 'Aurora'", (old,))

        def sweep():
            from sqlalchemy import text
            with get_db_context() as db:
                db.execute(text("UPDATE media_files SET cover_id = NULL"))
                swept.append(covers.let_go(db, [old]))
                db.commit()
        t = threading.Thread(target=sweep)
        t.start()
        waits = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
        for _ in range(200):
            node.cur.execute(waits)
            if node.cur.fetchone()[0]:
                break
            t.join(0.05)
        assert t.is_alive() and swept == []
    other.close()
    t.join(10)
    node.cur.execute("SELECT count(*) FROM artist_photos WHERE cover_id = %s", (old,))
    assert swept == [0] and node.cur.fetchone()[0] == 1


def test_a_larger_scan_of_the_same_sleeve_takes_its_place(node):
    folder = node.album("LP")
    small, large = picture("one", (200, 200)), picture("one", (900, 900))
    (folder / "cover.jpg").write_bytes(small)
    _scan()
    show(files(node)[0])
    (folder / "cover.jpg").write_bytes(large)
    _scan()
    show(files(node)[0])
    assert worn(node) == [cover_of(large)] * 2
    node.cur.execute("SELECT width FROM covers WHERE id = %s", (cover_of(large),))
    assert node.cur.fetchone()[0] == 900


def test_a_scan_that_meets_another_sleeve_while_a_look_reads_is_not_answered_by_it(node, monkeypatch):
    folder = node.album("LP")
    sleeve, red, blue = folder / "cover.jpg", picture("red"), picture("blue")
    sleeve.write_bytes(red)
    _scan()
    real = covers._keep

    def scanned_first(*args):
        monkeypatch.setattr(covers, "_keep", real)
        sleeve.write_bytes(blue)
        _scan()
        real(*args)
    monkeypatch.setattr(covers, "_keep", scanned_first)
    mf = files(node)[0]
    assert show(mf).status_code == 200                  # what it read is shown once,
    assert worn(node) == [None, None]                   # and not kept
    assert show(mf).status_code == 200 and worn(node) == [cover_of(blue)] * 2


def test_a_file_read_again_while_a_look_reads_is_looked_for_again(node, monkeypatch):
    folder = node.album("LP", picture("red"))
    _scan()
    real = covers._keep

    def scanned_first(*args):
        monkeypatch.setattr(covers, "_keep", real)
        embed(folder / "01.flac", picture("blue"))
        _scan()
        real(*args)
    monkeypatch.setattr(covers, "_keep", scanned_first)
    mf = files(node)[0]
    show(mf)
    assert worn(node) == [None, cover_of(picture("red"))]
    show(mf)
    assert worn(node)[0] == cover_of(picture("blue"))


def test_while_a_scan_hands_in_pictures_a_look_answers_and_keeps_nothing(node):
    import psycopg2
    (node.album("LP") / "cover.jpg").write_bytes(picture("red"))
    _scan()
    with psycopg2.connect(node.dsn) as other, other.cursor() as hand:
        hand.execute("SELECT pg_advisory_xact_lock(hashtext('sautium.library_pictures'))")
        assert show(files(node)[0]).status_code == 200 and worn(node) == [None, None]
    assert show(files(node)[0]).status_code == 200 and None not in worn(node)


# ── a picture nothing wears any more ─────────────────────────────────────────

def kept(node, *names):
    """Which of the pictures of these names the node still holds."""
    node.cur.execute("SELECT id::text FROM covers")
    held = {r[0] for r in node.cur.fetchall()}
    return {n for n in names if cover_of(picture(n)) in held}


def test_a_picture_goes_with_the_last_file_tagged_with_another(node):
    folder = node.album("LP", picture("old"))
    node.album("Other", picture("its own"))
    _scan()
    for mf in files(node):
        show(mf)
    embed(folder / "01.flac", picture("new"))
    _scan()
    assert worn(node, "LP") == [None, cover_of(picture("old"))] and kept(node, "old") == {"old"}
    embed(folder / "02.flac", picture("new"))
    _scan()
    assert kept(node, "old", "its own") == {"its own"}
    show(files(node, "LP")[0])
    assert worn(node, "LP") == [cover_of(picture("new"))] * 2


def test_a_sleeve_and_the_pictures_in_the_files_changed_at_once_leave_neither(node):
    folder = node.album("LP", picture("old"))
    (folder / "cover.jpg").write_bytes(picture("old"))
    bare = node.album("Bare")
    (bare / "cover.jpg").write_bytes(picture("old sleeve"))
    _scan()
    for mf in files(node):
        show(mf)
    assert kept(node, "old", "old sleeve") == {"old", "old sleeve"}
    for f in folder.glob("*.flac"):
        embed(f, picture("new"))
    for sleeve in (folder / "cover.jpg", bare / "cover.jpg"):
        sleeve.write_bytes(picture("new"))
    _scan()
    assert kept(node, "old", "old sleeve") == set()
    for mf in files(node):
        assert served(mf) == (200, etag(picture("new")))


def sheet(folder, *starts):
    """The folder's image cut into tracks by a sheet beside it; none: the image is one file again."""
    cue = folder / "01.cue"
    cue.unlink(missing_ok=True)
    if starts:
        cue.write_text('PERFORMER "Aurora"\nTITLE "LP"\nFILE "01.flac" WAVE\n' + "".join(
            f'  TRACK {n:02} AUDIO\n    TITLE "Part {n} at {s}"\n    INDEX 01 00:{s:02}:00\n'
            for n, s in enumerate(starts, 1)))


@pytest.mark.parametrize("before, after", [((0, 1), (2,)), ((0, 1), ()), ((), (0, 1))])
def test_a_sheet_that_drops_tracks_takes_the_picture_only_they_wore(node, before, after):
    """B-633: the rows a changed sheet takes away — here every row of the
    image, whose picture was embedded anew too — left theirs in `covers` for
    good; one another album wears stays."""
    folder = node.album("LP", picture("old"), tracks=1)
    node.album("Other", picture("shared"), tracks=1)
    sheet(folder, *before)
    _scan()
    for mf in files(node):
        show(mf)
    assert worn(node, "LP") == [cover_of(picture("old"))] * (len(before) or 1)
    embed(folder / "01.flac", picture("shared"))
    sheet(folder, *after)
    assert _scan()["superseded"] == (len(before) or 1)
    assert worn(node, "LP") == [None] * (len(after) or 1)
    assert kept(node, "old", "shared") == {"shared"}
    for mf in files(node):
        assert served(mf) == (200, etag(picture("shared")))


def remove(node, folder):
    """A folder's files deleted, a Rescan, and the person's yes to their removal."""
    import scanner
    shutil.rmtree(node.root / folder)
    scanner.plan_prune()                                        # the copy is away: seen, nothing asked
    assert kept(node, "old", "shared") == {"old", "shared"}
    plan = scanner.plan_away_removal()
    counts = scanner.prune_counts(plan)
    assert len(plan["file_ids"]) == 2 and kept(node, "old", "shared") == {"old", "shared"}
    refused = scanner.prune_missing_files(plan["file_ids"], dict.fromkeys(counts, -1))
    assert refused["grew"] and kept(node, "old", "shared") == {"old", "shared"}
    assert scanner.prune_missing_files(plan["file_ids"], counts)["pruned"] == 2


def test_a_removal_takes_the_pictures_only_its_files_wore(node):
    node.album("LP", picture("old"), picture("shared"))
    node.album("Other", picture("shared"))
    _scan()
    for mf in files(node):
        show(mf)
    remove(node, "LP")
    assert kept(node, "old", "shared") == {"shared"} and worn(node) == [cover_of(picture("shared"))] * 2
    node.cur.execute("SELECT count(*) FROM covers WHERE id = %s", (NONE,))
    assert node.cur.fetchone()[0] == 1


@pytest.mark.parametrize("wearer", ["the owner's avatar", "a friend's", "an artist's photo", "a session"])
def test_a_picture_somebody_else_wears_outlives_the_file(node, wearer):
    node.album("LP", picture("old"), picture("shared"))
    node.album("Other", picture("shared"))
    _scan()
    for mf in files(node):
        show(mf)
    old = cover_of(picture("old"))
    node.cur.execute({
        "the owner's avatar": "UPDATE user_profile SET avatar_cover_id = %s",
        "a friend's": "INSERT INTO friends (public_key_hex, invite_code, avatar_cover_id) VALUES ('k', 'c', %s)",
        "an artist's photo": "INSERT INTO artist_photos (artist_id, source, cover_id) "
                             "SELECT id, 'owner', %s FROM artists WHERE name = 'Aurora'",
        "a session": "INSERT INTO listening_sessions (origin, title, cover_id, ended_at) VALUES ('mix', 'M', %s, now())",
    }[wearer], (old,))
    assert node.cur.rowcount == 1
    try:
        remove(node, "LP")
        assert kept(node, "old") == {"old"}
    finally:
        node.cur.execute("DELETE FROM friends")
        node.cur.execute("DELETE FROM listening_sessions")
        node.cur.execute("UPDATE user_profile SET avatar_cover_id = NULL")


# ── the queue is shown with what its files wear then ─────────────────────────

@pytest.fixture
def player(node):
    """`queue(folder)`: a player whose queue is a folder's files, as they are
    now; `after_a_restart()`: the next process's, of the queue the last one
    stored."""
    from playback import queue
    from playback.manager import PlaybackManager

    def fresh():
        m = PlaybackManager()
        m.lane.maintain = m._schedule_persist = lambda: None
        return m

    def queued(folder):
        player.manager = fresh()
        player.manager.queue.replace(queue.items_for_media_ids(files(node, folder)))
        return player.manager

    def after_a_restart():
        player.manager._persist_queue()
        player.manager = fresh()
        player.manager._restore_persisted_queue()
        return player.manager
    player = SimpleNamespace(queue=queued, after_a_restart=after_a_restart)
    yield player
    node.cur.execute("DELETE FROM user_settings WHERE key = 'player.queue'")


def rows(manager):
    return [t["cover_id"] for t in manager.playlist()["tracks"]]


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("since", ["went", "another", "came"])
def test_the_queue_s_rows_follow_their_files_covers(node, player, since, restarted):
    """A cover that delta 139 deleted, one the disk changed, one that was not
    there yet: the album's page was right, the queue's sheet, a renderer and
    the first status were not until the tracks were queued again."""
    folder = node.album("LP", *([] if since == "came" else [picture("old")]))
    _scan()
    for mf in files(node):
        show(mf)
    manager = player.queue("LP")
    assert rows(manager) == [NONE if since == "came" else cover_of(picture("old"))] * 2
    now = None
    if since == "went":
        node.cur.execute("DELETE FROM covers WHERE id = %s", (cover_of(picture("old")),))
    else:
        now = cover_of(picture("new"))
        (folder / "cover.jpg").write_bytes(picture("new"))
        for f in sorted(folder.glob("*.flac")):
            embed(f, picture("new"))
        _scan()
        for mf in files(node):
            show(mf)
        assert kept(node, "old") == set()
    if restarted:
        manager = player.after_a_restart()
        assert [it.cover_id for it in manager.queue.snapshot()] == [now] * 2      # what its first status says
    assert rows(manager) == [now] * 2
    assert [t["id"] for t in manager.playlist()["tracks"]] == files(node)       # a row with none asks by its file


@contextmanager
def _no_connection_left():
    """Every connection of the shared pool in use: it refuses at once."""
    taken = []
    with pytest.raises(pools.PoolError):
        while True:
            taken.append(db_pool._get_pool().getconn())
    try:
        yield
    finally:
        for conn in taken:
            db_pool._get_pool().putconn(conn)


def test_a_queue_is_shown_whole_where_its_covers_cannot_be_read(node, player, caplog):
    """With the pictures it had, and a line in the log; the next read has
    what its files wear."""
    node.album("LP", picture("old"))
    _scan()
    for mf in files(node):
        show(mf)
    manager = player.queue("LP")
    node.cur.execute("DELETE FROM covers WHERE id = %s", (cover_of(picture("old")),))
    with _no_connection_left(), caplog.at_level("WARNING", logger="playback.queue"):
        shown = manager.playlist()["tracks"]
    assert [(t["id"], t["cover_id"]) for t in shown] == [(mf, cover_of(picture("old"))) for mf in files(node)]
    [said] = caplog.records
    assert "connection pool exhausted" in said.getMessage() and not said.exc_info
    assert rows(manager) == [None] * 2


def test_a_queue_is_restored_whole_where_its_covers_cannot_be_read(node, player, monkeypatch):
    from playback import queue
    node.album("LP", picture("old"))
    _scan()
    for mf in files(node):
        show(mf)
    player.queue("LP")
    ask, refused = queue._db_query, []

    def busy(sql, params=None):
        if sql is not queue._COVERS_SQL or refused:
            return ask(sql, params)
        refused.append(1)
        with _no_connection_left():
            return ask(sql, params)
    monkeypatch.setattr(queue, "_db_query", busy)
    manager = player.after_a_restart()
    assert refused
    assert [(it.media_file_id, it.cover_id) for it in manager.queue.snapshot()] == [(mf, None) for mf in files(node)]
    assert rows(manager) == [cover_of(picture("old"))] * 2


def test_a_queue_keeps_no_picture_its_files_wear_no_more(node, player):
    """The sweep asks what a picture is worn by, and the queue shows none that
    no file wears."""
    node.album("LP", picture("old"), picture("shared"))
    node.album("Other", picture("shared"))
    _scan()
    for mf in files(node):
        show(mf)
    manager = player.queue("LP")
    manager._persist_queue()
    remove(node, "LP")
    assert kept(node, "old", "shared") == {"shared"}
    for m in (manager, player.after_a_restart()):
        m.rebind_files()
        assert [t["cover_id"] for t in m.playlist()["tracks"]] == [None, None]


def test_a_held_track_s_slot_is_shown_with_its_album_s_cover(node, player):
    """Its file lies at an HQPlayer: the album's local copy has the picture,
    whichever of its files has it."""
    from playback import queue
    node.album("LP", None, picture("red"), tracks=3)
    _scan()
    for mf in files(node):
        show(mf)
    assert worn(node) == [NONE, cover_of(picture("red")), NONE]
    node.cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('Box') RETURNING id")
    endpoint = node.cur.fetchone()[0]
    try:
        node.cur.execute("""
            WITH held AS (INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id)
                          SELECT av.album_id, '/box', 'hqplayer', %s FROM album_variants av LIMIT 1 RETURNING id)
            INSERT INTO hqp_library_files (album_variant_id, track_id, hqp_path, file_format, duration_seconds)
            SELECT held.id, mf.track_id, '/box/' || mf.id, 'FLAC', 1 FROM held, media_files mf RETURNING id""", (endpoint,))
        held = [r[0] for r in node.cur.fetchall()]
        manager = player.queue("LP")
        manager.queue.replace(list(queue.items_for_hqp_ids(held).values()))
        assert [it.cover_id for it in manager.queue.snapshot()] == [cover_of(picture("red"))] * 3
        node.cur.execute("DELETE FROM covers WHERE id = %s", (cover_of(picture("red")),))
        node.cur.execute("UPDATE albums SET cover_url = 'https://coverartarchive.org/front'")
        assert [(t["cover_id"], t["cover_url"]) for t in manager.playlist()["tracks"]] \
            == [(None, "https://coverartarchive.org/front")] * 3
    finally:
        node.cur.execute("DELETE FROM album_variants WHERE hqp_endpoint_id = %s", (endpoint,))
        node.cur.execute("DELETE FROM hqp_endpoints WHERE id = %s", (endpoint,))


def test_a_renderer_is_given_the_cover_its_track_wears_as_it_is_handed_over(node, player, monkeypatch):
    from playback import dlna_backend
    from streaming import service
    folder = node.album("LP", picture("old"))
    _scan()
    for mf in files(node):
        show(mf)
    manager = player.queue("LP")
    for f in sorted(folder.glob("*.flac")):
        embed(f, picture("new"))
    _scan()
    for mf in files(node):
        show(mf)
    given = []
    proxy = SimpleNamespace(blob_token_for=lambda key: None, art_url=lambda token, host: f"http://{host}/art/{token}",
                            register_blob=lambda key, data, mime: given.append((key, mime)) or "token")
    monkeypatch.setattr(service, "ensure_proxy", lambda: proxy)
    monkeypatch.setattr(dlna_backend, "media_host", lambda peer: "node.test")
    renderer = SimpleNamespace(_queue=manager.queue, _peer_host="renderer.test", _art_misses=set(),
                               _load_cover_jpeg=dlna_backend.DlnaBackend._load_cover_jpeg, _fetch_cover_jpeg=None)
    url = asyncio.run(dlna_backend.DlnaBackend._art_url(renderer, manager.queue.item_at(1)))
    assert (url, given) == ("http://node.test/art/token", [(cover_of(picture("new")), "image/jpeg")])


# ── the update ───────────────────────────────────────────────────────────────

def test_the_first_walk_that_hands_in_sleeves_has_only_what_moved_looked_for(node):
    """Every sleeve is new to it, and a library of 40 000 files is not opened
    again for that."""
    pictures = {n: picture(n) for n in ("same", "changed", "removed", "better", "embedded")}
    for name in ("same", "changed", "removed", "better"):
        (node.album(name, tracks=1) / "folder.jpg").write_bytes(pictures[name])
    node.album("embedded", pictures["embedded"], tracks=1)
    (node.root / "embedded" / "cover.jpg").write_bytes(picture("beside it"))
    node.album("came", tracks=1)
    _scan()
    for mf in files(node):
        show(mf)
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE file_path LIKE '%%/came/%%'", (NONE,))
    node.cur.execute("DELETE FROM library_pictures")
    node.cur.execute("UPDATE library_folders SET pictures_seen_rev = 1")

    (node.root / "changed" / "folder.jpg").write_bytes(picture("another"))
    (node.root / "removed" / "folder.jpg").unlink()
    (node.root / "better" / "cover.jpg").write_bytes(picture("better still"))
    (node.root / "came" / "cover.jpg").write_bytes(picture("came"))
    _scan()
    assert {n: worn(node, n) for n in pictures} == {
        "same": [cover_of(pictures["same"])], "embedded": [cover_of(pictures["embedded"])],
        "changed": [None], "removed": [None], "better": [None]}
    assert worn(node, "came") == [None]
    assert kept(node, *pictures) == set(pictures)       # that walk doubts a whole library: it takes nothing away


def test_the_delta_has_what_was_said_of_an_unread_disk_looked_for_again(node, monkeypatch):
    """On the node as the older code left it: cover_processed_at was filled in
    by nothing, so it is empty beside the good covers too."""
    delta = (Path(covers.__file__).parents[1] / "desktop/migrations/139_cover_follows_disk.sql").read_text()
    names = ("none", "front", "lastfm", "written", "replaced", "kept", "sleeve")
    for name in names[:-1]:
        node.album(name, picture(name))
    (node.album("sleeve") / "cover.jpg").write_bytes(picture("sleeve"))
    _scan()
    for name in names:
        show(files(node, name)[0])
    with get_db_context() as db:
        front = covers.ingest_cover(db, picture("front of the archive"), "external", f"caa:{uuid.uuid4()}")
        image = covers.ingest_cover(db, picture("an image of Last.fm's"), "external", "lastfm:Artist/Album")
    before = {name: worn(node, name) for name in names}
    # a tag editor wrote one file; the album was replaced by files of older days
    embed(node.root / "written" / "02.flac", picture("another"))
    for f in ("01.flac", "02.flac"):
        embed(node.root / "replaced" / f, picture("another"))
        os.utime(node.root / "replaced" / f, (1_500_000_000, 1_500_000_000))
    with monkeypatch.context() as older:
        older.setattr(covers, "let_go", lambda db, cover_ids: 0)
        _scan()
    assert worn(node, "replaced") == [None, None]
    for name in ("written", "replaced"):            # the older scan left them what they wore
        for mf, cover in zip(files(node, name), before[name]):
            node.cur.execute("UPDATE media_files SET cover_id = %s WHERE id = %s", (cover, mf))
    node.cur.execute("ALTER TABLE media_files ADD COLUMN cover_processed_at timestamptz")
    node.cur.execute("CREATE INDEX idx_media_files_cover_pending ON media_files(id) WHERE cover_processed_at IS NULL")
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE file_path LIKE '%%/none/%%'", (NONE,))
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE file_path LIKE '%%/front/%%'", (str(front),))
    node.cur.execute("UPDATE media_files SET cover_id = %s WHERE file_path LIKE '%%/lastfm/%%'", (str(image),))
    for _ in range(2):                      # a node that ran it runs it again
        node.cur.execute(delta)
        assert {name: worn(node, name) for name in names} == {
            "none": [None] * 2, "front": [None] * 2, "lastfm": [None] * 2, "written": [before["written"][0], None],
            "replaced": [None] * 2, "kept": before["kept"], "sleeve": before["sleeve"]}
    node.cur.execute("SELECT count(*) FROM information_schema.columns "
                     "WHERE table_name = 'media_files' AND column_name = 'cover_processed_at'")
    assert node.cur.fetchone()[0] == 0
    node.cur.execute("SELECT count(*) FILTER (WHERE id = %s), count(*) FILTER (WHERE id = %s) FROM covers",
                     (str(front), str(image)))
    assert node.cur.fetchone() == (1, 0)                # the archive's stays, Last.fm's is gone
    show(files(node, "front")[0])
    assert worn(node, "front") == [cover_of(picture("front"))] * 2      # the file's own, never looked at before


# ── the archive ──────────────────────────────────────────────────────────────

def test_the_archive_is_asked_where_the_disk_has_none_with_nothing_held(node, monkeypatch):
    """No connection and no thread waits for it, the front is every file's
    whose disk has none, and one this node has is not asked for again."""
    node.album("LP")
    node.album("LP II")
    _scan()
    mf = files(node)[0]
    assert show(mf).status_code == 404 and node.asked == []
    group = str(uuid.uuid4())
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s", (group,))         # the canon binds it later
    held = []

    def front(url):
        held.append(node.held())
        return 200, "image/jpeg", picture("front")
    node.archive = front
    assert show(mf).status_code == 200
    assert held == [0] and len(node.asked) == 1
    assert worn(node, "LP/") == [cover_of(picture("front"))] * 2 and worn(node, "LP II/") == [None, None]

    node.archive = lambda url: pytest.fail("asked again")
    covers_route._art_cache.clear()
    assert show(files(node, "LP II/")[0]).status_code == 200
    assert worn(node) == [cover_of(picture("front"))] * 4


# ── the route ────────────────────────────────────────────────────────────────

def test_a_page_of_tiles_is_one_look_of_the_copy(node, monkeypatch):
    node.album("LP", picture("red"), tracks=12)
    _scan()
    opened, real_read = [], covers.extract_embedded_cover
    monkeypatch.setattr(covers, "extract_embedded_cover", lambda p: (opened.append(p.name), real_read(p))[1])

    async def page():
        return await asyncio.gather(*(covers_route.get_cover_by_media(mf) for mf in files(node)))
    assert {r.status_code for r in asyncio.run(page())} == {200}
    assert sorted(opened) == [f"{n:02}.flac" for n in range(1, 13)]     # each file once
    assert not covers_route._looks


def test_a_copy_of_thousands_is_looked_at_as_it_is_shown(node, monkeypatch):
    node.album("Loose", tracks=5)
    _scan()
    monkeypatch.setattr(covers, "LOOK_FILES_MAX", 2)
    last = files(node)[-1]
    assert covers.look_on_disk(get_db_context, last)[last] == covers.SENTINEL_COVER_ID
    assert worn(node).count(None) == 3 and worn(node)[-1] == NONE


def test_tiles_of_one_long_copy_shown_at_once_each_get_their_cover(node, monkeypatch):
    """The first tile's look may be of another part of it."""
    red = picture("red")
    node.album("Loose", red, tracks=7)
    _scan()
    monkeypatch.setattr(covers, "LOOK_FILES_MAX", 2)

    async def page():
        return await asyncio.gather(*(covers_route.get_cover_by_media(mf) for mf in files(node)))
    assert [r.status_code for r in asyncio.run(page())] == [200] * 7
    assert worn(node) == [cover_of(red)] * 7


def test_a_tile_that_comes_as_a_look_without_it_ends_has_one_of_its_own(monkeypatch):
    """It comes in the very turn of the loop the look ended in: an answer
    that is there already is waited for in no turn at all, and going round for
    it would hold the loop for good."""
    class Looks(dict):
        asked = 0

        def get(self, key):
            self.asked += 1
            assert self.asked < 20, "the loop goes round"
            return super().get(key)
    monkeypatch.setattr(covers_route, "_looks", Looks())

    async def lane(look, sessions, media_file_id):
        return {media_file_id: covers.SENTINEL_COVER_ID}
    monkeypatch.setattr(covers_route, "in_looks_lane", lane)

    async def later(turns):
        for _ in range(turns):
            await asyncio.sleep(0)
        return await covers_route._looked_for(2, 7)

    async def page(turns):
        return await asyncio.gather(covers_route._looked_for(1, 7), later(turns))
    for turns in range(5):
        assert asyncio.run(page(turns)) == [NONE, NONE]


def test_a_look_that_failed_is_said_once_and_the_next_one_looks(node, monkeypatch, caplog):
    node.album("LP", picture("red"))
    _scan()

    async def page():
        return await asyncio.gather(*(covers_route.get_cover_by_media(mf) for mf in files(node)),
                                    return_exceptions=True)
    with monkeypatch.context() as m:
        m.setattr(covers, "ingest_cover", lambda *a, **kw: 1 / 0)
        assert {a.status_code for a in asyncio.run(page())} == {500}
    assert [r.message for r in caplog.records if r.levelname == "ERROR"] != []
    assert not covers_route._looks
    assert {a.status_code for a in asyncio.run(page())} == {200}


def test_a_look_that_ended_meanwhile_is_the_answer(node):
    node.album("LP", picture("red"))
    _scan()
    first, second = files(node)
    covers.look_on_disk(get_db_context, first)
    assert covers.look_on_disk(get_db_context, second) == {second: uuid.UUID(worn(node)[1])}


def test_past_the_bound_a_look_is_deferred(node, monkeypatch):
    node.album("LP", picture("red"))
    _scan()
    monkeypatch.setattr(covers_route, "_LOOKS_MAX", 0)
    answer = show(files(node)[0])
    assert (answer.status_code, answer.headers["cache-control"]) == (404, "public, max-age=60")


def test_the_loop_goes_on_while_a_disk_is_waited_for(node, monkeypatch):
    node.album("LP", picture("red"))
    _scan()
    waiting, go = threading.Event(), threading.Event()
    real = covers.extract_embedded_cover

    def slow(path):
        waiting.set()
        assert go.wait(10)
        return real(path)
    monkeypatch.setattr(covers, "extract_embedded_cover", slow)
    first, _ = files(node)

    async def run():
        asked = asyncio.create_task(covers_route.get_cover_by_media(first))
        await asyncio.to_thread(waiting.wait, 10)
        held = node.held()
        asked.cancel()                          # the browser went: what was asked for comes all the same
        go.set()
        while covers_route._looks:
            await asyncio.sleep(0.01)
        return held
    assert asyncio.run(run()) == 0
    assert None not in worn(node)


def test_what_a_file_wears_is_asked_each_time_and_a_picture_is_kept_for_good(node):
    folder = node.album("LP", picture("red"))
    _scan()
    mf = files(node)[0]
    first = show(mf)
    assert first.headers["cache-control"] == "private, no-cache"
    again = show(mf, if_none_match=first.headers["etag"])
    assert (again.status_code, again.body, again.headers["etag"]) == (304, b"", first.headers["etag"])
    embed(folder / "01.flac", picture("blue"))
    _scan()
    assert show(mf, if_none_match=first.headers["etag"]).status_code == 200
    kept = asyncio.run(covers_route.get_cover(worn(node)[0]))
    assert kept.status_code == 200 and "immutable" in kept.headers["cache-control"]
    for wrong in ("z" * 36, str(uuid.uuid4())):
        with pytest.raises(covers_route.HTTPException) as refused:
            asyncio.run(covers_route.get_cover(wrong))
        assert refused.value.status_code == 404
    with pytest.raises(covers_route.HTTPException):
        show(2**31 - 1)


# ── the shared pool ──────────────────────────────────────────────────────────

def test_with_every_connection_in_use_covers_are_served_and_a_listen_is_written(node, monkeypatch):
    from playback import tracker
    node.album("LP", picture("red"))
    _scan()
    shared = pools.ThreadedConnectionPool(1, 1, node.dsn)
    monkeypatch.setattr(db_pool, "_pool", shared)
    monkeypatch.setattr(db_pool, "_lane_pools", dict(node.lanes))
    shared.getconn()
    with pytest.raises(pools.PoolError):
        db_pool.db_query_one("SELECT 1 AS x")
    assert show(files(node)[0]).status_code == 200
    written, seen = threading.Event(), []

    def write():
        seen.append(db_pool.db_query_one("SELECT 1 AS x"))
        written.set()
    tracker.hand_over(write)
    assert written.wait(10) and seen == [{"x": 1}]
    shared.closeall()


def test_the_writer_s_connection_that_died_at_rest_is_replaced(node):
    got = []

    def twice():
        got.append(db_pool.db_query_one("SELECT pg_backend_pid() AS pid")["pid"])
        node.cur.execute("SELECT pg_terminate_backend(%s)", (got[0],))
        got.append(db_pool.db_query_one("SELECT pg_backend_pid() AS pid")["pid"])
    t = threading.Thread(target=db_pool.run_on_lane, args=("listen", twice))
    t.start()
    t.join(20)
    assert len(got) == 2 and got[0] != got[1]
