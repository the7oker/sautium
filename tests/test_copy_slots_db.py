"""An owned copy of an album MusicBrainz's tracklist holds (COPY-SLOTS-1,
B-299, 2026-12-07): the album's slots sit on the copy's tracks, a group the
cascade did not set is never erased by it, and MusicBrainz's numbering is
the album's whole — the copy writes no row of its own (since CARRY-BY-ID-1,
2026-12-08: a file with no place there has its analysis travel by its own
id).

On the master three bought copies of albums the seed had as phantoms left
the seed report with gaps: the files' tracks (titled by their tags, a store
suffix on every title) stood beside the phantom tracks the slots held, so
the analysis was off the tracklist (D1); the cascade's apply wrote NULL over
the minted group, and the re-pick, no longer held to it, took other
releases' takes (D2); a copy numbering two discs as one opened holes and
doubled tracks on the tracklist (D3: the signing pass's rows from the
copy's tags, gone since). Each was red on its base: the slots stayed on the
phantom tracks, the group went, the holes stood.

On a real PostgreSQL built from the migrations, MusicBrainz's rows as a dump
holds them (mb_fakes.Slice); the names are made up. Skipped without a
cluster."""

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

import psycopg2.extras  # noqa: E402

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, mbid  # noqa: E402
from tests.test_copy_removal_db import library  # noqa: E402,F401

ARTIST = "Vesper Lane"
SUFFIX = " High Definition Audio"


@pytest.fixture
def node(scratch_dsn, monkeypatch, library):  # noqa: F811
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    FakeMusicBrainz().install(monkeypatch)
    with conn.cursor() as cur:
        from desktop.p2p import mb_asks
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261121-002203\"') "
                    "ON CONFLICT DO NOTHING", (mb_asks.DUMP_MARKER,))
        cur.execute("TRUNCATE seed_picks, demo_plays CASCADE")
    yield conn
    conn.close()
    pool.closeall()
    engine.dispose()


