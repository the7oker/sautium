"""A copy MusicBrainz grouped takes its group's own recordings (CANON-COST-2,
B-165): the cascade's candidates include what a candidate's tracks carry
whatever their recording's credit (D1), the re-pick takes the album group's own
tracks first among the exact titles, the one at the file's position first (D2),
and the track layer stamps per file, a grouped album's file its group's
recording (D3) — always under the layer's length gate.

On a real PostgreSQL built from the migrations, MusicBrainz's rows as a dump
holds them (mb_fakes.Slice), skipped without a cluster. Before the slice the
owner's "Music for 18 Musicians" (Nonesuch: its tracks credited to the
composer, its recordings to the ensemble) bound to a concert's group, and a
best-of's file of a track-only artist took whichever take of its title came
closest."""

import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice  # noqa: E402

REICH, PLAYERS, ARTIST, GUEST = (f"7b2c0000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3, 4))
STUDIO_RG, LIVE_RG, COMP_RG = (f"7b2c0000-0000-4000-8000-0000000000a{i}" for i in (1, 2, 3))


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        from desktop.p2p import mb_asks
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261121-002203\"') "
                    "ON CONFLICT DO NOTHING", (mb_asks.DUMP_MARKER,))
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _recs(n):
    return [str(uuid.uuid4()) for _ in range(n)]


def _plan(name, album):
    from canon import content
    from uuid_utils import artist_uuid
    plan = content.resolve_artist(str(artist_uuid(name)), name)
    return next(a for a in plan["albums"] if a["album_id"] == album)


def _picks(cur, plan, album):
    """The plan's recording of each of the album's files, in track order."""
    cur.execute("""SELECT mf.track_id::text FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE av.album_id = %s ORDER BY mf.track_number""", (album,))
    return [plan["recordings"].get(t) for (t,) in cur.fetchall()]


def test_a_group_whose_recordings_another_credit_names_is_the_album_s(node):
    """D1: Nonesuch's release credits its tracks to the composer and its
    recordings to the ensemble; a concert of the same name credits both to
    the composer, each take within the strict pass's 8 s. The ensemble is no
    candidate, so before the slice the studio recordings were in no candidate
    set: the album bound the concert's group and took its takes."""
    titles = ("Pulses", "Section I", "Section II", "Section IIIA")
    lengths = (326466, 238506, 313093, 235106)
    with node.cursor() as cur:
        album = Library(cur, "Steve Reich").album(
            "Music for 18 Musicians", [(t, ms / 1000 + 0.004) for t, ms in zip(titles, lengths)])
        s = Slice(cur)
        reich, players = s.artist(REICH, "Steve Reich"), s.artist(PLAYERS, "The Nonesuch Players")
        c_reich, c_players = s.credit((reich, "Steve Reich")), s.credit((players, "The Nonesuch Players"))
        live = _recs(4)
        s.release(str(uuid.uuid4()), "Music for 18 Musicians", s.release_group(LIVE_RG, "Music for 18 Musicians",
                                                                                c_reich),
                  c_reich, [(t, ms + 2500, r) for t, ms, r in zip(titles, lengths, live)])
        studio = _recs(4)
        s.release(str(uuid.uuid4()), "Music for 18 Musicians", s.release_group(STUDIO_RG, "Music for 18 Musicians",
                                                                                c_reich),
                  c_reich, [(t, ms, r, c_players, c_reich) for t, ms, r in zip(titles, lengths, studio)])
        plan = _plan("Steve Reich", album)
        assert plan["verified"] and plan["rg_mbid"] == STUDIO_RG
        assert _picks(cur, plan, album) == studio
        # the vote is the candidate the tracks are credited to, not the ensemble
        assert plan["artist_mbid"] == REICH


def _guest_album(cur, group_len_ms):
    """An album of ARTIST's whose group credits its second track to a guest
    (track and recording), and ARTIST's own live take of that title 2 s off
    the file. Returns (album, the group's recordings, the live take)."""
    titles, lengths = ("One", "Two", "Three", "Four"), (201000, 222000, 243000, 264000)
    album = Library(cur, "Artist").album("Songs", [(t, ms / 1000) for t, ms in zip(titles, lengths)])
    s = Slice(cur)
    artist, guest = s.artist(ARTIST, "Artist"), s.artist(GUEST, "A Guest")
    c_artist, c_guest = s.credit((artist, "Artist")), s.credit((guest, "A Guest"))
    group = _recs(4)
    tracks = [(t, ms, r) for t, ms, r in zip(titles, lengths, group)]
    tracks[1] = ("Two", group_len_ms, group[1], c_guest)
    s.release(str(uuid.uuid4()), "Songs", s.release_group(STUDIO_RG, "Songs", c_artist), c_artist, tracks)
    live = str(uuid.uuid4())
    s.release(str(uuid.uuid4()), "Live", s.release_group(LIVE_RG, "Live", c_artist), c_artist,
              [("Two", lengths[1] + 2000, live)])
    return album, group, live


@pytest.mark.parametrize("off_ms, picked", ((0, "group"), (20000, "live")))
def test_the_group_s_own_track_comes_before_a_take_off_it_within_the_length_gate(node, off_ms, picked):
    """D2: the guest's track is no candidate of the artist's — the group's
    own tracks are, in the re-pick, and the exact title on the group wins
    over the artist's live take; a group track beyond the strict pass's 8 s
    is none, and the take that fits stays (Violator's "Enjoy the Silence":
    the stamp outside the group is the one the file's length names)."""
    with node.cursor() as cur:
        album, group, live = _guest_album(cur, 222000 + off_ms)
        plan = _plan("Artist", album)
        assert plan["verified"] and plan["rg_mbid"] == STUDIO_RG
        assert _picks(cur, plan, album)[1] == (group[1] if picked == "group" else live)
        assert _picks(cur, plan, album)[0::2] == group[0::2]


