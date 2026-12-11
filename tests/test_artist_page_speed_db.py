"""The artist page's cost (ARTIST-PAGE-SPEED-1, B-410), each fix held to the
page it gave before:

- the similar tiles read their artists' owned performances once, and ask a
  tile's cover and file only of an artist in them — the tiles, their owned
  flags, covers, files and order as the per-row reads gave them;
- the ListenBrainz sums read the artist's own tracks — the albums' and the
  popular tracks' counts as the whole library's sums gave them;
- the discography sync reads which groups have a tracklist, and which are
  held elsewhere, for the artist's whole missing set at once;
- the `artist` event names the pages it answers ({ids}, or {all} for an end
  that answers no one page), and a page re-reads on its own word alone;
- the route reads the person's saved album order itself;
- Various Artists (MusicBrainz's special-purpose MBID) has a page of his owned
  compilations: no shelf read or synced, no neighbours, no Last.fm ask.

On a real PostgreSQL built from the migrations — the module's scratch
database; the event's word and the page's filter are pure logic, the latter
under Node. Skipped without a cluster (or Node)."""

import asyncio
import json
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from test_artist_kin_db import _page, lib  # noqa: E402,F401  (the planted library)

VA_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
SENTINEL_COVER = "00000000-0000-0000-0000-000000000000"

# The tile's per-row reads before B-410 (routers/artists._SIMILAR_TILE at
# 141706ca): every tile asked its cover, its fallback cover and its file of
# every track its artist has
_PER_ROW_TILE = """
    (SELECT mf.cover_id::text FROM media_files mf
       JOIN tracks t ON t.id = mf.track_id
       JOIN track_artists ta ON ta.track_id = t.id
      WHERE ta.artist_id = a.id AND mf.cover_id IS NOT NULL LIMIT 1) AS cover_id,
    CASE WHEN NOT EXISTS (SELECT 1 FROM media_files mfc
                            JOIN track_artists tac ON tac.track_id = mfc.track_id
                           WHERE tac.artist_id = a.id AND mfc.cover_id IS NOT NULL)
         THEN (SELECT al.cover_url FROM owned_files f
                 JOIN album_variants av ON av.id = f.album_variant_id
                 JOIN albums al ON al.id = av.album_id
                 JOIN track_artists ta ON ta.track_id = f.track_id
                WHERE ta.artist_id = a.id AND al.cover_url IS NOT NULL LIMIT 1) END AS cover_url,
    (SELECT mf2.id FROM media_files mf2
       JOIN tracks t2 ON t2.id = mf2.track_id
       JOIN track_artists ta2 ON ta2.track_id = t2.id AND ta2.role = 'primary'
      WHERE ta2.artist_id = a.id LIMIT 1) AS media_file_id"""


def _per_row(lib, ids: list) -> dict:
    """{id: (owned, performs, cover_id, cover_url, media_file_id)} by the
    per-row rule and reads."""
    from sql_queries import ARTIST_OWNED
    lib.cur.execute(f"""SELECT a.id::text, {ARTIST_OWNED},
                               EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                                        WHERE ta.artist_id = a.id),
                               {_PER_ROW_TILE}
                          FROM artists a WHERE a.id = ANY(%s::uuid[])""", (ids,))
    return {r[0]: r[1:] for r in lib.cur.fetchall()}


def _phantom_tracks(lib, aid: str, n: int) -> None:
    """`n` tracks of his on a phantom tracklist: no file of them here."""
    album = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Phantom')", (album,))
    for k in range(n):
        tid = str(uuid.uuid4())
        lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"phantom {k}"))
        lib.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (tid, aid))
        lib.cur.execute("INSERT INTO album_tracks (album_id, track_id, position) "
                        "VALUES (%s, %s, %s)", (album, tid, k + 1))