def _cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _release(s: Slice, gid, title, group_id, credit, discs) -> None:
    """A release of several media: discs = [[(title, length ms, recording)]]."""
    rid = next(mb_fakes._ids)
    s.cur.execute("INSERT INTO mb_release (id, gid, name, artist_credit, release_group, status) "
                  "VALUES (%s, %s, %s, %s, %s, 1)", (rid, gid, title, credit, group_id))
    for d, tracks in enumerate(discs, start=1):
        mid = next(mb_fakes._ids)
        s.cur.execute("INSERT INTO mb_medium (id, release, position, track_count) VALUES (%s, %s, %s, %s)",
                      (mid, rid, d, len(tracks)))
        for pos, (name, length, rec) in enumerate(tracks, start=1):
            s.cur.execute("SELECT id FROM mb_recording WHERE gid = %s", (rec,))
            row = s.cur.fetchone()
            rec_id = row[0] if row else next(mb_fakes._ids)
            if not row:
                s.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                              "VALUES (%s, %s, %s, %s, %s)", (rec_id, rec, name, credit, length))
            s.cur.execute("INSERT INTO mb_track (id, gid, recording, medium, position, number, name, "
                          "artist_credit, length) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                          (next(mb_fakes._ids), mbid(), rec_id, mid, pos, str(pos), name, credit, length))


def _mint(group, title, artist_mbid):
    """This node's own phantom mint of `group`, as the shelf mints it."""
    import discography
    from uuid_utils import artist_uuid
    aid = str(artist_uuid(ARTIST))
    album, _ = discography._upsert_phantom_album(
        aid, ARTIST, {"rg_mbid": group, "title": title, "first_year": 1990}, artist_mbid, [group])
    assert discography._persist_phantom_tracklist(album, aid, ARTIST, group)
    return album


def _scan(album, files, folder=None):
    """A copy scanned: files = [(disc, number, tag title, seconds)]."""
    import scanner
    from config import settings
    root = f"{settings.music_library_path}/{folder or album}"
    scanner.import_metadata([(root, {
        "file_path": f"{root}/{d}-{n:02d}.flac", "title": t, "artist": ARTIST, "album_artist": ARTIST,
        "album": album, "track_number": n, "disc_number": d, "duration_seconds": secs,
        "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})
        for d, n, t, secs in files], sink=scanner.LOCAL_FILES, stats={})


def _bind(cur, title, rec):
    """The canon's binding of the files tagged `title` to `rec`."""
    cur.execute("UPDATE media_files SET recording_mbid = %s WHERE raw_track_name = %s RETURNING track_id",
                (rec, title))
    track = cur.fetchone()["track_id"]
    cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence) "
                "VALUES (%s, %s, 'overlap_verified') ON CONFLICT (recording_mbid) DO NOTHING", (rec, track))


def _settle():
    import database
    from canon import occurrence
    with database.SessionLocal() as db:
        st = occurrence.settle_copies(db, complete=True)
        db.commit()
    return st


def _slots(cur, album):
    """(disc, position, the slot's track title, a file holds the track)."""
    cur.execute("""SELECT at.disc, at.position, t.title,
                          EXISTS (SELECT 1 FROM media_files f WHERE f.track_id = at.track_id) AS owned
                     FROM album_tracks at JOIN tracks t ON t.id = at.track_id
                    WHERE at.album_id = %s ORDER BY 1, 2""", (album,))
    return [(r["disc"], r["position"], r["title"], r["owned"]) for r in cur.fetchall()]


def _artist(s: Slice):
    """MusicBrainz's artist, its credit, and the node's row of it."""
    Library(s.cur, ARTIST)
    gid = mbid()
    a = s.artist(gid, ARTIST)
    return gid, s.credit((a, ARTIST))


# -- D1: the slots onto the copy's tracks ----------------------------------------

SONGS = (("Harbour Song", 200000), ("Low Tide", 210000), ("Ferry", 220000), ("Gulls", 230000))


def _lanterns(cur):
    """A minted phantom of four tracks, then a copy whose tags carry a
    store's suffix: the album and the slots' recordings."""
    s = Slice(cur.connection.cursor())
    artist_mbid, credit = _artist(s)
    group, recs = mbid(), [mbid() for _ in SONGS]
    s.release(mbid(), "Lanterns", s.release_group(group, "Lanterns", credit), credit,
              [(t, ms, r) for (t, ms), r in zip(SONGS, recs)])
    album = _mint(group, "Lanterns", artist_mbid)
    _scan("Lanterns", [(1, n, t + SUFFIX, ms / 1000 + 0.3) for n, (t, ms) in enumerate(SONGS, 1)])
    return album, recs


def test_an_owned_copy_takes_the_slots_of_its_files_recordings(node):
    """The slot of a recording a file of the copy is bound to goes onto the
    file's track, the phantom track folded into it with its listen; a file
    bound to nothing leaves its slot where it is. A second settle moves
    nothing. Red before: every slot stayed on its phantom track, the
    files' tracks on no slot (the master's seed gap)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("SELECT id::text AS id FROM tracks WHERE title = 'Harbour Song'")
        phantom = cur.fetchone()["id"]
        cur.execute("INSERT INTO listening_history (track_id, started_at, completed, source) "
                    "VALUES (%s, now(), true, 'sautium')", (phantom,))
        for (t, _), r in zip(SONGS[:3], recs):
            _bind(cur, t + SUFFIX, r)
        st = _settle()
        assert _slots(cur, album) == [(1, n, t + SUFFIX, True) for n, (t, _) in enumerate(SONGS[:3], 1)] + [
            (1, 4, "Gulls", False)]
        cur.execute("SELECT t.title FROM listening_history h JOIN tracks t ON t.id = h.track_id")
        assert [r["title"] for r in cur.fetchall()] == ["Harbour Song" + SUFFIX]
        cur.execute("SELECT count(*) AS n FROM tracks WHERE title IN ('Harbour Song', 'Low Tide', 'Ferry')")
        assert cur.fetchone()["n"] == 0
        assert st["slots_onto_copies"] == 3
        assert _settle()["slots_onto_copies"] == 0
        assert _slots(cur, album)[0] == (1, 1, "Harbour Song" + SUFFIX, True)


def test_two_tracks_of_one_recording_leave_its_slot_where_it_is(node):
    """Two copies spelling one song two ways, both bound to its recording:
    which one the slot is is no one's to say here — it stays, counted."""
    from canon import occurrence
    import database
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        _scan("Lanterns", [(1, 1, "Harbour Song (HD)", 200.3)], folder="Lanterns HD")
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        cur.execute("UPDATE media_files SET recording_mbid = %s WHERE raw_track_name = 'Harbour Song (HD)'",
                    (recs[0],))
        with database.SessionLocal() as db:
            st = occurrence.slots_onto_copies(db)
            db.commit()
        assert (st["slots"], st["ambiguous"]) == (0, 1)
        assert _slots(cur, album)[0] == (1, 1, "Harbour Song", False)


def test_a_recording_at_two_places_of_the_tracklist_leaves_both_slots_where_they_are(node):
    """MusicBrainz's tracklist holds one recording at 1 and at 4 (a reprise
    of one take), the copy one file of it: two positions are two tracks, and
    which one the file is is no one's to say here — both stay, counted;
    neither slot's track is folded into the file's (review round 2)."""
    from canon import occurrence
    import database
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 4",
                    (recs[0], album))
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        with database.SessionLocal() as db:
            st = occurrence.slots_onto_copies(db)
            db.commit()
        assert (st["slots"], st["ambiguous"]) == (0, 2)
        assert [(s[1], s[2]) for s in _slots(cur, album)] == [
            (1, "Harbour Song"), (2, "Low Tide"), (3, "Ferry"), (4, "Gulls")]


