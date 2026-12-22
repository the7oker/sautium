"""PHOTO-ID-1 (B-484): an artist's photo by identifier (backend/artist_photo.py).

The MBID his owned tracks credit wears the row's photo; MusicBrainz's link to
that MBID's Deezer artist page names the picture (`mb_link`), the search's
namesake whose catalogue holds his albums where there is none
(`catalogue_overlap`, owned before listened before the phantom layer). What
decided a pick is kept with it; the library's word marks a pick whose input
moved, and the next showing has it picked again — by the route's one
worker, never on a plain showing of a settled photo.

PHOTO-LIVE-1 (B-328): the photo is kept as its address alone — the MD5
Deezer's image store files it under — and the route answers with a redirect
to Deezer's CDN; the photos stored before go once (db_migrate's
`artist_photo_live_v1`), a kept pick asking its address alone.

PHOTO-MB-1 (B-554): an empty list of Deezer's is asked for twice before it is
believed, a settled none is picked again a week on, and no pick waits for
MusicBrainz: its link, when it comes, is compared with the page worn.

Deezer and MusicBrainz are fakes at the node's doors to them (deezer_photos
._get, artist_photo._picture_bytes, tests/mb_fakes.FakeMusicBrainz), built on
Deezer's recorded answers; the database is real (conftest.scratch_dsn)."""

import asyncio
import io
import json
import logging
import random
import re
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import artist_photo  # noqa: E402
import deezer_photos  # noqa: E402
import mb_answers  # noqa: E402
from deezer_photos import Found  # noqa: E402
from tests.mb_fakes import FakeMusicBrainz, Library, Slice, drain, mbid, slice_fed  # noqa: E402

FR = "c2cd5413-40cd-4840-b1ad-5b762acfb085"     # Space, the French disco group
LV = "63134699-ca51-464b-816d-3f32efd4a093"     # Space, the Liverpool band
FR_PAGE, FR_SILHOUETTE_PAGE, LV_PAGE = 159967712, 159967642, 7766
# The silhouette's address, as the API answers for a page with no picture
SILHOUETTE = "https://cdn-images.dzcdn.net/images/artist//1000x1000-000000-80-0-0.jpg"
DUMP = "20261121-002203"
# The route's answers: a settled photo's redirect, one served while its pick
# is due, no photo once settled, none yet (the cooldown holds the source, or
# as a row left due reads), none yet with its pick asked for
REDIRECT_KEPT, REDIRECT_DUE = "private, max-age=86400", "private, max-age=60"
NONE_SETTLED, NONE_YET, NONE_COMING = "public, max-age=300", "public, max-age=60", "no-store"

# Deezer's answer to artist/27 (2026-12-21), its picture's fields as recorded
RECORDED_ARTIST = {
    "id": 27, "name": "Daft Punk", "link": "https://www.deezer.com/artist/27",
    "picture": "https://api.deezer.com/artist/27/image",
    "picture_small": "https://cdn-images.dzcdn.net/images/artist/638e69b9caaf9f9f3f8826febea7b543/56x56-000000-80-0-0.jpg",
    "picture_medium": "https://cdn-images.dzcdn.net/images/artist/638e69b9caaf9f9f3f8826febea7b543/250x250-000000-80-0-0.jpg",
    "picture_big": "https://cdn-images.dzcdn.net/images/artist/638e69b9caaf9f9f3f8826febea7b543/500x500-000000-80-0-0.jpg",
    "picture_xl": "https://cdn-images.dzcdn.net/images/artist/638e69b9caaf9f9f3f8826febea7b543/1000x1000-000000-80-0-0.jpg",
    "nb_album": 38, "nb_fan": 5262103, "radio": True, "type": "artist"}


def md5(page: int) -> str:
    return f"{page:032x}"


class FakeDeezer:
    """Deezer's public API as deezer_photos reads it: artists by id, the
    name search, each artist's albums; every request and picture fetch
    recorded."""

    def __init__(self):
        self.artists, self.search, self.albums = {}, {}, {}
        self.gone: set = set()          # artists Deezer answers "no data" for, catalogue too
        self.empties: dict = {}         # a request -> how many times it is answered with an empty list
        self.asked: list = []
        self.pictures: list = []

    def add(self, id_, name, fans, albums=(), picture=True):
        """An artist page; his picture's address has the recorded shape,
        the MD5 his id (`md5`)."""
        pic = (f"https://cdn-images.dzcdn.net/images/artist/{md5(id_)}/1000x1000-000000-80-0-0.jpg"
               if picture else SILHOUETTE)
        self.artists[id_] = {"id": id_, "name": name, "nb_fan": fans, "picture_xl": pic}
        self.search.setdefault(name, []).append(id_)
        self.albums[id_] = [{"title": t} for t in albums]

    def get(self, url, params):
        if url == deezer_photos._SEARCH_URL:
            self.asked.append(f"search:{params['q']}")
            if self._empty(f"search:{params['q']}"):
                return {"data": [], "total": 0}
            return {"data": [dict(self.artists[i]) for i in self.search.get(params["q"], [])]}
        m = re.fullmatch(r"https://api\.deezer\.com/artist/(\d+)(/albums)?", url)
        self.asked.append(f"artist/{m.group(1)}{m.group(2) or ''}")
        i = int(m.group(1))
        if i not in self.artists or i in self.gone:
            raise deezer_photos.NoData(url)
        if m.group(2) and self._empty(self.asked[-1]):
            return {"data": [], "total": 0}
        return {"data": self.albums[i]} if m.group(2) else dict(self.artists[i])

    def _empty(self, request) -> bool:
        left = self.empties.get(request, 0)
        self.empties[request] = max(0, left - 1)
        return left > 0

    def picture_bytes(self, url):
        """An image of its own per URL — noise, so no two share a
        perceptual hash."""
        from PIL import Image
        self.pictures.append(url)
        rnd = random.Random(url)
        img = Image.frombytes("RGB", (32, 32), bytes(rnd.getrandbits(8) for _ in range(32 * 32 * 3)))
        out = io.BytesIO()
        img.save(out, "PNG")
        return out.getvalue()

    def calls(self):
        out, self.asked, self.pictures = self.asked + self.pictures, [], []
        return out


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node of slices (mb_fakes.slice_fed); `dump()` makes it a dump node.
    Deezer faked, the route's worker unpaced and its state fresh."""
    from routers import covers as covers_route
    import psycopg2.extensions

    class Cursor(psycopg2.extensions.cursor):
        """A cursor the test hangs its fakes and ids on."""
    conn, pool, engine = slice_fed(scratch_dsn, monkeypatch)
    cur = conn.cursor(cursor_factory=Cursor)
    cur.execute("TRUNCATE artist_photo_bindings, artist_photo_picks, mb_url, mb_l_artist_url, "
                "mb_l_release_url, mbws_artist_urls, listening_history CASCADE")
    cur.execute("DELETE FROM covers WHERE id <> '00000000-0000-0000-0000-000000000000'")
    cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.url_filter'")
    deezer = FakeDeezer()
    monkeypatch.setattr(deezer_photos, "_get", deezer.get)
    monkeypatch.setattr(artist_photo, "_picture_bytes", deezer.picture_bytes)
    monkeypatch.setattr(covers_route, "_PHOTO_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    monkeypatch.setattr(covers_route, "_photo_worker", None)
    monkeypatch.setattr(covers_route, "_photo_loop", None)
    cur.deezer = deezer
    cur.slice = Slice(cur)
    yield cur
    conn.close()
    pool.closeall()
    engine.dispose()


def _dump(cur, rev=2):
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', %s::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (f'"{DUMP}"',))
    if rev:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.url_filter', %s::jsonb) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (str(rev),))


_url_ids = iter(range(50_000, 60_000))


def _link(cur, artist_mb_id: int, url: str):
    """MusicBrainz's URL relationship of an artist, as the dump keeps it."""
    uid = next(_url_ids)
    cur.execute("INSERT INTO mb_url (id, gid, url) VALUES (%s, %s, %s)", (uid, mbid(), url))
    cur.execute("INSERT INTO mb_l_artist_url (id, link, entity0, entity1) VALUES (%s, 1, %s, %s)",
                (uid, artist_mb_id, uid))


def _owned_album(cur, lib, credit_id, title, tracks, namesake):
    """An owned album of `lib` whose recordings MusicBrainz credits to
    `credit_id`, the canon's namesake for it `namesake`."""
    from uuid_utils import track_uuid
    rg = mbid()
    recs = [mbid() for _ in tracks]
    group = cur.slice.release_group(rg, title, credit_id)
    cur.slice.release(mbid(), title, group, credit_id, [(t, 1000 * s, r) for (t, s), r in zip(tracks, recs)])
    album = lib.album(title, tracks)
    for (t, _), r in zip(tracks, recs):
        cur.execute("UPDATE media_files SET recording_mbid = %s WHERE track_id = %s",
                    (r, str(track_uuid(t, lib.name))))
    cur.execute("UPDATE album_artists SET mbid = %s WHERE album_id = %s", (namesake, album))
    cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (rg, album))
    return album, rg


def _phantom_album(cur, artist_id, title, namesake=None):
    """A tracklist the phantom layer holds: no file of it here."""
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, %s, %s)", (album, title, mbid()))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role, mbid) VALUES (%s, %s, 'primary', %s)",
                (album, artist_id, namesake))
    for pos in (1, 2):
        track = str(uuid.uuid4())
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, f"{title} {pos}"))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (track, artist_id))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) VALUES (%s, %s, 1, %s)",
                    (album, track, pos))
    return album


def _space(cur, links=True):
    """His Space: the French group's albums on his shelf, the Liverpool
    band's three in the phantom layer, both MBIDs on the one name's row;
    MusicBrainz links the French MBID to its two Deezer pages (one of them
    the silhouette) and the Liverpool MBID to its own."""
    s = cur.slice
    fr, lv = s.artist(FR, "Space"), s.artist(LV, "Space")
    cur.fr_credit, cur.lv_credit = s.credit((fr, "Space")), s.credit((lv, "Space"))
    lib = Library(cur, "Space")
    for m in (FR, LV):
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (m, lib.id))
    cur.magic_fly = _owned_album(cur, lib, cur.fr_credit, "Magic Fly",
                                 [("Magic Fly", 300), ("Tango in Space", 280), ("Ballad for Space Lovers", 250)],
                                 FR)
    for title in ("Spiders", "Tin Planet", "Suburban Rock 'n' Roll"):
        _phantom_album(cur, lib.id, title, LV)
    if links:
        _link(cur, fr, f"https://www.deezer.com/artist/{FR_SILHOUETTE_PAGE}")
        _link(cur, fr, f"https://www.deezer.com/fr/artist/{FR_PAGE}")
        _link(cur, fr, "https://officialspaceband.bandcamp.com/")
        _link(cur, lv, f"https://www.deezer.com/artist/{LV_PAGE}")
    d = cur.deezer
    d.add(LV_PAGE, "Space", 6188, albums=("Spiders", "Tin Planet", "Suburban Rock 'n' Roll"))
    d.add(FR_PAGE, "Space", 2883, albums=("Magic Fly", "Deliverance", "Just Blue"))
    d.add(FR_SILHOUETTE_PAGE, "Space", 351, albums=("Magic Fly",), picture=False)
    cur.lib, cur.fr_mb, cur.lv_mb = lib, fr, lv
    return lib