def _neighbours(lib) -> dict:
    """One artist of each way to stand in a tile: {kind: id}."""
    from uuid_utils import artist_uuid
    scenes = lib.scenes()
    host = scenes["dub"][0]
    n = {"performer": scenes["dub"][1], "cover_url": scenes["dub"][2]}
    # the performer's files carry a cover; the other's album an external one
    lib.cur.execute("UPDATE media_files SET cover_id = %s WHERE track_id IN "
                    "(SELECT track_id FROM track_artists WHERE artist_id = %s)", (SENTINEL_COVER, n["performer"]))
    lib.cur.execute("UPDATE albums SET cover_url = 'https://example.invalid/c.jpg' WHERE id IN "
                    "(SELECT av.album_id FROM track_artists ta JOIN media_files mf ON mf.track_id = ta.track_id "
                    "JOIN album_variants av ON av.id = mf.album_variant_id WHERE ta.artist_id = %s)",
                    (n["cover_url"],))
    # a guest on an owned file: owned, no file of his own as its primary
    n["guest"] = lib.artist("Guest Spot", "dub", owned=False)
    lib.track(host, "Dub A", "dub", 9, featured=n["guest"])
    # a composer of an owned file, performing on none
    n["composer"] = lib.artist("Wrote It", "dub", owned=False)
    lib.cur.execute("INSERT INTO track_credits (track_id, role, artist_id, source, position) "
                    "SELECT track_id, 'composer', %s, 'tag', 0 FROM track_artists WHERE artist_id = %s LIMIT 1",
                    (n["composer"], host))
    # MusicBrainz credits him on an owned album's current group
    n["credited"] = lib.artist("Credited Only", "dub", owned=False)
    group = str(uuid.uuid4())
    lib.cur.execute("SELECT av.album_id FROM track_artists ta JOIN media_files mf ON mf.track_id = ta.track_id "
                    "JOIN album_variants av ON av.id = mf.album_variant_id WHERE ta.artist_id = %s LIMIT 1",
                    (scenes["bop"][0],))
    album = lib.cur.fetchone()[0]
    lib.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (group, album))
    lib.cur.execute("INSERT INTO album_credits (album_id, release_group, position, name, mbid, artist_id) "
                    "VALUES (%s, %s, 0, 'Credited Only', %s, %s)", (album, group, str(uuid.uuid4()), n["credited"]))
    # a phantom of many tracks, none here
    n["phantom"] = lib.artist("Far Phantom", "dub", owned=False)
    _phantom_tracks(lib, n["phantom"], 12)
    # a bare name: no track, no MusicBrainz row — no tile
    n["bare"] = str(artist_uuid("Bare Name"))
    lib.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Bare Name')", (n["bare"],))
    return {"seed": scenes["kraut"][0], **n}


def test_the_tiles_of_ours_read_as_the_per_row_rule_did(lib):
    n = _neighbours(lib)
    seed = n.pop("seed")
    for position, kin in enumerate(n.values(), start=1):
        lib.cur.execute("INSERT INTO artist_kin (artist_id, kin_artist_id, reason, side, score, position) "
                        "VALUES (%s, %s, 'genres', 'outward', 0.5, %s)", (seed, kin, position))
    tiles = _page(seed)["similar_artists"]
    rule = _per_row(lib, list(n.values()))
    assert {t["id"] for t in tiles} == set(n.values()) - {n["bare"]}
    for t in tiles:
        owned, _performs, cover_id, cover_url, media_file_id = rule[t["id"]]
        assert (t["is_owned"], t["cover_id"], t["cover_url"], t["media_file_id"]) == (
            owned, cover_id, cover_url, media_file_id), t["name"]
    # owned first (a credit is owning), each group in the table's order
    assert [t["id"] for t in tiles] == [n[k] for k in ("performer", "cover_url", "guest", "composer",
                                                       "credited", "phantom")]
    assert [t["is_owned"] for t in tiles] == [True] * 5 + [False]
    assert tiles[0]["cover_id"] == SENTINEL_COVER and tiles[1]["cover_url"]
    assert tiles[2]["media_file_id"] is None and tiles[0]["media_file_id"] is not None