def test_a_recording_at_two_places_under_a_merged_mbid_leaves_both_slots_where_they_are(node):
    """MusicBrainz merged the recording at 4 into the one at 1 since the
    mint: one recording at two places by its redirect, which the join to
    the copy's file reads — both stay, as under one MBID. Red before: the
    test of the second place read the MBIDs alone, and both slots folded
    onto the file's one track (review round 3, L4)."""
    from canon import occurrence
    import database
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        merged = mbid()
        cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                    "SELECT %s, id FROM mb_recording WHERE gid = %s", (merged, recs[0]))
        cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 4",
                    (merged, album))
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        with database.SessionLocal() as db:
            st = occurrence.slots_onto_copies(db)
            db.commit()
        assert (st["slots"], st["ambiguous"]) == (0, 2)
        assert [(s[1], s[2]) for s in _slots(cur, album)] == [
            (1, "Harbour Song"), (2, "Low Tide"), (3, "Ferry"), (4, "Gulls")]


def test_a_seed_slot_the_settle_moves_stays_the_seed_s(node):
    """On a node whose phantom came from the seed the slots are the
    master's. The one moved onto the copy's file's track stays the master's
    too: its place and recording are its author's, its track the file's
    (CARRY-BY-ID-1 review round 2: the seed pick's skip reads `imported`;
    before, the move made it this node's own)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("UPDATE album_tracks SET imported = true WHERE album_id = %s", (album,))
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        assert _settle()["slots_onto_copies"] == 1
        cur.execute("SELECT position, imported FROM album_tracks WHERE album_id = %s ORDER BY 1", (album,))
        assert [(r["position"], r["imported"]) for r in cur.fetchall()] == [
            (1, True), (2, True), (3, True), (4, True)]


def test_a_copy_s_co_credited_track_keeps_both_primaries_when_its_slot_folds_in(node):
    """The copy's file credits two primaries (file_identity's co-credit);
    the phantom track of its slot folds into the file's track, and the
    file's two primaries stand — a slot's credit is not the file's to
    rewrite. Red before: the fold kept the first primary of the two
    (review round 3, L8)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        co = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Marrow Choir')", (co,))
        cur.execute("SELECT track_id::text AS t FROM media_files WHERE raw_track_name = %s",
                    ("Harbour Song" + SUFFIX,))
        track = cur.fetchone()["t"]
        cur.execute("INSERT INTO track_artists (track_id, role, artist_id) VALUES (%s, 'primary', %s)", (track, co))
        cur.execute("SELECT artist_id::text AS a FROM track_artists WHERE track_id = %s AND role = 'primary' "
                    "ORDER BY 1", (track,))
        primaries = [r["a"] for r in cur.fetchall()]
        assert len(primaries) == 2
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        assert _settle()["slots_onto_copies"] == 1
        cur.execute("SELECT artist_id::text AS a FROM track_artists WHERE track_id = %s AND role = 'primary' "
                    "ORDER BY 1", (track,))
        assert [r["a"] for r in cur.fetchall()] == primaries
        assert _slots(cur, album)[0] == (1, 1, "Harbour Song" + SUFFIX, True)


# -- D3: one numbering on MusicBrainz's discs ------------------------------------