async def _picked():
    """What the pages asked for is done."""
    from routers import covers as covers_route
    while covers_route._photo_worker is not None and not covers_route._photo_worker.done():
        await covers_route._photo_worker


def _view(artist_id, shown="tile"):
    """A page shows the photo: asked, picked where it is due, and what the
    route answers then."""
    from routers import covers as covers_route

    async def shown_and_picked():
        await covers_route.get_artist_photo(artist_id, shown=shown)
        await _picked()
        return covers_route._serve_photo(covers_route._photo_state(artist_id))
    return asyncio.run(shown_and_picked())


def _sent_to(resp, page, kept=REDIRECT_KEPT):
    """The route sent the browser to Deezer's picture of `page`, kept a day
    (a minute while its pick is due), with no referrer."""
    return (resp.status_code, resp.headers["location"], resp.headers["cache-control"],
            resp.headers["referrer-policy"], resp.body) == (
        302, deezer_photos.picture_url(md5(page)), kept, "no-referrer", b"")


def _none(resp, kept=NONE_SETTLED):
    return (resp.status_code, resp.headers["cache-control"], resp.body) == (404, kept, b"")


def _one(cur, sql, *args):
    cur.execute(sql, args)
    return cur.fetchone()


def _pick(cur, artist_id):
    return _one(cur, "SELECT mbid::text, provider_artist_id, owned_mbids::text[], owned_albums::text[], moved "
                     "FROM artist_photo_picks WHERE artist_id = %s", artist_id)


def _bindings(cur):
    cur.execute("SELECT COALESCE(mbid::text, 'row'), provider_artist_id, matcher::text "
                "FROM artist_photo_bindings ORDER BY 1")
    return cur.fetchall()


def _photo(cur, artist_id):
    """The MD5 of the picture the row wears, None for none."""
    row = _one(cur, "SELECT encode(picture, 'hex') FROM artist_photo_picks WHERE artist_id = %s", artist_id)
    return row[0] if row else None


def _stored(cur):
    """Covers the artist photos' lane stored: none, ever, since B-328."""
    return _one(cur, "SELECT count(*) FROM covers WHERE source_path LIKE 'artist-photo:%%'")[0]


# ── the link ─────────────────────────────────────────────────────────────────

def test_space_wears_the_french_groups_picture_by_its_musicbrainz_link(node):
    """B-484's case end to end: the row holds both namesakes and the phantom
    layer names the Liverpool band most; his owned tracks credit the French
    MBID, whose MusicBrainz link names Deezer's 159967712 — no search, no
    catalogue, the silhouette page passed over. The browser is sent to the
    picture on Deezer's CDN; the node keeps its MD5, the picture read once
    for the silhouette's test and never stored. Shown again: the same
    redirect from one lookup, Deezer never reached."""
    lib = _space(node)
    _dump(node)
    assert _sent_to(_view(lib.id, shown="page"), FR_PAGE)
    assert node.deezer.calls() == [f"artist/{FR_SILHOUETTE_PAGE}", f"artist/{FR_PAGE}",
                                   node.deezer.artists[FR_PAGE]["picture_xl"]]
    assert _bindings(node) == [(FR, FR_PAGE, "mb_link")]
    assert _pick(node, lib.id) == (FR, FR_PAGE, [FR, ], None, False)
    assert _photo(node, lib.id) == md5(FR_PAGE) and _stored(node) == 0

    assert _sent_to(_view(lib.id), FR_PAGE)
    assert node.deezer.calls() == []


def test_two_pages_for_one_mbid_a_real_picture_then_the_most_fans_then_the_lower_id(node, monkeypatch):
    d = node.deezer
    d.add(11, "X", 9000, picture=False)
    d.add(12, "X", 10)
    d.add(13, "X", 10)
    d.add(14, "X", 500)
    assert deezer_photos.pick_linked([11, 12, 13])["id"] == 12
    assert deezer_photos.pick_linked([11, 12, 14])["id"] == 14
    assert deezer_photos.pick_linked([11])["id"] == 11          # the silhouette's page: no picture
    assert deezer_photos.picture(d.artists[11]) is None
    assert deezer_photos.picture({"picture_xl": "https://e-cdns-images.dzcdn.net/images/artist//1000x1000.jpg"}) is None
    assert deezer_photos.pick_linked([999]) is None             # Deezer has no such artist


def test_a_picture_is_kept_as_its_md5_and_shown_from_the_cdns_one_name(caplog):
    """The recorded answer's picture is its MD5; the address the browser is
    sent to is the CDN's current name (the one image host the page's policy
    allows) at picture_xl's size, under the older name too. An address of
    no shape the CDN answers with is no picture, said in the log."""
    import csp
    assert deezer_photos.picture(RECORDED_ARTIST) == "638e69b9caaf9f9f3f8826febea7b543"
    assert deezer_photos.picture_url("638e69b9caaf9f9f3f8826febea7b543") == RECORDED_ARTIST["picture_xl"]
    older = {"picture_xl": RECORDED_ARTIST["picture_xl"].replace("cdn-images", "e-cdns-images")}
    assert deezer_photos.picture(older) == "638e69b9caaf9f9f3f8826febea7b543"
    assert deezer_photos.picture({"picture_big": RECORDED_ARTIST["picture_big"]}) == \
        "638e69b9caaf9f9f3f8826febea7b543"
    for odd in ("https://images.example.com/artist/638e69b9caaf9f9f3f8826febea7b543/1000x1000.jpg",
                RECORDED_ARTIST["picture_xl"].replace("https://", "http://"),
                RECORDED_ARTIST["picture_xl"] + "?x=1",
                RECORDED_ARTIST["picture_xl"].replace("dzcdn.net", "dzcdn.net.example.com")):
        assert deezer_photos.picture({"id": 27, "picture_xl": odd}) is None
    assert "a picture address of no known shape" in caplog.text
    assert deezer_photos.picture_url("0" * 32).startswith(deezer_photos.IMAGE_HOST + "/")
    directives = dict(d.split(" ", 1) for d in csp.POLICY.split("; "))
    assert directives["img-src"] == f"'self' {deezer_photos.IMAGE_HOST}"


def test_deezer_artist_pages_are_read_with_or_without_a_locale():
    read = deezer_photos.deezer_artist_id
    assert read("https://www.deezer.com/artist/159967712") == 159967712
    assert read("https://www.deezer.com/fr/artist/159967712") == 159967712
    assert read("http://deezer.com/pt-br/artist/27/") == 27
    assert read("https://www.deezer.com/album/302127") is None
    assert read("https://www.deezer.com/artist/27/top_track") is None
    assert read("https://evil.example/?u=https://www.deezer.com/artist/1") is None
    assert read("https://www.deezer.com/artist/" + "9" * 19) is None       # past a bigint


# ── the tiers ────────────────────────────────────────────────────────────────

def test_an_mbid_with_no_deezer_link_is_picked_by_the_tiers_and_a_link_that_comes_is_compared(node):
    """No link: the search, its namesakes weighed by his albums — the French
    MBID's own (the canon gave the Liverpool band's to the other MBID, so
    they are no evidence here). The overlap names its matcher and keeps the
    owned albums it read. A link MusicBrainz gives later to the page he wears
    is adopted, Deezer asked nothing; one to another page marks the pick."""
    lib = _space(node, links=False)
    _dump(node)
    assert _sent_to(_view(lib.id), FR_PAGE)
    calls = node.deezer.calls()
    assert calls[0] == "search:Space" and f"artist/{FR_PAGE}/albums" in calls
    assert _bindings(node) == [(FR, FR_PAGE, "catalogue_overlap")]
    assert _pick(node, lib.id) == (FR, FR_PAGE, [FR], [node.magic_fly[1]], False)

    assert artist_photo.recheck() == 0
    _link(node, node.fr_mb, f"https://www.deezer.com/artist/{FR_PAGE}")
    assert artist_photo.recheck() == 0
    assert _bindings(node) == [(FR, FR_PAGE, "mb_link")]
    assert _pick(node, lib.id) == (FR, FR_PAGE, [FR], None, False)      # as a pick by the link is kept
    assert _sent_to(_view(lib.id), FR_PAGE) and node.deezer.calls() == []

    node.execute("UPDATE artist_photo_picks SET provider_artist_id = %s, linked_ids = '{}'", (LV_PAGE,))
    assert artist_photo.recheck() == 1
    assert _pick(node, lib.id)[4] is True
    assert _sent_to(_view(lib.id), FR_PAGE)
    assert node.deezer.calls() == [f"artist/{FR_PAGE}"]          # the same picture: not read again


def test_a_row_with_no_mbid_is_bound_to_its_row_by_owned_albums_before_the_phantom_layer(node):
    """With no MBID the tiers decide alone: the Liverpool band's catalogue
    holds three of the phantom layer's albums, the French group's the one he
    owns — owned first, so the French group."""
    lib = Library(node, "Space")
    lib.album("Magic Fly", [("Magic Fly", 300)])
    for title in ("Spiders", "Tin Planet", "Suburban Rock 'n' Roll"):
        _phantom_album(node, lib.id, title)
    d = node.deezer
    d.add(LV_PAGE, "Space", 6188, albums=("Spiders", "Tin Planet", "Suburban Rock 'n' Roll"))
    d.add(FR_PAGE, "Space", 2883, albums=("Magic Fly",))
    assert _sent_to(_view(lib.id), FR_PAGE)
    assert _bindings(node) == [("row", FR_PAGE, "catalogue_overlap")]
    assert _pick(node, lib.id)[:2] == (None, FR_PAGE)


def test_a_name_with_one_namesake_is_worn_and_never_bound(node):
    lib = Library(node, "Unique Name")
    lib.album("Only Album", [("Only Song", 300)])
    node.deezer.add(5, "Unique Name", 40)
    assert _sent_to(_view(lib.id), 5)
    assert node.deezer.calls() == ["search:Unique Name", node.deezer.artists[5]["picture_xl"]]   # unweighed
    assert _bindings(node) == []
    assert _pick(node, lib.id)[1] == 5


# ── the re-check ─────────────────────────────────────────────────────────────