def test_last_fms_tiles_read_as_the_per_row_reads_did_owned_by_performing_alone(lib):
    n = _neighbours(lib)
    seed = n.pop("seed")
    for k, kin in enumerate(n.values()):
        # half of them stored the other way round: the read is symmetric
        pair = (seed, kin) if k % 2 else (kin, seed)
        lib.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                        "VALUES (%s, %s, %s, 'lastfm')", (*pair, 1 - k / 10))
    tiles = _page(seed)["similar_artists"]
    rule = _per_row(lib, list(n.values()))
    assert [t["id"] for t in tiles] == [v for v in n.values() if v != n["bare"]]
    for t in tiles:
        _owned, performs, cover_id, cover_url, media_file_id = rule[t["id"]]
        assert (t["source"], t["is_owned"], t["cover_id"], t["cover_url"], t["media_file_id"]) == (
            "lastfm", performs, cover_id, cover_url, media_file_id), t["name"]
    assert [t["is_owned"] for t in tiles] == [True, True, True, False, False, False]


def _listens(lib, track: str, count: int) -> None:
    recording = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO track_mbids (recording_mbid, track_id) VALUES (%s, %s)", (recording, track))
    lib.cur.execute("INSERT INTO lb_recording (recording_mbid, listen_count, user_count, dump_version) "
                    "VALUES (%s, %s, 1, '20261201-000000')", (recording, count))


def test_the_listenbrainz_sums_are_the_artists_own_as_the_whole_librarys_were(lib):
    from routers.artists import _album_metric
    me = lib.artist("Summed", "dub", tracks=0)
    other = lib.artist("Somebody Else", "dub")
    mine = [lib.track(me, "Summed", "dub", k) for k in range(3)]
    for k, track in enumerate(mine):
        _listens(lib, track, 100 * (k + 1))
    _listens(lib, mine[0], 5)                       # a second recording of the song: the counts sum
    lib.cur.execute("SELECT track_id FROM track_artists WHERE artist_id = %s", (other,))
    for (track,) in lib.cur.fetchall():
        _listens(lib, track, 10_000)                # another artist's hits move nothing here
    # his track on another artist's album too: that album is his (he performs on it) and counts it once
    lib.cur.execute("SELECT mf.album_variant_id FROM media_files mf JOIN track_artists ta ON ta.track_id = mf.track_id "
                    "WHERE ta.artist_id = %s ORDER BY mf.id LIMIT 1", (other,))
    variant = lib.cur.fetchone()[0]
    lib.cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth, "
                    "duration_seconds, track_number, disc_number) VALUES (%s, %s, '/music/x/02.flac', "
                    "44100, 16, 200, 2, 1)", (mine[2], variant))

    page = get_artist_sorted(me, "popularity")
    metrics = {a["title"]: a["metric"] for a in page["albums"]}
    assert metrics == {"Summed 0": _album_metric({"popularity": 105}, "popularity"),
                       "Summed 1": _album_metric({"popularity": 200}, "popularity"),
                       "Summed 2": _album_metric({"popularity": 300}, "popularity"),
                       "Somebody Else 0": _album_metric({"popularity": 10_300}, "popularity")}
    assert [t["title"] for t in page["popular_tracks"]] == ["Summed 2", "Summed 1", "Summed 0"]
    assert page["listenbrainz_used"] is True


def get_artist_sorted(artist: str, sort: str = None) -> dict:
    from routers.artists import get_artist
    return get_artist(artist, sort=sort, mbid=None)


def test_the_route_reads_the_saved_album_order_and_a_named_one_wins(lib):
    from routers.settings import AlbumsSortUpdate, put_albums_sort
    me = lib.artist("Sorted", "dub")
    assert get_artist_sorted(me)["albums_sort"] == "release_year"
    put_albums_sort(AlbumsSortUpdate(sort="a_z"))
    assert get_artist_sorted(me)["albums_sort"] == "a_z"
    assert get_artist_sorted(me, "popularity")["albums_sort"] == "popularity"
    assert get_artist_sorted(me, "no such order")["albums_sort"] == "release_year"


# ─── Various Artists ─────────────────────────────────────────────────────