def _studies(cur):
    """A two-disc phantom (12 + 12) and a copy numbering it as one disc of
    27: #1–#12 the first disc, 13 the second disc's opener under its print,
    #14–#25 the rest of the second disc but for #19, a take MusicBrainz's
    tracklist lacks, then two bonus tracks — the master's shape."""
    s = Slice(cur.connection.cursor())
    artist_mbid, credit = _artist(s)
    group = mbid()
    one = [(f"[Room {n}]", 300000 + n * 1000, mbid()) for n in range(1, 13)]
    two = [("Opal Calx", 400000, mbid())] + [(f"[Field {n}]", 310000 + n * 1000, mbid()) for n in range(2, 13)]
    _release(s, mbid(), "Studies II", s.release_group(group, "Studies II", credit), credit, [one, two])
    album = _mint(group, "Studies II", artist_mbid)
    files = [(1, n, f"#{n}", (300000 + n * 1000) / 1000) for n in range(1, 13)]
    files.append((1, 13, "Opal Calx", 400.0))
    rest = [n for n in range(14, 26) if n != 19]
    files += [(1, n, f"#{n}", (310000 + k * 1000) / 1000) for k, n in zip(range(2, 13), rest)]
    files += [(1, 19, "#19 (Stone Take)", 333.0), (1, 26, "Th1 [Evening]", 290.0), (1, 27, "Room Orc. 19.53", 1173.0)]
    _scan("Studies II", files)
    for n, (_, _, rec) in enumerate(one, 1):
        _bind(cur, f"#{n}", rec)
    _bind(cur, "Opal Calx", two[0][2])
    for (_, _, rec), n in zip(two[1:], rest):
        _bind(cur, f"#{n}", rec)
    return album


def test_a_copy_numbering_two_discs_as_one_leaves_musicbrainz_s_tracklist_whole(node):
    """The second disc's slots go onto the copy's tracks #14–#25, and the
    album holds MusicBrainz's two discs alone: #19 (a take MusicBrainz
    lacks), 26 and 27 are their files' tracks, on no row. Red before: the
    second disc stayed on its phantom tracks and the copy's rows #14–#27
    opened a hole at 13 of the first."""
    with _cur(node) as cur:
        album = _studies(cur)
        _settle()
        rest = [n for n in range(14, 26) if n != 19]
        assert _slots(cur, album) == (
            [(1, n, f"#{n}", True) for n in range(1, 13)]
            + [(2, 1, "Opal Calx", True)] + [(2, k, f"#{n}", True) for k, n in zip(range(2, 13), rest)])
        assert _settle()["slots_onto_copies"] == 0


def test_a_tracklist_numbering_on_across_discs_stays_musicbrainz_s_numbering(node):
    """MusicBrainz's second disc numbered on from the first (13–24, as the
    master's copy holds a 36-track album: 1–18, 19–36), and a copy of one
    disc 1–24: the second disc's slots go onto the copy's tracks, numbered
    as MusicBrainz numbers them."""
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        artist_mbid, credit = _artist(s)
        group = mbid()
        discs = [[(f"Tide {d}.{n}", 200000 + n * 1000, mbid()) for n in range(1, 13)] for d in (1, 2)]
        _release(s, mbid(), "Tides", s.release_group(group, "Tides", credit), credit, discs)
        album = _mint(group, "Tides", artist_mbid)
        cur.execute("UPDATE album_tracks SET position = position + 12 WHERE album_id = %s AND disc = 2", (album,))
        tracks = discs[0] + discs[1]
        _scan("Tides", [(1, n, f"Tide {n:02d}", (ms + 300) / 1000) for n, (_, ms, _) in enumerate(tracks, 1)])
        for n, (_, _, rec) in enumerate(tracks, 1):
            _bind(cur, f"Tide {n:02d}", rec)
        _settle()
        assert _slots(cur, album) == (
            [(1, n, f"Tide {n:02d}", True) for n in range(1, 13)]
            + [(2, n, f"Tide {n:02d}", True) for n in range(13, 25)])


def test_a_deluxe_copy_over_a_standard_tracklist_leaves_musicbrainz_s_twelve(node):
    """A deluxe copy of 20, reordered, over MusicBrainz's standard 12: the
    twelve on MusicBrainz's slots, the eight others their files' tracks on
    no row, and the next settle changes nothing."""
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        artist_mbid, credit = _artist(s)
        group = mbid()
        std = [(f"Shore {n}", 200000 + n * 1000, mbid()) for n in range(1, 13)]
        s.release(mbid(), "Shores", s.release_group(group, "Shores", credit), credit, std)
        album = _mint(group, "Shores", artist_mbid)
        at = list(range(1, 11)) + [13, 12]          # the copy swaps the last two
        extras = [11] + list(range(14, 21))
        files = [(1, n, f"Shore {k}" + SUFFIX, (ms + 300) / 1000) for k, ((_, ms, _), n) in enumerate(zip(std, at), 1)]
        files += [(1, n, f"Extra {n}", 150.0) for n in extras]
        _scan("Shores", files)
        for k, (_, _, rec) in enumerate(std, 1):
            _bind(cur, f"Shore {k}" + SUFFIX, rec)
        _settle()
        held = _slots(cur, album)
        assert held == [(1, k, f"Shore {k}" + SUFFIX, True) for k in range(1, 13)]
        assert _settle()["slots_onto_copies"] == 0 and _slots(cur, album) == held


# -- D2: the group the album holds -----------------------------------------------