def test_of_two_group_tracks_of_one_title_each_file_takes_the_one_at_its_position(node):
    """D2's position: "Pulses" opens and closes the piece, two recordings of
    one length; the copy's two "Pulses" are two tracks (CANON-TRACKS-1's
    occurrence). Before the slice both took the smaller MBID."""
    from uuid_utils import track_uuid
    titles = ("Pulses", "Section I", "Section II", "Pulses")
    lengths = (300000, 240000, 310000, 300000)
    with node.cursor() as cur:
        lib = Library(cur, "Steve Reich")
        album = lib.album("Music for 18 Musicians", [(t, ms / 1000) for t, ms in zip(titles[:3], lengths[:3])])
        closing = str(track_uuid("Pulses", "Steve Reich", occurrence=2))
        cur.execute("INSERT INTO tracks (id, title, occurrence) VALUES (%s, 'Pulses', 2)", (closing,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (closing, lib.id))
        cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth,
                                                duration_seconds, track_number, disc_number)
                       SELECT %s, av.id, av.directory_path || '/04.flac', 44100, 16, 300.0, 4, 1
                         FROM album_variants av WHERE av.album_id = %s""", (closing, album))
        s = Slice(cur)
        c_reich = s.credit((s.artist(REICH, "Steve Reich"), "Steve Reich"))
        recs = _recs(4)
        s.release(str(uuid.uuid4()), "Music for 18 Musicians",
                  s.release_group(STUDIO_RG, "Music for 18 Musicians", c_reich), c_reich,
                  list(zip(titles, lengths, recs)))
        plan = _plan("Steve Reich", album)
        assert plan["rg_mbid"] == STUDIO_RG
        assert _picks(cur, plan, album) == recs


def test_the_track_layer_stamps_a_grouped_album_s_file_with_its_group_s_recording(node):
    """D3: a track-only artist's song on a best-of (its group carries the
    take at 203 s) and on an ungrouped album; the artist's single of the same
    title (200.5 s) is the layer's hit. The best-of's file takes the
    best-of's recording, the other file the hit's; before the slice both took
    the single's."""
    from canon import content
    from uuid_utils import artist_uuid
    with node.cursor() as cur:
        guest = Library(cur, "A Guest")
        hits = guest.album("Hits", [("Song", 200.0)])
        other = guest.album("Elsewhere", [("Song", 200.2)])
        for album, owner in ((hits, "Various Artists"), (other, "Someone")):
            owner_id = str(artist_uuid(owner))
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (owner_id, owner))
            cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s", (owner_id, album))
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (COMP_RG, hits))
        s = Slice(cur)
        c_guest = s.credit((s.artist(GUEST, "A Guest"), "A Guest"))
        comp, single = str(uuid.uuid4()), str(uuid.uuid4())
        s.release(str(uuid.uuid4()), "Hits", s.release_group(COMP_RG, "Hits", c_guest), c_guest,
                  [("Song", 203000, comp)])
        s.release(str(uuid.uuid4()), "Song", s.release_group(str(uuid.uuid4()), "Song", c_guest, "Single"),
                  c_guest, [("Song", 200500, single)])
    assert content.canonicalize_trackonly(guest.id, "A Guest")["artist_mbid"] == GUEST
    with node.cursor() as cur:
        cur.execute("""SELECT av.album_id::text, mf.recording_mbid::text FROM media_files mf
                         JOIN album_variants av ON av.id = mf.album_variant_id""")
        assert dict(cur.fetchall()) == {hits: comp, other: single}


def test_the_start_wakes_the_owned_canon_once(node, scratch_dsn, monkeypatch):
    """canon_cost2_v1: the matcher's third methodology wakes every owned
    artist's canon at the first start, never at a later one."""
    import database
    import db_migrate
    import seed_import
    from config import settings
    from desktop import db_init
    from sqlalchemy.orm import sessionmaker
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine))
    marked = db_migrate._marked
    monkeypatch.setattr(db_migrate, "_marked", lambda c, step: (
        marked(c, step) if step == "canon_cost2_v1" else True))
    monkeypatch.setattr(seed_import, "bundle_info", lambda: None)
    try:
        with node.cursor() as cur:
            cur.execute(f"DELETE FROM {db_init.MIGRATIONS_TABLE} WHERE filename = 'canon_cost2_v1'")
            Library(cur, "Artist").album("Songs", [("One", 200.0)])
            cur.execute("UPDATE artists SET last_mb_sync = now()")
        assert db_migrate.apply_pending()["canon_cost2_woken"] == 1
        with node.cursor() as cur:
            cur.execute("SELECT last_mb_sync FROM artists")
            assert cur.fetchall() == [(None,)]
            cur.execute("UPDATE artists SET last_mb_sync = now()")
        assert "canon_cost2_woken" not in db_migrate.apply_pending()
        with node.cursor() as cur:
            cur.execute("SELECT last_mb_sync IS NOT NULL FROM artists")
            assert cur.fetchall() == [(True,)]
    finally:
        engine.dispose()