def _various(lib) -> tuple:
    """Various Artists as the canon holds him — the compilations' credit,
    bound to MusicBrainz's special-purpose MBID — with an owned compilation,
    a phantom one a sync left, a Last.fm neighbour stored, and a control
    artist of the same shape."""
    va = lib.artist("Various Artists", "dub", bound=False)
    lib.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "VALUES (%s, %s, 'overlap_verified')", (VA_MBID, va))
    control = lib.artist("Control Artist", "dub")
    shelves = {}
    for aid in (va, control):
        album = str(uuid.uuid4())
        lib.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Not Here', %s)",
                        (album, str(uuid.uuid4())))
        lib.cur.execute("INSERT INTO album_artists (album_id, artist_id) VALUES (%s, %s)", (album, aid))
        shelves[aid] = album
    lib.cur.execute("INSERT INTO similar_artists (artist_id, similar_artist_id, match_score, source) "
                    "VALUES (%s, %s, 0.9, 'lastfm'), (%s, %s, 0.9, 'lastfm')",
                    (control, va, va, control))
    return va, control, shelves


def test_various_artists_page_is_his_owned_compilations_and_nothing_he_would_fan_out_for(lib, monkeypatch):
    import lastfm
    va, control, _shelves = _various(lib)
    monkeypatch.setattr(lastfm, "_ask", lambda *a: None)       # no road to Last.fm here
    page, other = _page(va), _page(control)
    assert {a["title"] for a in page["albums"]} == {"Various Artists 0", "Various Artists 1", "Various Artists 2"}
    assert page["new_albums"] == [] and page["new_albums_stale"] is False
    assert page["discography_pending"] is False
    assert page["similar_artists"] == [] and page["kin_pending"] is False
    # the control artist of the same shape keeps all of it
    assert [a["title"] for a in other["new_albums"]] == ["Not Here"]
    assert [t["id"] for t in other["similar_artists"]] == [va]
    # Last.fm is never due for him, whoever asks
    from sql_queries import ARTIST_BIO_DUE, ARTIST_FULL_OWED, ARTIST_LASTFM_LACKS
    lib.cur.execute("INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data) "
                    "VALUES ('artist', %s, 'lastfm', 'info', '{}'), ('artist', %s, 'lastfm', 'info', '{}')", (va, control))
    lib.cur.execute(f"""SELECT a.id = %(va)s::uuid, {ARTIST_BIO_DUE}, {ARTIST_FULL_OWED}, {ARTIST_LASTFM_LACKS}
                          FROM artists a WHERE a.id IN (%(va)s::uuid, %(c)s::uuid) ORDER BY 1""",
                    {"va": va, "c": control})
    assert lib.cur.fetchall() == [(False, True, True, True, True, True), (True, False, False, False, False, False)]
    from sql_queries import LASTFM_TOP_SET
    lib.cur.execute(f"SELECT artist_id::text FROM ({LASTFM_TOP_SET}) top")
    top = {r[0] for r in lib.cur.fetchall()}
    assert control in top and va not in top


def test_a_various_artists_page_owning_nothing_starts_no_list_of_ours(lib, monkeypatch):
    import artist_kin
    import lastfm
    monkeypatch.setattr(lastfm, "_ask", lambda *a: None)
    monkeypatch.setattr(artist_kin, "ask_page", lambda artist_id: pytest.fail("asked a list for him"))
    va = lib.artist("Various Artists", "dub", owned=False, bound=False)
    lib.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')",
                    (VA_MBID, va))
    _phantom_tracks(lib, va, 3)
    page = _page(va)
    assert page["kin_pending"] is False and page["similar_artists"] == [] and page["albums"] == []


def test_various_artists_shelf_is_never_synced_and_what_a_sync_left_stays(lib):
    from discography import stale_canonized_artists, sync_artist_discography
    va, control, shelves = _various(lib)
    assert sync_artist_discography(va, "Various Artists")["status"] == "no_shelf"
    lib.cur.execute("SELECT last_album_sync FROM artists WHERE id = %s", (va,))
    assert lib.cur.fetchone() == (None,)
    lib.cur.execute("SELECT count(*) FROM album_artists WHERE album_id = %s", (shelves[va],))
    assert lib.cur.fetchone() == (1,)
    ids = [r["id"] for r in stale_canonized_artists()]
    assert va not in ids and control in ids


# ─── the discography's set reads ─────────────────────────────────────────