def test_a_scan_that_trades_one_namesakes_albums_for_the_others_marks_the_pick_and_the_next_view_picks_again(node):
    lib = _space(node)
    _dump(node)
    assert _sent_to(_view(lib.id), FR_PAGE)
    node.deezer.calls()
    # the scan: the French album's files gone, a Liverpool album's come
    node.execute("DELETE FROM media_files WHERE album_variant_id IN "
                 "(SELECT id FROM album_variants WHERE album_id = %s)", (node.magic_fly[0],))
    _owned_album(node, lib, node.lv_credit, "Spiders Live", [("Neighbourhood", 230), ("Female of the Species", 200)], LV)
    assert artist_photo.recheck() == 1
    assert _pick(node, lib.id)[4] is True
    assert node.deezer.calls() == []                            # marked, nothing fetched

    assert _sent_to(_view(lib.id), LV_PAGE)
    assert node.deezer.calls() == [f"artist/{LV_PAGE}", node.deezer.artists[LV_PAGE]["picture_xl"]]
    assert _pick(node, lib.id) == (LV, LV_PAGE, [LV], None, False)
    assert _photo(node, lib.id) == md5(LV_PAGE)
    assert sorted(_bindings(node)) == [(LV, LV_PAGE, "mb_link"), (FR, FR_PAGE, "mb_link")]
    assert artist_photo.recheck() == 0


def test_a_scan_that_changes_nothing_relevant_marks_nothing(node):
    lib = _space(node)
    _dump(node)
    _view(lib.id)
    node.deezer.calls()
    _owned_album(node, lib, node.fr_credit, "Deliverance", [("Deliverance", 320)], FR)   # more of the same MBID
    other = Library(node, "Someone Else")
    other.album("Theirs", [("Their Song", 200)])
    assert artist_photo.recheck() == 0
    assert _sent_to(_view(lib.id), FR_PAGE)
    assert node.deezer.calls() == []


def test_a_photo_the_provider_lost_stays_on_a_row_of_one_mbid_and_goes_on_a_row_of_namesakes(node):
    """Deezer has lost the French group's picture since it was picked (its
    page answers the silhouette). On the row of both namesakes the photo
    worn goes — whose face it is the evidence no longer says: none, kept
    five minutes. On a row of one MBID it is his: it stays (replaced, never
    removed), and the browser is sent to the address it had."""
    lib = _space(node)
    _dump(node)
    _view(lib.id)
    node.deezer.artists[FR_PAGE]["picture_xl"] = SILHOUETTE
    node.execute("UPDATE artist_photo_picks SET moved = TRUE")
    node.deezer.calls()
    assert _none(_view(lib.id))
    assert _photo(node, lib.id) is None and _pick(node, lib.id)[:2] == (FR, None)

    node.execute("DELETE FROM artist_mbids WHERE mbid = %s", (LV,))
    node.execute("UPDATE artist_photo_picks SET moved = TRUE, provider_artist_id = %s, picture = decode(%s, 'hex')",
                 (FR_PAGE, md5(FR_PAGE)))
    assert _sent_to(_view(lib.id), FR_PAGE)
    assert _photo(node, lib.id) == md5(FR_PAGE) and _pick(node, lib.id)[:2] == (FR, FR_PAGE)
    assert node.deezer.calls() == [f"artist/{FR_SILHOUETTE_PAGE}", f"artist/{FR_PAGE}"] * 2


def test_a_link_deezer_lost_falls_back_to_the_search_and_is_not_marked_again(node):
    """MusicBrainz links the French MBID to a page Deezer no longer has, and
    the Liverpool band's catalogue answers "no data" too: the search, by the
    French album he owns — and the re-check, which reads the same link, marks
    nothing, event after event."""
    lib = _space(node, links=False)
    _dump(node)
    _link(node, node.fr_mb, "https://www.deezer.com/artist/424242")
    node.deezer.gone.add(LV_PAGE)
    assert _sent_to(_view(lib.id), FR_PAGE)
    assert node.deezer.calls()[:2] == ["artist/424242", "search:Space"]
    assert _bindings(node) == [(FR, FR_PAGE, "catalogue_overlap")]
    assert artist_photo.recheck() == 0 and artist_photo.recheck() == 0


def test_no_page_waits_for_the_source(node, monkeypatch):
    """While Deezer answers slowly for one artist, every photo a page shows is
    answered at once: a marked pick's by the photo it wears, kept a minute, a
    row never picked and one that owes its address (B-328's step) by "not
    yet", which no browser keeps — and each comes, said once on the stream,
    with no other showing."""
    import threading
    from routers import covers as covers_route
    from routers.covers import get_artist_photo
    import routers.settings as settings_router
    lib = _space(node)
    _dump(node)
    _view(lib.id)
    owed, fresh, slow = Library(node, "Owed"), Library(node, "Fresh"), Library(node, "Slow")
    node.deezer.add(5, "Owed", 40)
    node.deezer.add(6, "Fresh", 40)
    node.deezer.add(7, "Slow", 40)
    node.deezer.add(FR_PAGE, "Space", 2883, albums=("Magic Fly",))
    node.deezer.artists[FR_PAGE]["picture_xl"] = node.deezer.artists[5]["picture_xl"].replace(md5(5), md5(8))
    node.execute("UPDATE artist_photo_picks SET moved = TRUE")
    node.execute("INSERT INTO artist_photo_picks (artist_id, provider_artist_id, owned_mbids) "
                 "VALUES (%s, 5, '{}')", (owed.id,))
    node.deezer.calls()
    words = []
    monkeypatch.setattr(settings_router, "tell_photos", words.append)
    asked, go = threading.Event(), threading.Event()
    real = node.deezer.get

    def slowly(url, params):
        asked.set()
        assert go.wait(10)
        return real(url, params)
    monkeypatch.setattr(deezer_photos, "_get", slowly)

    async def page():
        await get_artist_photo(slow.id, shown="tile")
        await asyncio.to_thread(asked.wait, 10)
        out = [await get_artist_photo(i, shown="tile") for i in (lib.id, fresh.id, owed.id)]
        assert not go.is_set()
        go.set()
        await _picked()
        return out, [covers_route._serve_photo(covers_route._photo_state(i))
                     for i in (slow.id, lib.id, fresh.id, owed.id)]
    (marked, never, owes), after = asyncio.run(page())
    assert _sent_to(marked, FR_PAGE, kept=REDIRECT_DUE)
    assert _none(never, NONE_COMING) and _none(owes, NONE_COMING)
    assert [_sent_to(r, p) for r, p in zip(after, (7, 8, 6, 5))] == [True] * 4
    assert words == [{slow.id: md5(7)}, {lib.id: md5(8)}, {fresh.id: md5(6)}, {owed.id: md5(5)}]
    assert node.deezer.calls().count("artist/5") == 1           # the address alone, no search
    assert not [c for c in node.deezer.asked if c == "search:Owed"]


def test_a_silhouette_served_under_a_pictures_own_address_is_no_picture(node, monkeypatch):
    """Deezer serves its silhouette under an address of its own too (one
    linked page of 53 read on the master's copy): the bytes, read once in
    memory, tell — the row wears none, and nothing of the picture is kept.
    An image that does not decode is no face either."""
    import covers
    lib = _space(node)
    _dump(node)
    url = node.deezer.artists[FR_PAGE]["picture_xl"]
    monkeypatch.setattr(artist_photo, "SILHOUETTE_PHASH",
                        covers.perceptual_hash(node.deezer.picture_bytes(url)) ^ 0b101)   # 2 bits off
    node.deezer.calls()
    assert _none(_view(lib.id))
    assert node.deezer.calls()[-1] == url
    assert _photo(node, lib.id) is None and _pick(node, lib.id)[:2] == (FR, None)
    assert _stored(node) == 0

    monkeypatch.setattr(artist_photo, "_picture_bytes", lambda url: b"<html>not an image</html>")
    node.execute("UPDATE artist_photo_picks SET moved = TRUE")
    assert _none(_view(lib.id)) and _photo(node, lib.id) is None


def test_while_the_source_cools_down_a_pick_waits_and_the_worn_photo_is_served(node):
    import api_cooldown
    lib = _space(node)
    _dump(node)
    api_cooldown.arm("deezer", "test")
    assert _none(_view(lib.id), NONE_YET)                       # asked again within a minute
    assert node.deezer.calls() == [] and _pick(node, lib.id) is None


# ── a node of slices: the web service's answer ───────────────────────────────

def _alone(cur, name="Unique Name", page=5, worn=True, sort_name=None):
    """A row of one MBID on his shelf, whose name Deezer's search answers with
    `page` (a picture, unless not `worn`); returns its library and MBID."""
    m = mbid()
    cur.slice.artist(m, name, sort_name=sort_name)
    lib = Library(cur, name)
    lib.album("Only Album", [("Only Song", 300)])
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')", (m, lib.id))
    cur.deezer.add(page, name, 40, picture=worn)
    return lib, m


def _linked_ids(cur, artist_id):
    return _one(cur, "SELECT linked_ids FROM artist_photo_picks WHERE artist_id = %s", artist_id)[0]


def _asked_at(cur, mbid_):
    """The priority MusicBrainz is asked for the MBID at, None: not asked."""
    row = _one(cur, "SELECT priority FROM mbws_queue WHERE kind = 'artist' AND mbid = %s", mbid_)
    return row and row[0]


@pytest.fixture
def words(monkeypatch):
    import routers.settings as settings_router
    said = []
    monkeypatch.setattr(settings_router, "tell_photos", said.append)
    return said


def _shown_then_answered(artist_id, shown="tile", between=lambda: None):
    """A tile shown once, its pick made; then what MusicBrainz is asked is
    answered, and what that has the worker do is done."""
    from routers import covers as covers_route

    async def run():
        await covers_route.get_artist_photo(artist_id, shown=shown)
        await _picked()
        between()
        await asyncio.to_thread(drain)
        await asyncio.sleep(0)
        await _picked()
    asyncio.run(run())


def test_while_musicbrainz_does_not_answer_the_name_brings_the_photo(node, monkeypatch, words):
    """The owner's hour of initials: MusicBrainz answers "busy". The photo is
    picked by the name at its first showing; the pick keeps that the links
    were unknown, the MBID stays queued behind the canon's own asks, and a
    re-check marks nothing."""
    lib, m = _alone(node)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.down = True
    _shown_then_answered(lib.id)
    assert words == [{lib.id: md5(5)}]
    assert node.deezer.calls() == ["search:Unique Name", node.deezer.artists[5]["picture_xl"]]
    assert _linked_ids(node, lib.id) is None and _pick(node, lib.id)[:2] == (m, 5)
    assert _asked_at(node, m) == mb_answers.PRIORITY_DISCOVERY
    assert artist_photo.recheck() == 0
    assert _sent_to(_view(lib.id), 5) and node.deezer.calls() == []


