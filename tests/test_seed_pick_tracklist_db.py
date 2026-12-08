"""A seed pick's tracklist is MusicBrainz's, written whole (CARRY-BY-ID-1):
the discography run writes it over whatever rows the pick holds — an
imported row, its own mint of another release, a copy's tags of before — for
a pick owned or not, and writes nothing where the rows already are its
places; the seed's import lands a pick's tracklist as the bundle states it,
and a bundle of seed v4's shape (seal columns on its albums and slots) still
imports. On a real PostgreSQL built from the migrations, a node with the
dump (tests/mb_fakes.py) — skipped without a cluster."""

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
from mb_fakes import FakeMusicBrainz, Library, Slice  # noqa: E402

ARTIST = "Nadia Reid"
A = "5a1d0000-0000-4000-8000-000000000101"
RG = "5a1d0000-0000-4000-8000-000000000111"
R = "5a1d0000-0000-4000-8000-000000000121"
REC1 = "5a1d0000-0000-4000-8000-000000000131"
REC2 = "5a1d0000-0000-4000-8000-000000000132"
SEAL = {"author_pubkey": "ab" * 32, "signature": "cd" * 64}


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """A node with the dump: the release group RG of ARTIST, one release of
    two tracks."""
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        cur.execute("TRUNCATE seed_picks")
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"test\"')")
        s = Slice(cur)
        c = s.credit((s.artist(A, ARTIST), ARTIST))
        s.release(R, "Out of My Province", s.release_group(RG, "Out of My Province", c), c,
                  [("Get the Devil Out", 200000, REC1), ("Other Side", 180000, REC2)])
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _bound(cur, artist_id: str) -> None:
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'name_exact')",
                (A, artist_id))


def _pick(cur, album_id: str) -> None:
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (album_id,))


def _slots(cur, album_id: str) -> list:
    cur.execute("""SELECT atr.position, t.title, atr.recording_mbid::text, atr.length_ms
                     FROM album_tracks atr JOIN tracks t ON t.id = atr.track_id
                    WHERE atr.album_id = %s ORDER BY atr.disc, atr.position""", (album_id,))
    return cur.fetchall()


def _written(cur, album_id: str) -> list:
    cur.execute("SELECT updated_at FROM album_tracks WHERE album_id = %s ORDER BY position", (album_id,))
    return cur.fetchall()


MUSICBRAINZ = [(1, "Get the Devil Out", REC1, 200000), (2, "Other Side", REC2, 180000)]