def _grouped(cur, confidence, authored=False):
    """An owned album with a group of `confidence`, its one file bound;
    another node's row (`imported`) when `authored`."""
    album = Library(cur.connection.cursor(), ARTIST).album(f"Grouped {uuid.uuid4().hex[:8]}", [("Song", 200.0)])
    group = mbid()
    cur.execute("""UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = %s::mb_match_confidence,
                          imported = %s
                    WHERE id = %s""", (group, confidence, authored, album))
    return album, group


def _apply(albums, rg, release=None):
    from canon import content
    from uuid_utils import artist_uuid
    plan = {"albums": [{"album_id": a, "verified": True, "rg_mbid": rg, "held_rg": h, "release_mbid": release,
                        "artist_mbid": None, "recordings": {}} for a, h in albums],
            "artist_mbids": []}
    return content.apply_artist(str(artist_uuid(ARTIST)), ARTIST, plan)


def _group(cur, album):
    """(group, confidence, updated_at)."""
    cur.execute("SELECT musicbrainz_id::text AS g, mb_match_confidence::text AS c, updated_at AS u "
                "FROM albums WHERE id = %s", (album,))
    r = cur.fetchone()
    return r["g"], r["c"], r["u"]


def test_the_cascade_s_apply_writes_only_its_own_group_and_only_a_change(node):
    """Its own ('overlap_verified') or none: written where the plan verifies
    another group, its updated_at moved; a plan that finds none leaves the
    group it holds, counted (round 3: never NULL over a group); the same
    group again is no write at all. Before, every verified album took the
    plan's group, NULL included, its updated_at left as it was."""
    with _cur(node) as cur:
        own, _ = _grouped(cur, "overlap_verified")
        cleared, cleared_group = _grouped(cur, "overlap_verified")
        same, same_group = _grouped(cur, "overlap_verified")
        bare = Library(cur.connection.cursor(), ARTIST).album("Bare", [("Song", 200.0)])
        before = {a: _group(cur, a)[2] for a in (own, cleared, same, bare)}
        other = mbid()
        _apply([(own, None)], other)
        assert _apply([(cleared, None)], None)["held_groups_kept"] == 1
        _apply([(same, None)], same_group)
        _apply([(bare, None)], other)
        assert _group(cur, own)[:2] == (other, "overlap_verified") and _group(cur, own)[2] > before[own]
        assert _group(cur, cleared) == (cleared_group, "overlap_verified", before[cleared])
        assert _group(cur, same) == (same_group, "overlap_verified", before[same])
        assert _group(cur, bare)[:2] == (other, "overlap_verified")


@pytest.mark.parametrize("confidence, authored", [
    (None, False),                  # the mint's: the album holds its tracklist
    ("positional", False), ("user", False),
    ("overlap_verified", True),     # another node's word
])
def test_a_group_another_tier_set_stays_whatever_the_plan_finds(node, confidence, authored):
    """Cleared by a plan that finds none (the seed pick's shape, below),
    replaced by one that finds another (a mint of one group, the copy's
    titles voting a second), relabelled by one that finds the same: none
    happens, each counted where the plans differ."""
    from canon import content
    with _cur(node) as cur:
        album, group = _grouped(cur, confidence, authored)
        held = _group(cur, album)
        for rg in (None, mbid(), group):
            st = _apply([(album, group)], rg)
            assert _group(cur, album) == held
            assert st["held_groups_kept"] == (rg != group)
        # the resolve reads the copy against it (the re-pick's group)
        cur.execute(content._HELD_GROUP_SQL, {"albums": [album]})
        assert [r["rg"] for r in cur.fetchall()] == [group]


@pytest.mark.parametrize("imported", (False, True))
def test_the_ai_canon_s_group_gives_way_only_to_a_group_the_plan_verifies(node, imported):
    """AI-CANON-ALBUM Q1: the AI canon's album tier's group is a judgment the
    cascade's own outranks — a plan that finds none leaves it, counted; one
    that verifies another replaces it; one that verifies the same makes it
    the cascade's — and the resolve never reads the copy against it. On a
    row a share gave with no group too: the AI's group there is this
    node's, never another author's (no author ships one)."""
    from canon import content
    with _cur(node) as cur:
        kept, kept_group = _grouped(cur, "ai", imported)
        replaced, _ = _grouped(cur, "ai", imported)
        same, same_group = _grouped(cur, "ai", imported)
        cur.execute(content._HELD_GROUP_SQL, {"albums": [kept, replaced, same]})
        assert cur.fetchall() == []
        assert _apply([(kept, None)], None)["held_groups_kept"] == 1
        other = mbid()
        _apply([(replaced, None)], other)
        _apply([(same, None)], same_group)
        assert _group(cur, kept)[:2] == (kept_group, "ai")
        assert _group(cur, replaced)[:2] == (other, "overlap_verified")
        assert _group(cur, same)[:2] == (same_group, "overlap_verified")