@pytest.mark.parametrize("urls", [[5], [77, 5], []], ids=["his page", "two, his among them", "none"])
def test_a_link_that_agrees_is_adopted_and_deezer_is_asked_nothing(node, monkeypatch, words, urls):
    """... and the pick stands as one made by the link stands (bound by it,
    no more moved by the albums he owns), or, where MusicBrainz links no
    page, as the search's it was."""
    lib, m = _alone(node)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=[f"https://www.deezer.com/artist/{p}" for p in urls])
    _shown_then_answered(lib.id, between=node.deezer.calls)
    assert mb.asked == [("artist", m)]
    assert node.deezer.calls() == [] and words == [{lib.id: md5(5)}]
    assert _linked_ids(node, lib.id) == sorted(urls)
    assert _bindings(node) == ([(m, 5, "mb_link")] if urls else [])
    assert (_pick(node, lib.id)[3] is None) == bool(urls) and _pick(node, lib.id)[4] is False
    assert artist_photo.recheck() == 0


def test_a_link_that_disagrees_replaces_the_photo_at_once_where_the_artist_was_shown(node, monkeypatch, words):
    """The name's one namesake on Deezer is another artist: MusicBrainz's link
    names his own page, and the tile, shown once, wears it at the answer."""
    lib, m = _alone(node)
    node.deezer.add(9, "Unique Name (US)", 3)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=["https://www.deezer.com/artist/9"])
    _shown_then_answered(lib.id, between=node.deezer.calls)
    assert words == [{lib.id: md5(5)}, {lib.id: md5(9)}]
    assert node.deezer.calls() == ["artist/9", node.deezer.artists[9]["picture_xl"]]
    assert _bindings(node) == [(m, 9, "mb_link")] and _linked_ids(node, lib.id) == [9]


def test_a_link_brings_the_photo_of_an_artist_the_name_does_not_find(node, monkeypatch, words):
    lib, m = _alone(node, "Songs: Ohia")
    node.deezer.search["Songs: Ohia"] = []
    node.deezer.add(9, "Jason Molina", 3)
    node.deezer.search["Songs: Ohia"] = [9]             # an answer, and no namesake in it
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Songs: Ohia", urls=["https://www.deezer.com/artist/9"])
    _shown_then_answered(lib.id)
    assert words == [{lib.id: md5(9)}] and _bindings(node) == [(m, 9, "mb_link")]


def test_an_answer_no_page_waits_for_marks_the_pick_alone(node, monkeypatch, words):
    """After a restart nobody is remembered as shown: the contradicted pick is
    marked, Deezer asked nothing, and its next showing picks it again."""
    from routers import covers as covers_route
    lib, m = _alone(node)
    node.deezer.add(9, "Unique Name (US)", 3)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=["https://www.deezer.com/artist/9"])
    _view(lib.id)
    monkeypatch.setattr(covers_route, "_photo_loop", None)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    node.deezer.calls()
    drain()
    assert _pick(node, lib.id)[1::3] == (5, True) and node.deezer.calls() == []
    assert _sent_to(_view(lib.id), 9)


def test_an_answer_after_a_restart_brings_the_photo_to_a_page_that_showed_him_since(node, monkeypatch, words):
    """The pick keeps that its links were unknown: his next showing, a
    settled photo's, asks nothing of anyone — and has the answer replace the
    photo at once."""
    from routers import covers as covers_route
    lib, m = _alone(node)
    node.deezer.add(9, "Unique Name (US)", 3)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=["https://www.deezer.com/artist/9"])
    _view(lib.id)
    monkeypatch.setattr(covers_route, "_photo_loop", None)
    monkeypatch.setattr(covers_route, "_photo_worker", None)
    monkeypatch.setattr(covers_route, "_photo_asks", covers_route._PhotoAsks())
    node.deezer.calls()

    def settled():
        assert node.deezer.calls() == [] and _asked_at(node, m) == mb_answers.PRIORITY_DISCOVERY
    _shown_then_answered(lib.id, between=settled)
    assert words == [{lib.id: md5(5)}, {lib.id: md5(9)}]


def test_an_answer_that_comes_while_he_is_picked_is_compared_too(node, monkeypatch, words):
    """MusicBrainz answers between the pick's reads and its store: its word
    finds no pick to compare, the pick's end finds the answer."""
    lib, m = _alone(node)
    node.deezer.add(9, "Unique Name (US)", 3)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=["https://www.deezer.com/artist/9"])
    real = node.deezer.get

    def answered_meanwhile(url, params):
        drain()
        return real(url, params)
    monkeypatch.setattr(deezer_photos, "_get", answered_meanwhile)
    assert _sent_to(_view(lib.id), 9)
    assert mb.asked == [("artist", m)] and words[-1] == {lib.id: md5(9)}


def test_a_face_the_link_contradicts_gives_way_though_his_own_page_has_no_picture(node, monkeypatch, words):
    """The name chose a namesake's face before the link was known; the page
    MusicBrainz links wears the silhouette. The face worn is not his: the
    initials — while a photo of the linked page itself, lost since, stays."""
    lib, m = _alone(node)
    node.deezer.add(9, "Unique Name (US)", 3, picture=False)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Unique Name", urls=["https://www.deezer.com/artist/9"])
    _shown_then_answered(lib.id)
    assert words == [{lib.id: md5(5)}, {lib.id: None}]
    assert _none(_view(lib.id)) and _bindings(node) == [(m, 9, "mb_link")]

    node.execute("UPDATE artist_photo_picks SET moved = TRUE, provider_artist_id = 9, picture = decode(%s, 'hex')",
                 (md5(9),))
    assert _sent_to(_view(lib.id), 9)


def test_a_row_of_namesakes_does_not_wait_either_its_albums_choose(node, monkeypatch, words):
    """The French album on his shelf chooses the French group's page before
    MusicBrainz answers (B-507: evidence, never the name alone); its link
    agrees. A row with no evidence wears the initials until the link comes."""
    lib = _space(node, links=False)
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(FR, "Space", urls=[f"https://www.deezer.com/artist/{FR_SILHOUETTE_PAGE}",
                                 f"https://www.deezer.com/fr/artist/{FR_PAGE}",
                                 "https://officialspaceband.bandcamp.com/"])

    def picked_by_evidence():
        assert _bindings(node) == [(FR, FR_PAGE, "catalogue_overlap")]
        node.deezer.calls()
    _shown_then_answered(lib.id, between=picked_by_evidence)
    assert words == [{lib.id: md5(FR_PAGE)}] and node.deezer.calls() == []
    assert _bindings(node) == [(FR, FR_PAGE, "mb_link")]
    # the answer keeps the Deezer pages beside the shop's; the Buy link reads the shop's alone
    assert _linked_ids(node, lib.id) == [FR_SILHOUETTE_PAGE, FR_PAGE]
    assert mb_answers.artist(FR)["urls"] == ["https://officialspaceband.bandcamp.com/"]

    words.clear()
    node.execute("TRUNCATE artist_photo_picks, artist_photo_bindings, mbws_answers, mbws_artists CASCADE")
    node.deezer.search["Space"] = [LV_PAGE]
    _shown_then_answered(lib.id, between=lambda: words.append("answered"))
    assert words == ["answered", {lib.id: md5(FR_PAGE)}]


def test_an_opened_artist_with_no_photo_yet_is_asked_of_musicbrainz_first(node, monkeypatch):
    """A tile's ask stands behind the canon's: nothing shown waits for it.
    The person opens the artist: asked first; and so where his tile, shown
    before, left the initials and the link may still bring him a photo."""
    FakeMusicBrainz().install(monkeypatch)
    lib, m = _alone(node)
    node.deezer.search["Unique Name"] = [node.deezer.add(9, "Someone", 3) or 9]
    _view(lib.id)
    assert _asked_at(node, m) == mb_answers.PRIORITY_DISCOVERY
    node.deezer.calls()
    assert _none(_view(lib.id, shown="page"))
    assert _asked_at(node, m) == mb_answers.PRIORITY_PERSON and node.deezer.calls() == []

    other, n = _alone(node, "Another Name", 6)
    _view(other.id, shown="page")
    assert _asked_at(node, n) == mb_answers.PRIORITY_PERSON


def test_an_artist_opened_while_his_tile_is_picked_is_asked_of_musicbrainz_first(node, monkeypatch):
    from routers import covers as covers_route
    FakeMusicBrainz().install(monkeypatch)
    lib, m = _alone(node)
    node.deezer.add(9, "Someone", 3)
    node.deezer.search["Unique Name"] = [9]
    real = node.deezer.get
    loop = {}

    def opened_meanwhile(url, params):
        asyncio.run_coroutine_threadsafe(covers_route.get_artist_photo(lib.id, shown="page"), loop["is"]).result(10)
        assert _asked_at(node, m) == mb_answers.PRIORITY_DISCOVERY
        return real(url, params)
    monkeypatch.setattr(deezer_photos, "_get", opened_meanwhile)

    async def run():
        loop["is"] = asyncio.get_running_loop()
        await covers_route.get_artist_photo(lib.id, shown="tile")
        await _picked()
    asyncio.run(run())
    assert _asked_at(node, m) == mb_answers.PRIORITY_PERSON
    assert node.deezer.calls() == ["search:Unique Name", "artist/9/albums"]     # picked once


def test_an_opened_artist_whose_links_nobody_asked_for_is_asked_of_musicbrainz(node, monkeypatch, words):
    """Picked before the node had its catalogue, as a fresh node's first Home
    is: no search finds him, his page is opened, and the link brings the photo."""
    import mb_backend
    lib, m = _alone(node, "Godspeed You! Black Emperor")
    node.deezer.add(9, "GY!BE", 300_000)
    node.deezer.add(8, "Black Emperor", 1500)
    node.deezer.search["Godspeed You! Black Emperor"] = [8]
    mb = FakeMusicBrainz().install(monkeypatch)
    mb.artist(m, "Godspeed You! Black Emperor", urls=["https://www.deezer.com/artist/9"])
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", False)
    _view(lib.id, shown="page")
    assert _asked_at(node, m) is None
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    _view(lib.id)
    assert _asked_at(node, m) is None                   # a tile of a settled pick asks nothing
    _shown_then_answered(lib.id, shown="page")
    assert words == [{lib.id: md5(9)}] and mb.asked == [("artist", m)]


# ── an empty list, and none ──────────────────────────────────────────────────

def _said(caplog, name):
    return [r.getMessage() for r in caplog.records if r.name in ("artist_photo", "deezer_photos") and repr(name) in
            r.getMessage()]