def test_the_groups_with_a_tracklist_are_read_for_the_whole_set_in_batches(lib, monkeypatch):
    import db_pool
    from discography import _with_tracklist
    monkeypatch.setattr(db_pool, "ID_BATCH", 2)
    groups = [str(uuid.uuid4()) for _ in range(5)]
    for k, group in enumerate(groups):
        album = str(uuid.uuid4())
        lib.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, %s, %s)",
                        (album, f"G{k}", group))
        if k % 2 == 0:
            _phantom_tracks_on(lib, album)
    absent = str(uuid.uuid4())
    assert _with_tracklist(groups + [absent]) == {groups[0], groups[2], groups[4]}
    assert _with_tracklist([]) == set()


def _phantom_tracks_on(lib, album: str) -> None:
    tid = str(uuid.uuid4())
    lib.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'listed')", (tid,))
    lib.cur.execute("INSERT INTO album_tracks (album_id, track_id, position) VALUES (%s, %s, 1)",
                    (album, tid))


# ─── the event's word ────────────────────────────────────────────────────

class _Loop:
    def call_soon_threadsafe(self, fn):
        fn()


def test_the_word_names_the_pages_it_answers_or_all_and_is_said_once():
    from routers import artists
    evt = threading.Event()
    stream = artists.artist_sse_register(evt, _Loop())
    try:
        assert artists.artist_word(stream) is None
        artists.wake_artist_clients(["b", "A"])     # an id in a URL's case is the page's own
        artists.wake_artist_clients(["a"])
        assert evt.is_set()
        assert artists.artist_word(stream) == {"ids": ["a", "b"]}
        assert artists.artist_word(stream) is None
        artists.wake_artist_clients(["a"])
        artists.wake_artist_clients(artists.EVERY_PAGE)
        assert artists.artist_word(stream) == {"all": True}
        artists.wake_artist_clients([str(k) for k in range(artists._ARTIST_WORD_MAX + 1)])
        assert artists.artist_word(stream) == {"all": True}
    finally:
        artists.artist_sse_unregister(stream)
    artists.wake_artist_clients(["a"])          # a stream gone is owed nothing
    assert stream.owed == set()


def test_each_connection_is_owed_its_own_word():
    from routers import artists
    loop = asyncio.new_event_loop()
    try:
        one, two = (artists.artist_sse_register(asyncio.Event(), loop) for _ in range(2))
        artists.wake_artist_clients(["x"])
        assert artists.artist_word(one) == {"ids": ["x"]} == artists.artist_word(two)
    finally:
        artists.artist_sse_unregister(one)
        artists.artist_sse_unregister(two)
        loop.close()


# ─── the page's filter, under Node ───────────────────────────────────────

NODE = shutil.which("node")


def _js_block(source: str, start: str, end: str) -> str:
    at = source.index(start)
    return source[at:source.index(end, at)]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_page_reads_again_on_its_own_word_and_the_stream_hands_the_word_on():
    shell = (REPO / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
    player = (REPO / "backend" / "static" / "player.js").read_text(encoding="utf-8")
    said = _js_block(shell, "function pageSaid(", "\n  }\n") + "\n  }\n"
    branch = _js_block(player, "} else if (msg.t === 'artist') {", "} else if (msg.t === 'notice') {")
    script = f"""'use strict';
{said}
const out = [];
const window = {{ dispatchEvent: e => out.push(e) }};
class CustomEvent {{ constructor(type, init) {{ this.type = type; this.detail = init && init.detail; }} }}
const msg = {{ t: 'artist', d: {{ ids: ['a1'] }} }};
if (false) {{
{branch}}}
console.log(JSON.stringify({{
  mine: pageSaid({{ ids: ['a1', 'g2'] }}, 'g2'),
  upper: pageSaid({{ ids: ['a1', 'g2'] }}, 'G2'),
  other: pageSaid({{ ids: ['a1'] }}, 'g2'),
  all: pageSaid({{ all: true }}, 'g2'),
  nothing: pageSaid(undefined, 'g2'),
  empty: pageSaid({{}}, 'g2'),
  dispatched: out.map(e => [e.type, e.detail]),
}}));"""
    run = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got == {"mine": True, "upper": True, "other": False, "all": True, "nothing": False, "empty": False,
                   "dispatched": [["sautium:artist-changed", {"ids": ["a1"]}]]}