def test_a_picks_tracklist_is_written_whole_over_the_rows_it_held_and_once(node):
    """A pick with no copy, holding an earlier seed's rows that are not this
    release's places: one too long, one beside the release's last place. The
    run writes MusicBrainz's tracklist whole; the next writes nothing."""
    from discography import sync_artist_discography
    from uuid_utils import album_uuid, artist_uuid, track_uuid
    aid = str(artist_uuid(ARTIST))
    album = str(album_uuid("Out of My Province", ARTIST))
    stray = str(track_uuid("Hidden Track", ARTIST))
    with node.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, ARTIST))
        _bound(cur, aid)
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) "
                    "VALUES (%s, 'Out of My Province', %s, TRUE)", (album, RG))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (album, aid))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Get the Devil Out'), (%s, 'Hidden Track')",
                    (str(track_uuid("Get the Devil Out", ARTIST)), stray))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid,
                                                 length_ms, imported)
                       VALUES (%s, %s, 1, 1, %s, 205000, TRUE), (%s, %s, 1, 3, NULL, 60000, TRUE)""",
                    (album, str(track_uuid("Get the Devil Out", ARTIST)), REC1, album, stray))
        _pick(cur, album)

    first = sync_artist_discography(aid, ARTIST)
    assert (first["status"], first["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        written = _written(cur, album)

    again = sync_artist_discography(aid, ARTIST)
    assert (again["status"], again["picks"], again["tracks"]) == ("success", 0, 0)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ and _written(cur, album) == written


def test_a_copied_picks_tracklist_is_musicbrainzs_on_its_files_tracks_and_a_bonus_file_writes_no_slot(node):
    """A pick the node holds a copy of, with a bonus track MusicBrainz's
    release has not: the tracklist is MusicBrainz's two places, on the
    copy's own tracks; the bonus file keeps its track and has no slot; the
    next run writes nothing (it compares places, never the tracks a copy's
    files hold)."""
    from discography import sync_artist_discography
    with node.cursor() as cur:
        lib = Library(cur, ARTIST)
        _bound(cur, lib.id)
        album = lib.album("Out of My Province", [("Get the Devil Out", 200.0), ("Other Side", 180.0),
                                                 ("Bonus Demo", 100.0)])
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (RG, album))
        _pick(cur, album)
        cur.execute("SELECT mf.track_id::text, t.title FROM media_files mf JOIN tracks t ON t.id = mf.track_id")
        files = {title: tid for tid, title in cur.fetchall()}

    first = sync_artist_discography(aid := lib.id, ARTIST)
    assert (first["status"], first["picks"]) == ("success", 1)
    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT position, track_id::text FROM album_tracks WHERE album_id = %s ORDER BY position",
                    (album,))
        assert cur.fetchall() == [(1, files["Get the Devil Out"]), (2, files["Other Side"])]
        cur.execute("SELECT count(*) FROM media_files WHERE track_id = %s", (files["Bonus Demo"],))
        assert cur.fetchone() == (1,)
        written = _written(cur, album)

    again = sync_artist_discography(aid, ARTIST)
    assert (again["status"], again["picks"]) == ("success", 0)
    with node.cursor() as cur:
        assert _written(cur, album) == written


def _bundle(album: str, tracks: list, seals: bool) -> dict:
    """A seed bundle's structure for the pick `album`: MusicBrainz's two
    places; with `seals` in seed v4's shape (its albums and slots carried
    the master's seals)."""
    from uuid_utils import artist_uuid
    aid = str(artist_uuid(ARTIST))
    seal = SEAL if seals else {}
    return {
        "artists": [{"id": aid, "name": ARTIST}],
        "albums": [{"id": album, "title": "Out of My Province", "musicbrainz_id": RG, **seal}],
        "tracks": [{"id": t, "title": title} for t, (_, title, _, _) in zip(tracks, MUSICBRAINZ)],
        "album_tracks": [{"album_id": album, "track_id": t, "disc": 1, "position": pos,
                          "recording_mbid": rec, "length_ms": length, **seal}
                         for t, (pos, _, rec, length) in zip(tracks, MUSICBRAINZ)],
        "track_artists": [{"track_id": t, "artist_id": aid, "role": "primary"} for t in tracks],
        "seed_picks": [{"album_id": album, "tier": 1, "rank": 1}]}


@pytest.mark.parametrize("seals", [False, True], ids=["v5", "v4_shape"])
def test_the_seeds_import_lands_a_picks_tracklist_as_the_bundle_states_it(node, seals):
    """The node holds the pick with a row of another release at place 2 and
    one past the last place; the import leaves the bundle's places alone,
    the stray rows gone, a track nothing holds any more with them, a track
    another album holds kept. A bundle with seal columns imports the same."""
    import seed_import
    from uuid_utils import album_uuid, track_uuid
    album = str(album_uuid("Out of My Province", ARTIST))
    tracks = [str(track_uuid(title, ARTIST)) for _, title, _, _ in MUSICBRAINZ]
    other, stray, kept = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with node.cursor() as cur:
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Out of My Province', %s), "
                    "(%s, 'Elsewhere', NULL)", (album, RG, other))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Stray'), (%s, 'Kept')", (stray, kept))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms)
                       VALUES (%s, %s, 1, 2, 1000), (%s, %s, 1, 7, 1000), (%s, %s, 1, 1, 1000)""",
                    (album, kept, album, stray, other, kept))

    seed_import.insert_structural(node, _bundle(album, tracks, seals), whole_picks=True)

    with node.cursor() as cur:
        assert _slots(cur, album) == MUSICBRAINZ
        cur.execute("SELECT title FROM tracks WHERE id IN (%s, %s)", (stray, kept))
        assert cur.fetchall() == [("Kept",)]
        cur.execute("SELECT count(*) FROM album_tracks WHERE album_id = %s", (other,))
        assert cur.fetchone() == (1,)
        cur.execute("SELECT imported FROM albums WHERE id = %s", (album,))
        assert cur.fetchone() == (False,)                     # the node's own row stays its own