def test_a_fresh_nodes_first_home_outlives_deezers_empty_lists(node, monkeypatch, caplog, words):
    """B-554's page: the seed's 15 artists, Deezer's recorded answers, and an
    empty list for the first search of three of them. On the owner's node
    Hidden Orchestra and Nala Sinephro wore initials for good, with no line
    in the log. Each is asked once more, behind the rest: they get their
    photos, Mulatu Astatke by his Latin name, and the two Deezer's search does
    not find say why, once."""
    from routers import covers as covers_route
    from uuid_utils import artist_uuid
    import mb_backend
    rec = json.loads((REPO / "tests/fixtures/deezer_first_home.json").read_text(encoding="utf-8"))
    d = node.deezer
    for name, found in rec["search"].items():
        for id_, who, fans, albums in found:
            d.add(id_, who, fans, albums=rec["albums"].get(str(id_), ()))
            d.artists[id_]["nb_album"] = albums
    d.search = {name: [r[0] for r in found] for name, found in rec["search"].items()}
    hiccups = ("Hidden Orchestra", "Nala Sinephro", "Emahoy Tsegué-Maryam Guèbrou")
    d.empties = {f"search:{n}": 1 for n in hiccups}
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", False)   # no catalogue yet: MusicBrainz is not asked
    page = {}
    for name, m, album, latin in rec["home"]:
        page[name] = Library(node, name).id
        node.execute("UPDATE artists SET name_latin = %s WHERE id = %s", (latin, page[name]))
        node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'user')",
                     (m, page[name]))
        _phantom_album(node, page[name], album, m)
        assert page[name] == str(artist_uuid(name))
    caplog.set_level(logging.INFO)

    async def home():
        for artist_id in page.values():
            await covers_route.get_artist_photo(artist_id, shown="tile")
        await _picked()
    asyncio.run(home())
    wears = {name: _photo(node, i) for name, i in page.items()}
    none = {"Emahoy Tsegué-Maryam Guèbrou", "Godspeed You! Black Emperor"}
    assert {n for n, p in wears.items() if p is None} == none
    assert (wears["Hidden Orchestra"], wears["Nala Sinephro"], wears["ሙላቱ አስታጥቄ"]) == (
        md5(995886), md5(130469482), md5(88560))
    assert _bindings(node) == [("67f0c7ca-14e8-47a3-be0e-bd2f2ffe25bb", 88560, "catalogue_overlap")]
    searches = [c.removeprefix("search:") for c in d.asked if c.startswith("search:")]
    names = list(page)
    names.insert(names.index("ሙላቱ አስታጥቄ") + 1, "mulatu astatke")
    assert searches == names + list(hiccups)
    assert [c for c in d.asked if not c.startswith("search:")] == ["artist/88560/albums"]
    for name in none:
        assert len([line for line in _said(caplog, name) if "none — no namesake among the 2" in line]) == 1
    assert "empty list" in _said(caplog, "Hidden Orchestra")[0]
    assert len(words) == 13


def test_an_empty_list_with_nothing_else_asked_for_settles_nothing_and_is_not_asked_again_at_once(
        node, monkeypatch, caplog):
    """Right behind the first a second search would meet the same hiccup. The
    row is left as it was, "not yet" for a minute; a showing within it asks
    nothing, one after it asks once more — and that empty list is believed:
    settled, its reason said."""
    from types import SimpleNamespace
    from routers import covers as covers_route
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(covers_route, "_photo_last_call", 0.0)
    monkeypatch.setattr(covers_route, "time", SimpleNamespace(monotonic=lambda: clock.now))
    caplog.set_level(logging.INFO)
    lib = Library(node, "Nobody There")
    assert _none(_view(lib.id), NONE_YET)
    assert node.deezer.calls() == ["search:Nobody There"] and _pick(node, lib.id) is None
    clock.now += 59
    assert _none(_view(lib.id), NONE_YET) and node.deezer.calls() == []
    clock.now += 2
    assert _none(_view(lib.id))
    assert node.deezer.calls() == ["search:Nobody There"] and _pick(node, lib.id)[1::3] == (None, False)
    assert [line for line in _said(caplog, "Nobody There") if "none — " in line] == [
        "artist photo of 'Nobody There': none — Deezer's search answered nobody"]
    assert _none(_view(lib.id)) and node.deezer.calls() == []


def test_an_empty_catalogue_deezer_counts_albums_in_decides_nothing_the_first_time(node):
    """A row of namesakes, his album in the one namesake's catalogue, which
    comes back empty once: no initials are settled on it, and a second look
    binds the page."""
    lib = _era(node, ERA_JP, ERA_FR)
    node.deezer.search["Era"] = []
    node.deezer.add(ERA_JP_PAGE, "Era", 900, albums=("Kasumi",))
    node.deezer.artists[ERA_JP_PAGE]["nb_album"] = 1
    node.deezer.empties[f"artist/{ERA_JP_PAGE}/albums"] = 1
    assert _none(_view(lib.id), NONE_YET) and _pick(node, lib.id) is None
    from routers import covers as covers_route
    covers_route._photo_asks._empties[lib.id] -= covers_route._EMPTY_APART
    assert _sent_to(_view(lib.id), ERA_JP_PAGE)


@pytest.mark.parametrize("answer", [{}, {"data": None}, {"total": 0}])
def test_an_answer_with_no_list_in_it_is_a_failure_not_nobody(node, monkeypatch, answer):
    lib = Library(node, "Unique Name")
    monkeypatch.setattr(deezer_photos, "_get", lambda url, params: answer)
    assert _none(_view(lib.id), NONE_YET) and _pick(node, lib.id) is None


def test_a_settled_none_is_picked_again_a_week_on_when_shown(node):
    """How a none an empty list settled before 2026-12-22 comes back, no step
    run: it cannot be told from a true one, so each is made again at its
    first showing a week later — a photo worn is not."""
    lib = Library(node, "Hidden Orchestra")
    wears = Library(node, "Unique Name")
    node.deezer.add(995886, "Hidden Orchestra", 12520)
    node.execute("INSERT INTO artist_photo_picks (artist_id, provider_artist_id, picture, owned_mbids, picked_at) "
                 "VALUES (%s, NULL, NULL, '{}', now() - INTERVAL '6 days 23 hours'), "
                 "       (%s, 5, decode(%s, 'hex'), '{}', now() - INTERVAL '1 year')", (lib.id, wears.id, md5(5)))
    assert _none(_view(lib.id)) and _sent_to(_view(wears.id), 5) and node.deezer.calls() == []
    node.execute("UPDATE artist_photo_picks SET picked_at = now() - INTERVAL '7 days 1 hour' WHERE artist_id = %s",
                 (lib.id,))
    assert _sent_to(_view(lib.id), 995886)


@pytest.mark.parametrize("worn, silhouette, why", [
    (False, False, "Deezer artist 5 has no picture"),
    (True, True, "Deezer artist 5's picture is the silhouette")])
def test_a_pick_that_settles_on_none_says_why(node, monkeypatch, caplog, worn, silhouette, why):
    lib, m = _alone(node, worn=worn)
    _dump(node)
    if silhouette:
        import covers
        monkeypatch.setattr(artist_photo, "SILHOUETTE_PHASH", covers.perceptual_hash(
            node.deezer.picture_bytes(node.deezer.artists[5]["picture_xl"])))
    caplog.set_level(logging.INFO)
    assert _none(_view(lib.id))
    assert _said(caplog, "Unique Name") == [f"artist photo of 'Unique Name' for MBID {m}: none — {why}"]


# ── a name in another script: his Latin name ─────────────────────────────────

def _yamashita(cur, **kw):
    lib, m = _alone(cur, "山下達郎", 1, worn=False, **kw)
    cur.deezer.search["山下達郎"] = []
    cur.execute("UPDATE artists SET name_latin = 'shan xia da lang' WHERE id = %s", (lib.id,))
    _dump(cur)
    return lib, m


@pytest.mark.parametrize("known, asked", [
    ({"alias": ("Tatsuro Yamashita", "en", True), "sort_name": "Yamashita, Tatsurō"}, "Tatsuro Yamashita"),
    ({"alias": ("Tats", None, None), "sort_name": "Yamashita, Tatsurō"}, "Tatsurō Yamashita"),
    ({"sort_name": "山下達郎"}, "shan xia da lang")], ids=["alias", "sort name", "transliterated"])
def test_a_name_deezer_does_not_find_is_searched_by_its_latin_form(node, known, asked):
    """MusicBrainz's English alias, else its sort name turned round, else our
    transliteration; the namesake it finds is worn, bound by the album of his
    its catalogue holds."""
    lib, m = _yamashita(node, sort_name=known["sort_name"])
    if "alias" in known:
        node.execute("INSERT INTO mb_artist_alias (id, artist, name, locale, primary_for_locale) "
                     "SELECT 1, id, %s, %s, %s FROM mb_artist WHERE gid = %s", (*known["alias"], m))
    node.deezer.add(9, asked, 500, albums=("Only Album",))
    assert _sent_to(_view(lib.id), 9)
    assert node.deezer.calls() == ["search:山下達郎", f"search:{asked}", "artist/9/albums",
                                   node.deezer.artists[9]["picture_xl"]]
    assert _bindings(node) == [(m, 9, "catalogue_overlap")]


@pytest.mark.parametrize("empty", ["search:Tatsuro Yamashita", "artist/9/albums"])
def test_an_empty_list_for_the_latin_name_is_not_believed_the_first_time_either(node, empty):
    from routers import covers as covers_route
    lib, _ = _yamashita(node, sort_name="Yamashita, Tatsuro")
    node.deezer.add(2, "Tats Yamashita", 9)
    node.deezer.search["山下達郎"] = [2]
    node.deezer.add(9, "Tatsuro Yamashita", 500, albums=("Only Album",))
    node.deezer.artists[9]["nb_album"] = 1
    node.deezer.empties[empty] = 1
    assert _none(_view(lib.id), NONE_YET) and _pick(node, lib.id) is None
    covers_route._photo_asks._empties[lib.id] -= covers_route._EMPTY_APART
    assert _sent_to(_view(lib.id), 9)


def test_the_latin_name_never_brings_a_face_no_album_names(node, caplog):
    """The one namesake of the Latin name holds no album of his: a stranger's
    face is worse than none. A row of namesakes is not searched by it at all."""
    lib, m = _yamashita(node, sort_name="Yamashita, Tatsuro")
    node.deezer.add(2, "Tats Yamashita", 9)
    node.deezer.search["山下達郎"] = [2]
    node.deezer.add(9, "Tatsuro Yamashita", 500, albums=("Elsewhere",))
    caplog.set_level(logging.INFO)
    assert _none(_view(lib.id)) and _bindings(node) == []
    assert "as 'Tatsuro Yamashita', no namesake whose catalogue holds an album of his" in _said(caplog, "山下達郎")[-1]

    node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                 (mbid(), lib.id))
    node.deezer.albums[9] = [{"title": "Only Album"}]
    node.execute("DELETE FROM artist_photo_picks")
    node.deezer.calls()
    assert _none(_view(lib.id)) and "search:Tatsuro Yamashita" not in node.deezer.calls()