def test_the_release_of_the_plan_s_group_lands_only_where_the_album_holds_that_group(node, monkeypatch):
    """On a node fed by slices the apply keeps the release that covered the
    album on its copies — of the group the album then holds: none where a
    minted group stays against the plan's other one, none where an album
    another node gave keeps its group against the plan's, the release where
    the plan agrees."""
    from canon import confirm
    monkeypatch.setattr(confirm, "required", lambda: True)
    with _cur(node) as cur:
        minted, group = _grouped(cur, None)
        authored, given = _grouped(cur, "overlap_verified", authored=True)
        _apply([(minted, group)], mbid(), release=mbid())
        _apply([(authored, given)], mbid(), release=mbid())
        assert _group(cur, authored)[0] == given
        cur.execute("SELECT count(*) AS n FROM album_variants WHERE release_mbid IS NOT NULL")
        assert cur.fetchone()["n"] == 0
        release = mbid()
        _apply([(minted, group)], group, release=release)
        cur.execute("SELECT album_id::text AS a, release_mbid::text AS r FROM album_variants "
                    "WHERE release_mbid IS NOT NULL")
        assert [(r["a"], r["r"]) for r in cur.fetchall()] == [(minted, release)]


def test_a_minted_group_the_apply_cleared_comes_back_from_the_tracklist_the_album_holds(node):
    """The master's seed pick: the mint's group cleared, its
    slots MusicBrainz's one release's whole tracklist. The canon pass takes
    the group back, as the mint wrote it (no confidence); an album whose
    slots are a part of a release's stays without; one another node gave
    without a group is this node's to group (the author gave no group: only
    a grouped album was ever sealed, CARRY-BY-ID-1)."""
    from canon import content
    from uuid_utils import artist_uuid
    with _cur(node) as cur:
        album, _recs = _lanterns(cur)
        cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
        group = cur.fetchone()["g"]
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL WHERE id = %s", (album,))
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 1
        assert _group(cur, album)[:2] == (group, None)
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 0
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, imported = true WHERE id = %s", (album,))
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 1
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, imported = false WHERE id = %s", (album,))
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s AND position = 4", (album,))
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 0


def test_on_a_node_fed_by_slices_the_group_comes_back_from_the_answers(node, monkeypatch):
    from canon import confirm, content
    from uuid_utils import artist_uuid
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
        group = cur.fetchone()["g"]
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL WHERE id = %s", (album,))
        release = mbid()
        cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%s, 'Lanterns', %s)",
                    (release, group))
        for n, ((t, ms), r) in enumerate(zip(SONGS, recs), 1):
            cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
                        "VALUES (%s, 1, %s, %s, %s, %s)", (release, n, t, ms, r))
        cur.execute("TRUNCATE mb_track, mb_medium, mb_release CASCADE")
        monkeypatch.setattr(confirm, "required", lambda: True)
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 1
        assert _group(cur, album)[:2] == (group, None)


# -- the master's seed pick, end to end ------------------------------------------

# Each tag the song and a store's suffix; MusicBrainz's group (G) prints one
# title with U+2010 where the tag has a hyphen; three of the songs have a
# take on a best-of the length arm finds as close (a tie broken to the
# smaller MBID, two closer); the last file is 11 s longer than every print
# of its song, which no arm binds.
NIGHTS = (("Cherry Lantern Funk", 192600, 192.3, 192600), ("Pitch the Harbour", 197000, 197.0, None),
          ("Iceblink Harbour", 199300, 199.3, None), ("Ninety\u2010Nine Ferries", 195000, 196.7, 195670),
          ("Halden at Night", 297700, 297.7, None), ("Silver Ring Wearer", 220490, 221.5, 221360),
          ("Fog Politics", 213700, 213.7, None), ("Wolf in the Harbour", 211800, 211.8, None),
          ("Road, Rope and Rail", 199800, 199.8, None), ("Foxes in Summer Fires", 337000, 348.3, None))