def test_the_delta_ages_the_kept_artist_answers_once_and_runs_again_as_a_no_op(node):
    sql = (REPO / "desktop/migrations/122_artist_photo_ids.sql").read_text(encoding="utf-8")
    node.execute("TRUNCATE mbws_answers")
    node.execute("INSERT INTO mbws_answers (kind, mbid, status, target) VALUES "
                 "('artist', %s, 'found', %s), ('release_group', %s, 'found', %s)", (FR, FR, LV, LV))
    node.execute(sql)
    node.execute("SELECT kind::text, answered_at < now() - INTERVAL '30 days' FROM mbws_answers ORDER BY 1")
    assert node.fetchall() == [("artist", True), ("release_group", False)]
    node.execute("SELECT kind::text, answered_at FROM mbws_answers ORDER BY 1")
    once = node.fetchall()
    node.execute(sql)
    node.execute("SELECT kind::text, answered_at FROM mbws_answers ORDER BY 1")
    assert node.fetchall() == once


# ── the dump: its url filter's revision ──────────────────────────────────────

def test_an_older_url_filter_lists_the_url_tables_as_missing_and_the_current_one_does_not(node):
    import mb_dump_load
    s = node.slice
    _link(node, s.artist(mbid(), "Anyone"), "https://anyone.bandcamp.com/")
    node.execute("INSERT INTO mb_l_release_url (id, link, entity0, entity1) VALUES (1, 1, 1, 1)")
    node.execute("ANALYZE mb_url; ANALYZE mb_l_artist_url; ANALYZE mb_l_release_url")
    url_tables = set(mb_dump_load.URL_TABLES)
    _dump(node, rev=None)                                       # a load before the revision was recorded
    assert url_tables <= set(mb_dump_load.missing_tables())
    _dump(node, rev=1)
    assert url_tables <= set(mb_dump_load.missing_tables())
    _dump(node, rev=mb_dump_load.URL_FILTER_REV)
    assert not url_tables & set(mb_dump_load.missing_tables())


def test_an_older_url_filter_falls_back_to_the_tiers_until_the_url_tables_are_read_again(node):
    lib = _space(node)
    _dump(node, rev=1)
    _view(lib.id)
    assert node.deezer.calls()[0] == "search:Space"
    assert _bindings(node) == [(FR, FR_PAGE, "catalogue_overlap")]
    assert _one(node, "SELECT linked_ids FROM artist_photo_picks") == (None,)   # unknown
    assert artist_photo.recheck() == 0
    node.deezer.calls()
    _dump(node, rev=2)                                          # the re-read's end: they name the page worn
    assert artist_photo.recheck() == 0
    _view(lib.id)
    assert node.deezer.calls() == []
    assert _bindings(node) == [(FR, FR_PAGE, "mb_link")]
    assert _one(node, "SELECT linked_ids FROM artist_photo_picks") == ([FR_SILHOUETTE_PAGE, FR_PAGE],)


def test_a_slice_carries_the_bandcamp_pages_alone(node, monkeypatch):
    """The dump keeps Deezer's artist pages for the node's own pick; a slice
    it serves is cut as before, so the blob v4 signed is unchanged."""
    from desktop.p2p import mb_slice_queries as q
    _space(node)
    monkeypatch.setattr(q, "dump_version_file", lambda: DUMP)
    out = q.get_slice_one(node.connection, "Space")
    urls = [r[q.SLICE_TABLES["mb_url"].index("url")] for r in out["tables"]["mb_url"]]
    assert urls == ["https://officialspaceband.bandcamp.com/"]
    assert len(out["tables"]["mb_l_artist_url"]) == 1


# ── the artist page: Era / eRa ───────────────────────────────────────────────

ERA_JP = "e10e6a79-ba96-4c45-bd8a-0655d45f9351"     # progressive rock, Japan
ERA_FR = "881c5eec-ab10-4523-98cc-0abf43900065"     # French new age project (Last.fm's)


def test_a_namesake_split_shows_the_photo_on_the_namesake_it_was_picked_for(node, monkeypatch):
    """Era: his shelf holds more of the Japanese band than of eRa, whom
    Last.fm describes. The photo is the MBID his owned tracks credit most —
    the landing's; eRa's own page shows the initials, and keeps Last.fm's
    similar artists, which are of its MBID."""
    import lastfm
    from routers import artists
    monkeypatch.setattr(lastfm, "ask_page", lambda *a: None)
    s = node.slice
    jp, fr = s.artist(ERA_JP, "Era"), s.artist(ERA_FR, "Era")
    lib = Library(node, "Era")
    for m in (ERA_JP, ERA_FR):
        node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                     (m, lib.id))
    node.execute("UPDATE artists SET lastfm_mbid = %s WHERE id = %s", (ERA_FR, lib.id))
    _owned_album(node, lib, s.credit((jp, "Era")), "Kasumi", [("Kasumi", 600), ("Tsuki", 500)], ERA_JP)
    _owned_album(node, lib, s.credit((fr, "Era")), "Era", [("Ameno", 250)], ERA_FR)
    with __import__("database").get_db_context() as db:
        assert artist_photo.photo_mbid(db, lib.id) == ERA_JP                 # no pick yet: the decided
        db.execute(__import__("sqlalchemy").text(
            "INSERT INTO artist_photo_picks (artist_id, mbid, owned_mbids) VALUES (:a, :m, '{}')"),
            {"a": lib.id, "m": ERA_FR})
        assert artist_photo.photo_mbid(db, lib.id) == ERA_FR                 # settled: what it was picked for
        db.execute(__import__("sqlalchemy").text("DELETE FROM artist_photo_picks"))

    landing = artists.get_artist(lib.id, sort="release_year", mbid=None)
    assert landing["namesake"]["mbid"] == ERA_JP and landing["namesake"]["wears_photo"] is True
    lean = artists.get_artist(lib.id, sort="release_year", mbid=ERA_FR)
    assert lean["namesake"]["mbid"] == ERA_FR and lean["namesake"]["wears_photo"] is False


# ── a row of namesakes with no evidence: the initials (B-507) ────────────────

ERA_PAGE, ERA_OTHER_PAGE, ERA_JP_PAGE = 2401, 4001, 3001     # eRa, a stranger, the Japanese band


def _era(cur, *mbids):
    """His Era: the Japanese band's album on his shelf, credited to its MBID,
    so that one is decided; the row holds `mbids`. A dump node whose
    MusicBrainz links neither MBID to a Deezer page; Deezer's "Era" is eRa,
    whose catalogue holds none of his albums."""
    _dump(cur)
    s = cur.slice
    jp = s.artist(ERA_JP, "Era")
    s.artist(ERA_FR, "Era")
    lib = Library(cur, "Era")
    for m in mbids:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                    (m, lib.id))
    cur.kasumi = _owned_album(cur, lib, s.credit((jp, "Era")), "Kasumi", [("Kasumi", 600), ("Tsuki", 500)],
                              ERA_JP)
    cur.deezer.add(ERA_PAGE, "Era", 377_000, albums=("Ameno", "The Mass"))
    return lib


def test_on_a_row_of_namesakes_a_search_with_no_evidence_wears_the_initials(node):
    """The owner's example: the Japanese band is decided, MusicBrainz links it
    to no Deezer page, and no Deezer "Era" holds his album — eRa, the most
    followed, would wear the row's photo. No one does: the initials, nothing
    bound, no picture fetched; the pick stands, and neither the re-check nor
    the next showing asks again."""
    lib = _era(node, ERA_JP, ERA_FR)
    node.deezer.add(ERA_OTHER_PAGE, "Era", 12, albums=("Elsewhere",))
    assert _none(_view(lib.id))
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_PAGE}/albums", f"artist/{ERA_OTHER_PAGE}/albums"]
    assert _photo(node, lib.id) is None
    assert _pick(node, lib.id) == (ERA_JP, None, [ERA_JP], [node.kasumi[1]], False)
    assert _bindings(node) == []
    assert artist_photo.recheck() == 0
    assert _view(lib.id).status_code == 404 and node.deezer.calls() == []


def test_on_a_row_of_namesakes_a_lone_namesake_is_weighed_by_its_catalogue(node):
    """The search finds one "Era" alone. On a row of one MBID the name alone
    chooses him, unweighed (test_a_name_with_one_namesake_is_worn_and_never
    _bound); on a row of namesakes his catalogue is read: eRa's holds none of
    his albums — the initials; the Japanese band's holds "Kasumi" — its face,
    bound by the overlap."""
    lib = _era(node, ERA_JP, ERA_FR)
    assert _view(lib.id).status_code == 404
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_PAGE}/albums"]
    assert _bindings(node) == []

    node.execute("DELETE FROM artist_photo_picks")              # picked afresh: Deezer's lone "Era" the band
    node.deezer.search["Era"] = []
    node.deezer.add(ERA_JP_PAGE, "Era", 900, albums=("Kasumi",))
    assert _sent_to(_view(lib.id), ERA_JP_PAGE)
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_JP_PAGE}/albums",
                                   node.deezer.artists[ERA_JP_PAGE]["picture_xl"]]
    assert _bindings(node) == [(ERA_JP, ERA_JP_PAGE, "catalogue_overlap")]
    assert _pick(node, lib.id)[:2] == (ERA_JP, ERA_JP_PAGE)


def test_a_row_of_namesakes_with_none_decided_wears_the_initials_too_and_with_no_album_searches_nothing(node):
    """Neither MBID owned nor heard, so none decided: with no album of the row
    to weigh nothing is searched; with the phantom layer's "Kasumi", which no
    Deezer "Era" holds, the search is weighed and chooses no one."""
    _dump(node)
    lib = Library(node, "Era")
    for m in (ERA_JP, ERA_FR):
        node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                     (m, lib.id))
    node.deezer.add(ERA_PAGE, "Era", 377_000, albums=("Ameno", "The Mass"))
    assert _view(lib.id).status_code == 404
    assert node.deezer.calls() == []
    assert _pick(node, lib.id)[:2] == (None, None)

    _phantom_album(node, lib.id, "Kasumi")
    node.execute("DELETE FROM artist_photo_picks")
    assert _view(lib.id).status_code == 404
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_PAGE}/albums"]
    assert _photo(node, lib.id) is None and _bindings(node) == []


def test_a_face_a_search_chose_with_no_evidence_is_marked_once_its_row_holds_namesakes_and_dropped_when_shown(node):
    """The state a pick before B-507 left on a row of namesakes — a face the
    name alone chose, nothing bound — made here the way it still arises: the
    row held the Japanese MBID alone, then gains eRa's. The re-check (each
    start's connect sweep among its events) marks that pick and no other —
    not a namesake row the overlap bound, not a row of one MBID — fetching
    nothing; its next showing drops the face for the initials. Run again,
    the re-check marks nothing, and the showing reads no Deezer."""
    lib = _era(node, ERA_JP)
    assert _sent_to(_view(lib.id), ERA_PAGE)                    # a row of one MBID: the name alone chose eRa
    assert _pick(node, lib.id)[:2] == (ERA_JP, ERA_PAGE) and _bindings(node) == []
    space = _space(node, links=False)                           # a row of namesakes the overlap bound
    assert _sent_to(_view(space.id), FR_PAGE)
    assert _bindings(node) == [(FR, FR_PAGE, "catalogue_overlap")]
    node.deezer.calls()
    assert artist_photo.recheck() == 0

    node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                 (ERA_FR, lib.id))
    assert artist_photo.recheck() == 1
    assert _pick(node, lib.id)[4] is True and _pick(node, space.id)[4] is False
    assert node.deezer.calls() == []                            # marked, nothing fetched

    assert _none(_view(lib.id))
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_PAGE}/albums"]
    assert _photo(node, lib.id) is None
    assert _pick(node, lib.id) == (ERA_JP, None, [ERA_JP], [node.kasumi[1]], False)
    assert artist_photo.recheck() == 0
    assert _none(_view(lib.id)) and node.deezer.calls() == []


def test_on_a_row_of_namesakes_a_face_the_evidence_does_not_name_goes_though_the_page_it_names_has_no_picture(node):
    """eRa's face, chosen by the name alone, is marked once the row holds
    namesakes; at the re-pick his album matches the Japanese band's Deezer
    page, which has no picture. The face worn is not that artist's: the
    initials, the page bound, no picture fetched — and the re-check marks
    nothing again."""
    lib = _era(node, ERA_JP)
    _view(lib.id)
    assert _photo(node, lib.id) == md5(ERA_PAGE)
    node.deezer.add(ERA_JP_PAGE, "Era", 900, albums=("Kasumi",), picture=False)
    node.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                 (ERA_FR, lib.id))
    assert artist_photo.recheck() == 1
    node.deezer.calls()
    assert _view(lib.id).status_code == 404
    assert node.deezer.calls() == ["search:Era", f"artist/{ERA_PAGE}/albums", f"artist/{ERA_JP_PAGE}/albums"]
    assert _photo(node, lib.id) is None
    assert _bindings(node) == [(ERA_JP, ERA_JP_PAGE, "catalogue_overlap")]
    assert artist_photo.recheck() == 0


def test_on_a_row_of_namesakes_a_face_goes_when_no_evidence_names_its_artist_now(node):
    """A face MusicBrainz's link proved is worn while evidence names its
    artist. MusicBrainz adds a page (the pick is marked), Deezer has lost
    every linked page, and no namesake's catalogue holds his album: the next
    pick wears the initials — a row of namesakes wears only what the evidence
    names now — and nothing is bound."""
    lib = _space(node)
    _dump(node)
    _view(lib.id)
    assert _bindings(node) == [(FR, FR_PAGE, "mb_link")]
    _link(node, node.fr_mb, "https://www.deezer.com/artist/424242")
    node.deezer.gone |= {FR_PAGE, FR_SILHOUETTE_PAGE}
    assert artist_photo.recheck() == 1
    assert _none(_view(lib.id))
    assert _photo(node, lib.id) is None and _bindings(node) == []
    assert artist_photo.recheck() == 0


# ── the name key (B-543) ─────────────────────────────────────────────────────

WU_NA, CHEN_YUE = 9674090, 12390056
# Deezer's answer to search/artist?q=巫娜&limit=5 (2026-12-21), in its order:
# her page (the silhouette), then four others — 陈悦 among them, Deezer's
# "similar artist", with more fans than she has
WU_NA_SEARCH = [(WU_NA, "巫娜", 68), (63298, "Jia Peng Fang", 1685), (186104, "Shi Zhi-you", 155),
                (CHEN_YUE, "陈悦", 103), (5407089, "Wang Jian-Min", 29)]


def _wu_na_on(deezer, absent=False):
    for i, name, fans in WU_NA_SEARCH:
        if not (absent and i == WU_NA):
            deezer.add(i, name, fans, picture=i != WU_NA)
    deezer.search["巫娜"] = [i for i, _, _ in WU_NA_SEARCH if not (absent and i == WU_NA)]
    return [dict(deezer.artists[i]) for i in deezer.search["巫娜"]]


@pytest.fixture
def deezer(monkeypatch):
    d = FakeDeezer()
    monkeypatch.setattr(deezer_photos, "_get", d.get)
    return d


def test_names_compare_by_a_key_that_keeps_every_script():
    key = deezer_photos._name_key
    assert key("巫娜") == key("巫娜") and key("巫娜") != key("陈悦")
    assert key("Океан Ельзи") == key("океан ельзи") == key("ОКЕАН  ЕЛЬЗИ")
    assert key("Björk") == key("Bjork") == key("BJÖRK") == key("Bjo\u0308rk")
    assert key("R.E.M.") != key("Rem") and key("M.I.A.") != key("Mia") and key("R.E.M.") == key("R. E. M.")
    assert key("!!!") == key("!!!") and key("!!!") != key("†††") and key("!!!") != key("陈悦")
    match = deezer_photos._titles_match
    assert match("琴心", "琴心") and not match("琴心", "故乡")
    assert match("Ти — моя", "ти моя") and not match("Ти — моя", "Live")
    assert match("Blade Runner", "Blade Runner (Esper Edition MK2)")


def test_wu_na_is_her_own_namesake_and_chen_yue_is_none_of_hers(deezer):
    """The owner's case: the old key read both names as "" — two namesakes,
    and 陈悦 won on followers. Under the name key she is the one namesake:
    the name alone chooses her, unweighed; weighed (a row of namesakes),
    only her catalogue is read."""
    found = _wu_na_on(deezer)
    assert deezer_photos._pick(found, "巫娜", [[], [], []], weigh_lone=False) == Found(found[0])
    assert deezer.calls() == []
    assert deezer_photos._pick(found, "巫娜", [["琴心"], [], []], weigh_lone=True) == Found(found[0])
    assert deezer.calls() == [f"artist/{WU_NA}/albums"]


def test_a_search_with_no_namesake_wears_only_what_his_owned_or_heard_albums_choose(deezer):
    """Deezer without her: four strangers. With no album to weigh, no one —
    and nothing read; with her albums, the first three in the search's order
    are weighed, and none holds one: no one. Jia Peng Fang's catalogue holds
    one generic title her phantom tracklists name: the phantom layer alone
    never chooses a stranger — no one, nothing read; the same title on an
    album she owns or heard chooses him. Where Deezer spells her in pinyin,
    the catalogue holding her album chooses that page, bound as such; so it
    does for a spelling of ours Deezer does not share. A row of namesakes
    wears no stranger: none, nothing read."""
    found = _wu_na_on(deezer, absent=True)
    assert deezer_photos._pick(found, "巫娜", [[], [], []], weigh_lone=False).artist is None
    assert deezer.calls() == []
    assert deezer_photos._pick(found, "巫娜", [["琴心"], [], []], weigh_lone=False).artist is None
    assert deezer.calls() == [f"artist/{i}/albums" for i, _, _ in WU_NA_SEARCH[1:4]]
    deezer.albums[63298] = [{"title": "Meditation"}]
    assert deezer_photos._pick(found, "巫娜", [[], [], ["Meditation"]], weigh_lone=False).artist is None
    assert deezer.calls() == []
    assert deezer_photos._pick(found, "巫娜", [[], ["Meditation"], []], weigh_lone=False) == Found(found[0], by_albums=True)
    deezer.calls()

    deezer.add(555, "Wu Na", 40, albums=("琴心",))
    found = [dict(deezer.artists[i]) for i in (63298, 555, CHEN_YUE)]
    assert deezer_photos._pick(found, "巫娜", [["琴心"], [], []], weigh_lone=False) == Found(found[1], by_albums=True)
    assert deezer_photos._pick(found, "巫娜", [["琴心"], [], []], weigh_lone=True).artist is None
    deezer.calls()

    deezer.add(77, "Simon & Garfunkel", 900_000, albums=("Bridge Over Troubled Water",))
    deezer.add(78, "Paul Simon", 600_000, albums=("Graceland",))
    deezer.search["Simon and Garfunkel"] = [77, 78]
    assert deezer_photos.search_pick("Simon and Garfunkel", [["Bridge Over Troubled Water"]]) == Found(
        deezer.artists[77], by_albums=True)
    assert deezer_photos.search_pick("Simon and Garfunkel").artist is None


def test_vangelis_namesakes_are_weighed_as_before(deezer):
    """B-507's namesakes: three called exactly "Vangelis", the first Deezer
    ranks a stranger with one album. His albums choose the composer; with
    none, the most followed."""
    deezer.add(4001, "Vangelis", 20, albums=("Other",))
    deezer.add(4002, "Vangelis", 209_000, albums=("Blade Runner", "Chariots of Fire"))
    deezer.add(4003, "VANGELIS", 50, albums=("Elsewhere",))
    deezer.search["Vangelis"] = [4001, 4002, 4003]
    assert deezer_photos.search_pick("Vangelis", [["Blade Runner (Esper Edition MK2)"], [], []]) == Found(
        deezer.artists[4002], by_albums=True)
    assert deezer.calls()[1:] == ["artist/4002/albums", "artist/4003/albums", "artist/4001/albums"]
    assert deezer_photos.search_pick("Vangelis") == Found(deezer.artists[4002])


def test_a_name_of_marks_alone_is_a_namesake_of_its_own_text_only(deezer):
    deezer.add(1, "!!!", 50)
    deezer.add(2, "†††", 9000)
    deezer.add(3, "陈悦", 103)
    deezer.search["!!!"] = [2, 3, 1]
    assert deezer_photos.search_pick("!!!") == Found(deezer.artists[1])


def test_wu_na_wears_the_initials_never_chen_yues_face(node):
    """End to end on a row of one name: her own page is the namesake and has
    no picture — the initials; 陈悦's picture is never fetched."""
    lib = Library(node, "巫娜")
    lib.album("琴心", [("琴心", 300)])
    _wu_na_on(node.deezer)
    assert _none(_view(lib.id))
    assert node.deezer.calls() == ["search:巫娜"]
    assert _photo(node, lib.id) is None
    assert _pick(node, lib.id)[:2] == (None, None) and _bindings(node) == []


def _start_once(scratch_dsn, monkeypatch, steps=("artist_photo_fold_v1",)) -> dict:
    """db_migrate.apply_pending at a start, every step of its ledger but
    `steps` taken as done."""
    import db_migrate
    from config import settings
    from urllib.parse import urlparse
    url = urlparse(scratch_dsn)
    with monkeypatch.context() as m:
        for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                               postgres_user=url.username, postgres_password=url.password,
                               postgres_db=url.path.lstrip("/")).items():
            m.setattr(settings, key, value)
        marked = db_migrate._marked
        m.setattr(db_migrate, "_marked", lambda conn, step: (
            marked(conn, step) if step in steps else True))
        return db_migrate.apply_pending()


def _old_node(cur):
    """The schema before B-328 on this database: an artist wore his photo as
    a cover (`artists.photo_cover_id`, as 001 had it) and a pick had no
    address (129 adds the column empty)."""
    cur.execute("ALTER TABLE artists ADD COLUMN IF NOT EXISTS photo_cover_id UUID "
                "REFERENCES covers(id) ON DELETE SET NULL")
    cur.execute("DELETE FROM _schema_migrations WHERE filename IN ('artist_photo_fold_v1', 'artist_photo_live_v1')")