def _nights(cur):
    """The mint of G, its 2-in-1 with an earlier album, the best-of, and
    the copy scanned. (album, G, G's recordings, the best-of's by song)."""
    s = Slice(cur.connection.cursor())
    artist_mbid, credit = _artist(s)
    group = mbid()
    recs = [f"ffffffff-0000-4000-8000-{n:012d}" for n in range(1, 11)]
    s.release(mbid(), "Halden Nights", s.release_group(group, "Halden Nights", credit), credit,
              [(t, ms, r) for (t, ms, _, _), r in zip(NIGHTS, recs)])
    earlier = [(f"Earlier Song {n:02d}", 200000, mbid()) for n in range(1, 11)]
    s.release(mbid(), "Earlier • Halden Nights", s.release_group(mbid(), "Earlier • Halden Nights", credit),
              credit, earlier + [(t, ms, r) for (t, ms, _, _), r in zip(NIGHTS, recs)])
    best = {n: f"00000000-0000-4000-8000-{n:012d}" for n, song in enumerate(NIGHTS) if song[3]}
    s.release(mbid(), "The Best of Vesper Lane", s.release_group(mbid(), "The Best of Vesper Lane", credit),
              credit, [(NIGHTS[n][0].replace("\u2010", "-"), NIGHTS[n][3], r) for n, r in best.items()])
    album = _mint(group, "Halden Nights", artist_mbid)
    _scan("Halden Nights", [(1, n, t.replace("\u2010", "-") + SUFFIX, secs)
                            for n, (t, _, secs, _) in enumerate(NIGHTS, 1)])
    return album, group, recs, best


def _canon():
    from canon import content
    from uuid_utils import artist_uuid
    import db_pool
    db_pool.db_execute("UPDATE artists SET last_mb_sync = NULL")
    return content.canonicalize_pending(artist_ids=[str(artist_uuid(ARTIST))])


def _bindings(cur):
    cur.execute("SELECT track_number AS n, recording_mbid::text AS r FROM media_files ORDER BY 1")
    return [r["r"] for r in cur.fetchall()]


@pytest.mark.parametrize("start", ("fresh", "as the master holds it"))
def test_a_bought_copy_of_a_phantom_keeps_its_group_and_takes_its_slots(node, start):
    """Fresh: the mint, then the copy, then the canon. As the master holds
    it: the apply had cleared the group and the re-pick, held to no group,
    took the best-of's takes — the repair's canon pass (copy_slots_v1 woke
    the artist) takes the group back first. Either way: the group as the
    mint wrote it, every file bound to G's recording, nine slots on the
    copy's tracks and the unbound file's on its phantom track; the next pass
    changes nothing. Red before: the group cleared, three files on the
    best-of, every slot on a phantom track."""
    with _cur(node) as cur:
        album, group, recs, best = _nights(cur)
        if start != "fresh":
            cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL WHERE id = %s",
                        (album,))
            for n, (t, _, _, _) in enumerate(NIGHTS[:9]):
                _bind(cur, t.replace("\u2010", "-") + SUFFIX, best.get(n, recs[n]))
        st = _canon()
        assert _group(cur, album)[:2] == (group, None)
        assert _bindings(cur) == recs[:9] + [None]
        files = [t.replace("\u2010", "-") + SUFFIX for t, _, _, _ in NIGHTS]
        assert _slots(cur, album) == [(1, n, t, True) for n, t in enumerate(files[:9], 1)] + [
            (1, 10, "Foxes in Summer Fires", False)]
        assert (st["regrouped"], st["held_groups_kept"]) == (start != "fresh", 1)
        held = (_group(cur, album), _bindings(cur), _slots(cur, album))
        st = _canon()
        assert (st["regrouped"], st["occurrences"]["slots_onto_copies"]) == (0, 0)
        assert (_group(cur, album), _bindings(cur), _slots(cur, album)) == held


def test_the_seed_report_finds_the_copy_s_analysis_on_the_pick_its_group_and_no_hole(node, monkeypatch):
    """The pick as the seed export reads it, after the canon, the copy
    analysed (sealed, first-hand): the group as the mint wrote it, no
    position gap, and the analysis on every slot whose recording a file
    holds — the unbound file's slot alone without it, which the pick's
    analysis waiver says (the master's #49, 9/10). Nothing else stands but
    the master's signing pass. Red before: the group cleared, and 10/10
    slots on phantom tracks with no analysis."""
    import seed_export
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop.p2p import record_sig as rs
    from tests.p2p.sealed_records import seal_track
    author, model = Ed25519PrivateKey.generate(), rs.SEGMENT_MODEL_UUID
    with _cur(node) as cur:
        album, _group_mbid, _recs, _best = _nights(cur)
        _canon()
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512) "
                    "ON CONFLICT DO NOTHING", (model, rs.SEGMENT_MODEL_NAME))
        cur.execute("SELECT DISTINCT track_id::text AS t FROM media_files")
        for r in cur.fetchall():
            seal_track(node.cursor(), author, r["t"], model, recording=mbid(), first_hand=True)
        cur.execute("INSERT INTO album_descriptions (album_id, source, summary) VALUES (%s, 'test', 'A pick')",
                    (album,))
    label = "#49 Vesper Lane — Halden Nights"
    manifest = {"picks": [{"rank": 49, "tier": 1, "artist": ARTIST, "title": "Halden Nights",
                           "analysis_waiver": True, "owned_on_master": True}]}
    monkeypatch.setattr(seed_export, "_manifest_cache", manifest)
    picks = seed_export._resolve_picks(node, manifest)
    assert picks[0]["album_id"] == album
    fatal, warns, _report = seed_export._coverage(node, picks)
    assert f"{label}: albums.musicbrainz_id is NULL" not in fatal
    assert [f for f in fatal if "run sign_audio on the master first" not in f] == []
    assert [w for w in warns if "sealed segments" in w] == [
        f"{label}: 1/10 tracks without sealed segments (waived)"]


# -- the repair, and the ledger a fold carries -----------------------------------

def test_the_start_step_wakes_the_owned_artists_of_albums_holding_musicbrainz_s_tracklist(node):
    import db_migrate
    with _cur(node) as cur:
        _lanterns(cur)
        Library(cur.connection.cursor(), "Someone Else").album("Plain", [("Song", 200.0)])
        cur.execute("UPDATE artists SET last_mb_sync = now()")
    assert db_migrate._wake_copy_slots(node) == 1
    with _cur(node) as cur:
        cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL")
        assert [r["name"] for r in cur.fetchall()] == [ARTIST]
    assert db_migrate._wake_copy_slots(node) == 0


@pytest.mark.parametrize("new_played", (None, "2026-05-01"))
def test_a_fold_keeps_the_demo_channel_s_one_full_play(node, new_played):
    """The phantom track's full demo stream was spent; the copy's track it
    folds into keeps it — the earlier of two — and the channel streams it
    as an excerpt from then on. Before, the cascade took the row with the
    old track: the survivor had a second full stream open."""
    import database
    from canon.identity import _update_track_uuid
    from streaming import demo
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    with _cur(node) as cur:
        for t in (old, new):
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Gulls')", (t,))
        cur.execute("INSERT INTO demo_plays (track_id, provider, played_at) VALUES (%s, 'core', '2026-03-01')",
                    (old,))
        if new_played:
            cur.execute("INSERT INTO demo_plays (track_id, provider, played_at) VALUES (%s, 'core', %s)",
                        (new, new_played))
    with database.SessionLocal() as db:
        _update_track_uuid(db, old, new)
        db.commit()

    class Limited:
        class manifest:
            demo_limited = True
    assert not demo.admits(Limited, new, demo.consumed([new]))
    with _cur(node) as cur:
        cur.execute("SELECT track_id::text AS t, played_at::date::text AS d FROM demo_plays")
        assert [(r["t"], r["d"]) for r in cur.fetchall()] == [(new, "2026-03-01")]


def test_a_fold_carries_the_track_s_sittings_and_the_gate_s_refusals(node):
    """A phantom track folded into the copy's keeps an A/B sitting's
    passage of it (its link was SET NULL) and the gate's refusal of a
    peer's seal of it (it went with the old track). Red before: the sitting
    lost its track, the refusal was gone (review round 3, L10)."""
    import database
    from canon.identity import _update_track_uuid
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    with _cur(node) as cur:
        for t in (old, new):
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Gulls')", (t,))
        cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('Bench') RETURNING id")
        endpoint = cur.fetchone()["id"]
        cur.execute("""INSERT INTO hqp_ab_sittings (hqp_endpoint_id, engine, mode, slot, fractional, form,
                                                    track_id, from_s, length_s, tolerance_s)
                       VALUES (%s, '5.0', 'pcm', '1x', false, 'pair', %s, 10, 8, 0.15)""", (endpoint, old))
        cur.execute("INSERT INTO sync_refusals (track_id, seal_digest, gate_rev, reason) "
                    "VALUES (%s, %s, 1, 'a test')", (old, "d" * 32))
    with database.SessionLocal() as db:
        _update_track_uuid(db, old, new)
        db.commit()
    with _cur(node) as cur:
        cur.execute("SELECT track_id::text AS t FROM hqp_ab_sittings")
        assert [r["t"] for r in cur.fetchall()] == [new]
        cur.execute("SELECT track_id::text AS t, seal_digest AS d FROM sync_refusals")
        assert [(r["t"], r["d"]) for r in cur.fetchall()] == [(new, "d" * 32)]