def _stored_face(cur, name):
    import covers
    from database import get_db_context
    with get_db_context() as db:
        return str(covers.ingest_cover(db, cur.deezer.picture_bytes(name), "external", f"artist-photo:{name}"))


def _column(cur):
    return _one(cur, "SELECT count(*) FROM information_schema.columns WHERE table_name = 'artists' "
                     "AND column_name = 'photo_cover_id'")[0]


def test_the_steps_let_go_of_the_stored_faces_and_keep_the_pointers(node, scratch_dsn, monkeypatch):
    """The states a node before B-328 holds, as picks and pins hold them:
    - 巫娜 wears 陈悦's face, a search's pick (PHOTO-SCRIPT-1's case);
    - 窦唯's search found a silhouette: the initials, a search's pick;
    - "!!!", a name the old key read as nothing, wears a search's face;
    - Бумбокс wears a face pinned before PHOTO-ID-1, no pick;
    - Океан Ельзи wears the face MusicBrainz's link names;
    - Björk wears a search's face: plain accented Latin;
    - Portishead wears a face no Deezer artist of his pick names (one the
      provider had no picture to replace with);
    - an album's cover, a file's own picture, and one face a file wears too.
    The fold clears the faces the old key chose (巫娜's, "!!!"'s) and marks
    the searches' picks of such names; then the stored photos go: every face
    cover but the one a file wears too, the column with them; the kept Deezer
    artists (Океан Ельзи's, Björk's) owe their address, Portishead and
    Бумбокс are picked again. Album covers are untouched. Run again, neither
    step finds anything, and a later start runs neither."""
    import covers
    from database import get_db_context
    _old_node(node)
    okean_mbid = mbid()
    rows, faces = {}, {}
    for name in ("巫娜", "窦唯", "!!!", "Бумбокс", "Океан Ельзи", "Björk", "Portishead"):
        rows[name] = Library(node, name).id
        if name == "Portishead":                                # two files, each with its picture
            Library(node, name).album("Dummy", [("Mysterons", 306), ("Sour Times", 254)])
        if name != "窦唯":
            faces[name] = _stored_face(node, name)
    for name, mbid_, worn, searched in (("巫娜", None, CHEN_YUE, True), ("窦唯", None, None, True),
                                         ("!!!", None, 3333, True), ("Океан Ельзи", okean_mbid, 1111, False),
                                         ("Björk", None, 2222, True), ("Portishead", None, None, False)):
        node.execute("INSERT INTO artist_photo_picks (artist_id, mbid, provider_artist_id, owned_mbids, "
                     "owned_albums, linked_ids) VALUES (%s, %s, %s, %s::uuid[], %s::uuid[], %s::bigint[])",
                     (rows[name], mbid_, worn, [okean_mbid] if mbid_ else [],
                      [] if searched else None, None if searched else [1111]))
    node.execute("INSERT INTO artist_photo_bindings (mbid, provider, provider_artist_id, matcher) "
                 "VALUES (%s, 'deezer', 1111, 'mb_link')", (okean_mbid,))
    for name in rows:
        node.execute("UPDATE artists SET photo_cover_id = %s WHERE id = %s",
                     (faces.get(name, str(covers.SENTINEL_COVER_ID)), rows[name]))
    with get_db_context() as db:
        album_art = str(covers.ingest_cover(db, node.deezer.picture_bytes("sleeve"), "external", "/music/a/cover.jpg"))
        own_art = str(covers.ingest_cover(db, node.deezer.picture_bytes("embedded"), "embedded", "/music/a/01.flac"))
    node.execute("UPDATE media_files SET cover_id = %s WHERE id = (SELECT min(id) FROM media_files)", (own_art,))
    node.execute("UPDATE media_files SET cover_id = %s WHERE id = (SELECT max(id) FROM media_files)",
                 (faces["Björk"],))

    out = _start_once(scratch_dsn, monkeypatch, ("artist_photo_fold_v1", "artist_photo_live_v1"))
    assert out["artist_photo_fold"] == {"faces": 2, "picks": 3}
    assert out["artist_photo_live"] == {"covers": 5, "addresses_owed": 2, "picked_again": 2}
    assert _column(node) == 0
    picks = {name: _pick(node, i)[1::3] for name, i in rows.items() if name != "Бумбокс"}
    assert picks == {"巫娜": (None, True), "窦唯": (None, True), "!!!": (None, True),
                     "Океан Ельзи": (1111, False), "Björk": (2222, False), "Portishead": (None, True)}
    assert _pick(node, rows["Бумбокс"]) is None and _stored(node) == 1     # the one a file wears
    for name, face in faces.items():
        assert _one(node, "SELECT count(*) FROM covers WHERE id = %s", face) == ((1,) if name == "Björk" else (0,))
    for kept in (album_art, own_art, str(covers.SENTINEL_COVER_ID)):
        assert _one(node, "SELECT count(*) FROM covers WHERE id = %s", kept) == (1,)
    assert _bindings(node) == [(okean_mbid, 1111, "mb_link")]

    import db_migrate
    import psycopg2
    with get_db_context() as db:
        assert artist_photo.drop_misread_faces(db) == {"faces": 0, "picks": 0}
    conn = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._let_go_stored_photos(conn) == {"covers": 0, "addresses_owed": 2, "picked_again": 0}
        conn.commit()
    finally:
        conn.close()
    again = _start_once(scratch_dsn, monkeypatch, ("artist_photo_fold_v1", "artist_photo_live_v1"))
    assert "artist_photo_fold" not in again and "artist_photo_live" not in again

    # The next showings: Океан Ельзи's address alone (one artist/{id}, the
    # picture read once); Björk's Deezer page is gone, so the pick is marked
    # and she is picked whole in the same showing, by the search; 巫娜 her own page — the initials
    d = node.deezer
    d.add(1111, "Океан Ельзи", 300_000)
    d.add(2222, "Björk", 2_000_000)
    d.gone.add(2222)
    d.add(3333, "Björk", 2_000_000)
    d.search["Björk"].remove(2222)
    _wu_na_on(d)
    d.calls()
    assert _sent_to(_view(rows["Океан Ельзи"]), 1111)
    assert d.calls() == ["artist/1111", d.artists[1111]["picture_xl"]]
    assert _pick(node, rows["Океан Ельзи"])[1::3] == (1111, False) and _photo(node, rows["Океан Ельзи"]) == md5(1111)
    assert _sent_to(_view(rows["Океан Ельзи"]), 1111) and d.calls() == []

    assert _sent_to(_view(rows["Björk"]), 3333)
    assert d.calls() == ["artist/2222", "search:Björk", d.artists[3333]["picture_xl"]]
    assert _pick(node, rows["Björk"])[1::3] == (3333, False)

    assert _none(_view(rows["巫娜"]))
    assert d.calls() == ["search:巫娜"]
    assert _photo(node, rows["巫娜"]) is None and _pick(node, rows["巫娜"])[1::3] == (None, False)


def test_an_address_owed_waits_out_a_rate_limit_and_is_asked_again(node, monkeypatch):
    """A kept pick asks its address behind the throttle and the cooldown: a
    rate limit arms the cooldown and leaves the pick as it was, a transient
    failure too; the next showing asks again."""
    import api_cooldown
    from photo_fetch import RateLimitError, TransientFetchError
    lib = Library(node, "Unique Name")
    node.execute("INSERT INTO artist_photo_picks (artist_id, provider_artist_id, owned_mbids) "
                 "VALUES (%s, 5, '{}')", (lib.id,))
    node.deezer.add(5, "Unique Name", 40)
    real = deezer_photos._get

    def limited(url, params):
        raise RateLimitError("429")
    monkeypatch.setattr(deezer_photos, "_get", limited)
    assert _none(_view(lib.id), NONE_YET)
    assert api_cooldown.cooling_down("deezer")
    api_cooldown.clear("deezer")

    def flaky(url, params):
        raise TransientFetchError("timeout")
    monkeypatch.setattr(deezer_photos, "_get", flaky)
    assert _none(_view(lib.id), NONE_YET)
    assert _one(node, "SELECT provider_artist_id, picture, moved FROM artist_photo_picks") == (5, None, False)

    monkeypatch.setattr(deezer_photos, "_get", real)
    assert _sent_to(_view(lib.id), 5)


def test_the_delta_gives_a_pick_its_address_and_runs_again_as_a_no_op(node):
    import psycopg2
    sql = (REPO / "desktop/migrations/129_artist_photo_live.sql").read_text(encoding="utf-8")
    lib = Library(node, "Unique Name")
    node.execute(sql)
    node.execute(sql)
    node.execute("INSERT INTO artist_photo_picks (artist_id, provider_artist_id, picture, owned_mbids) "
                 "VALUES (%s, 5, decode(%s, 'hex'), '{}')", (lib.id, md5(5)))
    assert _photo(node, lib.id) == md5(5)
    with pytest.raises(psycopg2.errors.CheckViolation):
        node.execute("UPDATE artist_photo_picks SET picture = decode('00ff', 'hex')")


def test_a_spelling_deezer_does_not_share_is_bound_by_the_album_he_owns(node):
    """Through the pick: our "Simon and Garfunkel" is no namesake of Deezer's
    "Simon & Garfunkel", whose catalogue holds the album on his shelf — its
    face, bound to the row by the overlap; Paul Simon, first in the search,
    holds none."""
    lib = Library(node, "Simon and Garfunkel")
    lib.album("Bridge Over Troubled Water", [("The Boxer", 308)])
    d = node.deezer
    d.add(78, "Paul Simon", 600_000, albums=("Graceland",))
    d.add(77, "Simon & Garfunkel", 900_000, albums=("Bridge Over Troubled Water",))
    d.search["Simon and Garfunkel"] = [78, 77]
    assert _sent_to(_view(lib.id), 77)
    assert node.deezer.calls() == ["search:Simon and Garfunkel", "artist/78/albums", "artist/77/albums",
                                   d.artists[77]["picture_xl"]]
    assert _bindings(node) == [("row", 77, "catalogue_overlap")]
    assert _pick(node, lib.id)[:2] == (None, 77)


def test_on_a_row_of_namesakes_a_stranger_his_album_names_is_not_worn(node):
    """Deezer has no "Era" at all, and the stranger it answers holds the
    album he owns: on a row of namesakes no stranger is worn — the initials,
    nothing bound, no catalogue read."""
    lib = _era(node, ERA_JP, ERA_FR)
    node.deezer.add(5100, "Erasure", 800_000, albums=("Kasumi",))
    node.deezer.search["Era"] = [5100]
    node.deezer.calls()
    assert _none(_view(lib.id))
    assert node.deezer.calls() == ["search:Era"]
    assert _photo(node, lib.id) is None and _bindings(node) == []
