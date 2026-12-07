"""An owned copy of an album MusicBrainz's tracklist holds (COPY-SLOTS-1,
B-299, 2026-12-07): the album's slots sit on the copy's tracks, a group the
cascade did not set is never erased by it, and the copy's own rows never
break MusicBrainz's numbering.

On the master three bought copies of albums the seed had as phantoms left
the seed report with gaps: the files' tracks (titled by their tags, a store
suffix on every title) stood beside the phantom tracks the slots held, so
the analysis was off the tracklist (D1); the cascade's apply wrote NULL over
the minted group, and the re-pick, no longer held to it, took other
releases' takes (D2); a copy numbering two discs as one opened holes and
doubled tracks on the tracklist (D3). Each is red on the base: the slots
stayed on the phantom tracks, the group went, the holes stood.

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
from tests.test_tracklist_source import library  # noqa: E402,F401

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
    """(disc, position, source, the slot's track title, a file holds the track)."""
    cur.execute("""SELECT at.disc, at.position, at.source::text AS source, t.title,
                          EXISTS (SELECT 1 FROM media_files f WHERE f.track_id = at.track_id) AS owned
                     FROM album_tracks at JOIN tracks t ON t.id = at.track_id
                    WHERE at.album_id = %s ORDER BY 1, 2""", (album,))
    return [(r["disc"], r["position"], r["source"], r["title"], r["owned"]) for r in cur.fetchall()]


def _rowless(cur):
    """The copy's tagged files whose track holds no row of their album: the
    carry pushes only a track with a sealed slot (round 3, Medium 1)."""
    cur.execute("""SELECT f.raw_track_name AS t FROM media_files f
                     JOIN album_variants av ON av.id = f.album_variant_id
                    WHERE f.track_number IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM album_tracks at
                                       WHERE at.album_id = av.album_id AND at.track_id = f.track_id)
                    ORDER BY 1""")
    return [r["t"] for r in cur.fetchall()]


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
        assert _slots(cur, album) == [(1, n, "mb", t + SUFFIX, True) for n, (t, _) in enumerate(SONGS[:3], 1)] + [
            (1, 4, "mb", "Gulls", False)]
        cur.execute("SELECT t.title FROM listening_history h JOIN tracks t ON t.id = h.track_id")
        assert [r["title"] for r in cur.fetchall()] == ["Harbour Song" + SUFFIX]
        cur.execute("SELECT count(*) AS n FROM tracks WHERE title IN ('Harbour Song', 'Low Tide', 'Ferry')")
        assert cur.fetchone()["n"] == 0
        assert st["slots_onto_copies"] == 3
        assert _settle()["slots_onto_copies"] == 0
        assert _slots(cur, album)[0] == (1, 1, "mb", "Harbour Song" + SUFFIX, True)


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
        assert _slots(cur, album)[0] == (1, 1, "mb", "Harbour Song", False)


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
        assert [(s[1], s[3]) for s in _slots(cur, album)] == [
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
        assert [(s[1], s[3]) for s in _slots(cur, album)] == [
            (1, "Harbour Song"), (2, "Low Tide"), (3, "Ferry"), (4, "Gulls")]


def test_a_seed_slot_the_settle_moves_is_this_node_s_own_to_seal(node):
    """On a node whose phantom came from the seed the slots are the
    master's, sealed. The move onto the copy's file's track sheds that seal
    and no node re-seals another's row, so the moved slot becomes this
    node's own — the next signing pass seals it and the copy's track
    travels; the slots it did not move stay the master's, sealed. Red
    before: the moved slot stayed imported, unsealed for good (review
    round 3, L6)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("UPDATE album_tracks SET imported = true, author_pubkey = %s, signature = %s "
                    "WHERE album_id = %s", ("aa" * 32, "5e" * 64, album))
        _bind(cur, "Harbour Song" + SUFFIX, recs[0])
        assert _settle()["slots_onto_copies"] == 1
        cur.execute("SELECT position, imported, signature IS NULL AS bare FROM album_tracks "
                    "WHERE album_id = %s ORDER BY 1", (album,))
        assert [(r["position"], r["imported"], r["bare"]) for r in cur.fetchall()] == [
            (1, False, True), (2, True, False), (3, True, False), (4, True, False)]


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
        assert _slots(cur, album)[0] == (1, 1, "mb", "Harbour Song" + SUFFIX, True)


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


def _materialise(conn):
    import sign_audio
    with _cur(conn) as cur:
        return sign_audio._materialize_owned_tracklists(cur)


def _studies_whole(cur, album):
    rest = [n for n in range(14, 26) if n != 19]
    assert _slots(cur, album) == (
        [(1, n, "mb", f"#{n}", True) for n in range(1, 13)]
        + [(1, 13, "tag", "#19 (Stone Take)", True), (1, 14, "tag", "Th1 [Evening]", True),
           (1, 15, "tag", "Room Orc. 19.53", True)]
        + [(2, 1, "mb", "Opal Calx", True)] + [(2, k, "mb", f"#{n}", True) for k, n in zip(range(2, 13), rest)])
    assert _rowless(cur) == []


def test_a_copy_numbering_two_discs_as_one_leaves_musicbrainz_s_tracklist_whole(node):
    """The second disc's slots go onto the copy's tracks #14–#25, and the
    copy's rows never stand beside them: no second place of a track the
    tracklist holds, and #19 (a take MusicBrainz lacks), 26 and 27 laid
    past the first disc's last place, 13–15 — every file on a row, no hole.
    Red before: the second disc stayed on its phantom tracks and the copy's
    rows #14–#27 opened a hole at 13 of the first; on the round-2 rule #19,
    26 and 27 held no row (review round 3, Medium 1)."""
    with _cur(node) as cur:
        album = _studies(cur)
        _settle()
        _materialise(node)
        _studies_whole(cur, album)
        assert _materialise(node) == []


def test_a_tracklist_numbering_on_across_discs_stays_musicbrainz_s_numbering(node):
    """MusicBrainz's second disc numbered on from the first (13–24, as the
    master's copy holds a 36-track album: 1–18, 19–36), and a copy of one
    disc 1–24: the second disc's slots go onto the copy's tracks and the
    copy's rows #13–#24 never stand beside them as the first disc's. With
    the second disc read as a part, the first build wrote all twelve."""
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
        _materialise(node)
        assert [s[:5] for s in _slots(cur, album)] == (
            [(1, n, "mb", f"Tide {n:02d}", True) for n in range(1, 13)]
            + [(2, n, "mb", f"Tide {n:02d}", True) for n in range(13, 25)])
        assert _materialise(node) == []


def test_the_rows_a_copy_broke_a_pick_s_tracklist_with_go_at_the_next_signing(node):
    """The master's state as 0.3.5 left it — the copy's rows #14–#27 on the
    first disc beside MusicBrainz's, the album a pick of the seed: the
    second places go, and the rows past the hole are laid on from 13, a
    pick's too (its tracklist is the seed's export, whole)."""
    with _cur(node) as cur:
        album = _studies(cur)
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (album,))
        cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms, source)
                       SELECT av.album_id, f.track_id, 1, f.track_number, 300000, 'tag'
                         FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id
                        WHERE f.track_number >= 14 ON CONFLICT DO NOTHING""")
        _settle()
        _materialise(node)
        _studies_whole(cur, album)


@pytest.mark.parametrize("minted", ("as it stands", "under a merged MBID", "under a merged MBID, answered",
                                    "with another release's recording"))
def test_the_copy_s_files_past_musicbrainz_s_last_place_are_laid_after_it_in_the_copy_s_order(
        node, monkeypatch, minted):
    """A pregap file at 0, a bonus at 5 and a hidden track at 7 past a hole:
    each keeps a row, laid past MusicBrainz's last place in the copy's
    order, compacted — 5, 6, 7. Red on the round-2 rule: the pregap and the
    hidden track held no row, their analysis off every sealed slot (review
    round 3, Medium 1). A slot minted under an MBID MusicBrainz has merged
    since is the medium's recording still, on the dump (its redirect) and
    on a node fed by slices (the answer's forward), and a slot whose
    recording is another release's holds its place still: the slots are
    as many as the medium's tracks, the disc MusicBrainz's numbering — the
    copy's file of the slot's song, a track of its own, laid with the rest.
    Red on the first round-3 build, which read a merged MBID as another
    recording, and asked every slot's recording of the medium: on the
    master's copy a box numbered on across two discs, a third of its slots
    on compilations' recordings, went to the copy's numbering, 18 of its
    tracks at two places. Beside the merged MBID the slot at 4 is a longer
    edition's recording, and that edition (six tracks) shares as many of
    the slots' recordings as the medium does when the merge is misread:
    read with its redirect or its forward, the medium holds most and the
    disc is whole; misread, the edition wins and the disc is the copy's
    (review round 4, L4: without the merge's reading this case is red)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        if minted == "with another release's recording":
            cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 2",
                        (mbid(), album))
        elif minted != "as it stands":
            merged, longer = mbid(), mbid()
            edition = [recs[0], recs[2], longer, mbid(), mbid(), mbid()]
            cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 2",
                        (merged, album))
            cur.execute("UPDATE album_tracks SET recording_mbid = %s WHERE album_id = %s AND position = 4",
                        (longer, album))
            if minted == "under a merged MBID":
                cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                            "SELECT %s, id FROM mb_recording WHERE gid = %s", (merged, recs[1]))
                cur.execute("SELECT g.id, g.artist_credit FROM mb_release_group g JOIN albums a "
                            "ON a.musicbrainz_id = g.gid WHERE a.id = %s", (album,))
                g = cur.fetchone()
                Slice(cur.connection.cursor()).release(
                    mbid(), "Lanterns (Expanded)", g["id"], g["artist_credit"],
                    [(f"Edition {n}", 200000 + n, r) for n, r in enumerate(edition, 1)])
            else:
                cur.execute("INSERT INTO mbws_answers (kind, mbid, status, target) "
                            "VALUES ('recording', %s, 'forwarded', %s)", (merged, recs[1]))
        _scan("Lanterns", [(1, 0, "Pregap Hiss", 4.0), (1, 5, "Pier Bonus", 180.0), (1, 7, "Hidden Track", 90.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        if minted == "under a merged MBID, answered":
            import mb_answers
            cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
            release = mbid()
            cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%s, 'Lanterns', %s)",
                        (release, cur.fetchone()["g"]))
            for n, ((t, ms), r) in enumerate(zip(SONGS, recs), 1):
                cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
                            "VALUES (%s, 1, %s, %s, %s, %s)", (release, n, t, ms, r))
            cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
            longer_release = mbid()
            cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) "
                        "VALUES (%s, 'Lanterns (Expanded)', %s)", (longer_release, cur.fetchone()["g"]))
            for n, r in enumerate(edition, 1):
                cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
                            "VALUES (%s, 1, %s, %s, %s, %s)", (longer_release, n, f"Edition {n}", 200000 + n, r))
            cur.execute("TRUNCATE mb_track")
            monkeypatch.setattr(mb_answers, "required", lambda: True)
        _materialise(node)
        laid = ["Pregap Hiss", "Pier Bonus", "Hidden Track"]
        if minted == "with another release's recording":
            laid[1:1] = ["Low Tide" + SUFFIX]
        elif minted != "as it stands":
            laid[1:1] = ["Gulls" + SUFFIX]
        assert [s[:4] for s in _slots(cur, album)][4:] == [
            (1, n, "tag", t) for n, t in enumerate(laid, 5)]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def test_a_seed_s_tracklist_with_rows_laid_past_musicbrainz_s_last_place_stays_musicbrainz_s_numbering(node):
    """The seed's pick as the master holds it: MusicBrainz's four slots and,
    past them, the three rows its copy laid there — all of them arrive as
    MusicBrainz's (a row's source does not travel), imported and sealed.
    This node's own copy, titled its own way, has bonus files at 9 and 12:
    they are laid past the last place, 8 and 9, and the disc stays one
    numbering with no hole. Red on round 3's reading: seven slots against a
    medium of four, the disc was the copy's, its bonus rows at 9 and 12
    (review round 4, M1)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        for n, title in enumerate(("Pregap Hiss", "Pier Bonus", "Hidden Track"), 5):
            track = str(uuid.uuid4())
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
            cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms) "
                        "VALUES (%s, %s, 1, %s, 90000)", (album, track, n))
        cur.execute("UPDATE album_tracks SET imported = true, author_pubkey = %s, signature = %s "
                    "WHERE album_id = %s", ("aa" * 32, "5e" * 64, album))
        _scan("Lanterns", [(1, 9, "Coast Demo", 150.0), (1, 12, "Harbour Song (Live)", 210.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)][4:] == [
            (1, 5, "mb", "Pregap Hiss"), (1, 6, "mb", "Pier Bonus"), (1, 7, "mb", "Hidden Track"),
            (1, 8, "tag", "Coast Demo"), (1, 9, "tag", "Harbour Song (Live)")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


@pytest.mark.parametrize("held", ("the dump", "the answers"))
def test_a_disc_with_a_data_track_s_slot_is_musicbrainz_s_numbering(node, monkeypatch, held):
    """An enhanced CD: four audio tracks and a data track, which the mint
    writes a slot for (both mints do: the dump's tracklist and MusicBrainz's
    answer carry it) while the medium's count is its audio's. The disc is
    MusicBrainz's numbering still: the copy's bonus at 7 is laid at 6, past
    the data track's slot. Red on round 3's reading: five slots against
    four tracks, the disc the copy's, the bonus at 7 past a hole (review
    round 4, L1)."""
    with _cur(node) as cur:
        s = Slice(cur.connection.cursor())
        artist_mbid, credit = _artist(s)
        group, recs, data = mbid(), [mbid() for _ in SONGS], mbid()
        s.release(mbid(), "Lanterns", s.release_group(group, "Lanterns", credit), credit,
                  [(t, ms, r) for (t, ms), r in zip(SONGS, recs)] + [("Enhanced Content", 1000, data)])
        cur.execute("UPDATE mb_track SET is_data_track = true WHERE recording = "
                    "(SELECT id FROM mb_recording WHERE gid = %s)", (data,))
        album = _mint(group, "Lanterns", artist_mbid)
        assert len(_slots(cur, album)) == 5
        _scan("Lanterns", [(1, n, t + SUFFIX, ms / 1000 + 0.3) for n, (t, ms) in enumerate(SONGS, 1)]
              + [(1, 7, "Pier Bonus", 180.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        if held == "the answers":
            import mb_answers
            release = mbid()
            cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%s, 'Lanterns', %s)",
                        (release, group))
            for n, ((t, ms), r) in enumerate(zip(SONGS, recs), 1):
                cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
                            "VALUES (%s, 1, %s, %s, %s, %s)", (release, n, t, ms, r))
            cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording, is_data) "
                        "VALUES (%s, 1, 5, 'Enhanced Content', 1000, %s, true)", (release, data))
            cur.execute("TRUNCATE mb_track")
            monkeypatch.setattr(mb_answers, "required", lambda: True)
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)][4:] == [
            (1, 5, "mb", "Enhanced Content"), (1, 6, "tag", "Pier Bonus")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def _carried(cur, album, track, position, title=None):
    """A row another node sealed, as the seed and the carry land it: `mb`
    (a row's source does not travel), imported. A new track when `title`."""
    if title:
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (track, title))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms, imported, "
                "author_pubkey, signature) VALUES (%s, %s, 1, %s, 150000, true, %s, %s)",
                (album, track, position, "aa" * 32, "5e" * 64))


def _track_of(cur, raw_title):
    cur.execute("SELECT track_id::text AS t FROM media_files WHERE raw_track_name = %s", (raw_title,))
    return cur.fetchone()["t"]


def test_a_row_another_node_laid_on_the_copy_s_track_never_takes_the_place_of_its_own(node):
    """The master's copy laid its bonus at 5, past MusicBrainz's four, and
    sealed it; the seed carries it here as MusicBrainz's. This node owns
    the same CD — the same track — and its own row of it stands at 7. The
    carried row is not MusicBrainz's place: the node's own row stays, laid
    after it at 6; both rows of the track stand, as on the copy's numbering.
    Red on round 4: the carried row read as MusicBrainz's place, and the
    node's own sealed row went (review round 4, M1)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        _scan("Lanterns", [(1, 7, "Pier Bonus", 180.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        bonus = _track_of(cur, "Pier Bonus")
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, source, author_pubkey, "
                    "signature) VALUES (%s, %s, 1, 7, 'tag', %s, %s)", (album, bonus, "ab" * 32, "cd" * 64))
        _carried(cur, album, bonus, 5)
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)][4:] == [(1, 5, "mb", "Pier Bonus"), (1, 6, "tag", "Pier Bonus")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def test_a_row_another_node_laid_keeps_the_copy_s_track_a_row_when_none_of_its_own_is_there(node):
    """The common order on a fresh node: the seed first — the master's
    tracklist, MusicBrainz's four and its copy's bonus laid at 5, all
    imported and sealed — then a scan of the same CD, the bonus file on
    that track. The first pass finds the author's row of the track: it
    keeps the track, and no second row is laid. Red on round 5: the
    author's row past the last kept nothing, and the bonus was laid again
    at 6 — two rows of one track for good (no pass moves either, the
    shared-slots settle skips a copy's track) (review round 5, M1)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        _scan("Lanterns", [(1, 5, "Pier Bonus", 180.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        cur.execute("UPDATE album_tracks SET imported = true, author_pubkey = %s, signature = %s "
                    "WHERE album_id = %s", ("aa" * 32, "5e" * 64, album))
        _carried(cur, album, _track_of(cur, "Pier Bonus"), 5)
        assert _materialise(node) == []
        assert [s[:4] for s in _slots(cur, album)] == [
            (1, n, "mb", t + SUFFIX) for n, (t, _) in enumerate(SONGS, 1)] + [(1, 5, "mb", "Pier Bonus")]
        assert _rowless(cur) == []


def test_a_slot_this_node_minted_past_musicbrainz_s_last_place_keeps_its_track(node):
    """This node's own mint wrote a fifth slot where the medium its slots
    share most with has four (on the master's data, a 12-slot disc over an
    11-track medium whose twelfth recording the dump lacks), and the copy's
    file of that slot's track stands on it: the slot is this node's own, and
    the track holds no second row. Pins round 5's reading of a place past
    the last — only an imported row there is another node's."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        _scan("Lanterns", [(1, 5, "Coda", 120.0)])
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms) "
                    "VALUES (%s, %s, 1, 5, %s, 120000)", (album, _track_of(cur, "Coda"), mbid()))
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)][4:] == [(1, 5, "mb", "Coda")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def test_a_tracklist_carried_from_its_second_place_numbers_no_disc(node):
    """A partial carry: MusicBrainz's slots 2–4 of a medium of four and a
    peer's row at 5 — as many slots as the medium's tracks, every place from
    2 to 5 held, but not from the disc's first. The disc is the copy's
    numbering: file 1's row at 1. Red on round 4: read as MusicBrainz's,
    file 1 laid at 6 past a hole at 1 (review round 4, L3)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s AND position = 1", (album,))
        _carried(cur, album, str(uuid.uuid4()), 5, "Night Ferry")
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)] == [(1, 1, "tag", "Harbour Song" + SUFFIX)] + [
            (1, n, "mb", t + SUFFIX) for n, (t, _) in enumerate(SONGS[1:], 2)] + [(1, 5, "mb", "Night Ferry")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def test_a_row_carried_past_musicbrainz_s_last_place_leaves_the_places_before_it_to_the_copy(node):
    """A peer's row carried at 7, nothing at 5–6: the copy's bonuses are
    laid at 5 and 6, and the next one past the carried row, at 8 — no hole.
    Red on round 4: laid after the disc's highest row, 8–10, a hole at 5–6
    (review round 4, L4)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        _carried(cur, album, str(uuid.uuid4()), 7, "Night Ferry")
        _scan("Lanterns", [(1, 5, "Pier Bonus", 180.0), (1, 6, "Hidden Track", 90.0), (1, 9, "Coast Demo", 150.0)])
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        _settle()
        _materialise(node)
        assert [s[:4] for s in _slots(cur, album)][4:] == [
            (1, 5, "tag", "Pier Bonus"), (1, 6, "tag", "Hidden Track"), (1, 7, "mb", "Night Ferry"),
            (1, 8, "tag", "Coast Demo")]
        assert _rowless(cur) == []
        assert _materialise(node) == []


def test_an_import_of_tracklists_and_the_copies_rows_take_the_derives_lock_in_one_order(
        node, scratch_dsn, monkeypatch):
    """The seed lands two tracklists: one at a place this node's mint holds
    for the same recording, which its author's row takes (_take_places, a
    merge: the derives' lock), and one on an album whose copy has a file
    with no row yet — the place the signing pass's write takes. The import
    holds its rows uncommitted while the pass starts. Both finish: the
    import took the lock before its first row, so the pass waits at its
    start. Red on round 4: the import took the lock only to take the place,
    after its rows — the pass held it and waited on the import's row at the
    copy's place, the import waited on the lock: a deadlock (review round
    4, L2)."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    import seed_import
    import sign_audio
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    _scan("Harbour Days", [(1, 1, "Shared Song", 200.0)])
    night, old, new, opening, rec = (str(uuid.uuid4()) for _ in range(5))
    with _cur(node) as cur:
        cur.execute("SELECT av.album_id::text AS a FROM album_variants av JOIN albums al ON al.id = av.album_id "
                    "WHERE al.title = 'Harbour Days'")
        days = cur.fetchone()["a"]
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Night Lines')", (night,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Night Line')", (old,))
        cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms) "
                    "VALUES (%s, %s, 1, 1, %s, 200000)", (night, old, rec))
    seal = {"author_pubkey": "aa" * 32, "signature": "5e" * 64}
    structural = {
        "tracks": [{"id": new, "title": "Night Line (Single)"}, {"id": opening, "title": "Harbour Opening"}],
        "album_tracks": [{"album_id": night, "track_id": new, "disc": 1, "position": 1, "recording_mbid": rec,
                          "length_ms": 200000, **seal},
                         {"album_id": days, "track_id": opening, "disc": 1, "position": 1,
                          "length_ms": 200000, **seal}]}
    monkeypatch.setattr(sign_audio, "load_signing_key", lambda s: Ed25519PrivateKey.generate())
    written, go = threading.Event(), threading.Event()

    class Held(psycopg2.extensions.cursor):
        def execute(self, query, args=None):
            out = super().execute(query, args)
            if not written.is_set() and "INSERT INTO album_tracks" in str(query):
                written.set()
                assert go.wait(20)
            return out

    importing = psycopg2.connect(scratch_dsn, cursor_factory=Held)
    signing_conn = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        with ThreadPoolExecutor(2) as pool:
            landing = pool.submit(seed_import.insert_structural, importing, structural)
            try:
                written.wait(20)
                assert written.is_set(), landing.exception(0)   # the import's rows written, not committed
                signing = pool.submit(sign_audio.sign, signing_conn)
                end = time.monotonic() + 20
                with _cur(node) as cur:
                    while not signing.done() and time.monotonic() < end:
                        cur.execute("SELECT count(*) AS n FROM pg_stat_activity "
                                    "WHERE datname = current_database() AND wait_event_type = 'Lock'")
                        if cur.fetchone()["n"]:
                            break
                        time.sleep(0.02)
            finally:
                go.set()
            landing.result(30)
            signing.result(30)
    finally:
        importing.close()
        signing_conn.close()
    with _cur(node) as cur:
        cur.execute("SELECT track_id::text AS t FROM album_tracks WHERE album_id = %s", (night,))
        assert [r["t"] for r in cur.fetchall()] == [new]
        assert _rowless(cur) == []


def test_a_removal_of_files_judges_between_the_materializer_s_read_and_its_commit(node, scratch_dsn, monkeypatch):
    """A copy's file goes (a Rescan's yes) while the signing pass is writing
    the copies' rows: its read saw the file, its write is not committed.
    The removal waits for the write (the derives' lock, which the prune's
    drop_tag_slots holds too) and then takes the row it left: the album
    keeps a row for the file that stays, none for the one that went. Red
    before: the removal committed in between, judged no row of the file's,
    and the pass then wrote one — a row of a file that is gone, which no
    removal comes back for (review round 4, L2)."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    import scanner
    import sign_audio
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    _scan("Harbour Days", [(1, 1, "Shared Song", 200.0), (1, 2, "Only Here", 210.0)])
    _scan("Best of the Harbour", [(1, 1, "Shared Song", 200.0)])
    with _cur(node) as cur:
        cur.execute("""SELECT f.id, f.track_id::text AS t FROM media_files f
                         JOIN album_variants av ON av.id = f.album_variant_id
                         JOIN albums al ON al.id = av.album_id
                        WHERE f.raw_track_name = 'Shared Song' ORDER BY al.title""")
        best, days = cur.fetchall()
        assert best["t"] == days["t"]               # the best-of keeps the track
    monkeypatch.setattr(sign_audio, "load_signing_key", lambda s: Ed25519PrivateKey.generate())
    written, go = threading.Event(), threading.Event()

    class Held(psycopg2.extras.RealDictCursor):
        def execute(self, query, args=None):
            out = super().execute(query, args)
            if not written.is_set() and "INSERT INTO album_tracks" in str(query):
                written.set()
                assert go.wait(20)
            return out

    stage = psycopg2.connect(scratch_dsn, cursor_factory=Held)
    try:
        with ThreadPoolExecutor(2) as pool:
            signing = pool.submit(sign_audio.sign, stage)
            try:
                written.wait(20)
                assert written.is_set(), signing.exception(0)   # the copies' rows written, not committed
                removal = pool.submit(scanner._prune_files, [days["id"]], scanner._prune_stats(),
                                      dry_run=False, progress_cb=None, cancel_check=None)
                end = time.monotonic() + 20
                with _cur(node) as cur:
                    while not removal.done() and time.monotonic() < end:
                        cur.execute("SELECT count(*) AS n FROM pg_stat_activity "
                                    "WHERE datname = current_database() AND wait_event_type = 'Lock'")
                        if cur.fetchone()["n"]:
                            break
                        time.sleep(0.02)
            finally:
                go.set()
            signing.result(20)
            removal.result(20)
    finally:
        stage.close()
    with _cur(node) as cur:
        cur.execute("""SELECT t.title FROM album_tracks at JOIN tracks t ON t.id = at.track_id
                         JOIN albums al ON al.id = at.album_id
                        WHERE al.title = 'Harbour Days' ORDER BY 1""")
        assert [r["title"] for r in cur.fetchall()] == ["Only Here"]
        cur.execute("""SELECT count(*) AS n FROM album_tracks at JOIN albums al ON al.id = at.album_id
                        WHERE al.title = 'Best of the Harbour'""")
        assert cur.fetchone()["n"] == 1


def test_a_deluxe_copy_over_a_standard_tracklist_keeps_a_row_for_each_file(node):
    """A deluxe copy of 20, reordered, over MusicBrainz's standard 12: the
    twelve on MusicBrainz's slots, the eight others laid 13–20 in the
    copy's order, every file on a row, and the next signing changes
    nothing. Red on the round-2 rule: the copy's 11 and 17–20 held no row
    (the reviewer's shape, round 3)."""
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
        _materialise(node)
        held = _slots(cur, album)
        assert [h[:4] for h in held] == (
            [(1, k, "mb", f"Shore {k}" + SUFFIX) for k in range(1, 13)]
            + [(1, 12 + i, "tag", f"Extra {n}") for i, n in enumerate(extras, 1)])
        assert _rowless(cur) == []
        assert _materialise(node) == [] and _slots(cur, album) == held


def test_a_disc_where_musicbrainz_s_slots_are_a_part_stays_the_copy_s_to_fill(node):
    """MusicBrainz's slots at 2 and 4 alone — another edition's leftovers
    (on the master's copy, 3 of them beside a copy of 15) — number no disc:
    the copy's rows fill the places they leave, its files whose places the
    leftovers hold are laid past the disc's last (their tracks are not the
    leftovers': nothing bound them), and all stay at the next signing."""
    with _cur(node) as cur:
        album, _recs = _lanterns(cur)
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s AND position IN (1, 3)", (album,))
        assert len(_materialise(node)) == 4
        assert [s[:4] for s in _slots(cur, album)] == [
            (1, 1, "tag", "Harbour Song" + SUFFIX), (1, 2, "mb", "Low Tide"), (1, 3, "tag", "Ferry" + SUFFIX),
            (1, 4, "mb", "Gulls"), (1, 5, "tag", "Low Tide" + SUFFIX), (1, 6, "tag", "Gulls" + SUFFIX)]
        assert _rowless(cur) == []
        assert _materialise(node) == []
        assert len(_slots(cur, album)) == 6


def test_a_leftover_slot_on_a_file_s_track_leaves_the_copy_s_numbering_whole(node):
    """Another edition's one slot, at 3, of the recording the copy's file 1
    holds: the settle puts it on the file's track, and the copy's own row of
    that track stays at 1 — the disc is the copy's numbering; taking the row
    would leave a hole there (four such discs on the master's copy with the
    first build). File 3's place is the leftover's: its row is laid past
    the disc's last place (round 2 left it none)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s AND position > 1", (album,))
        cur.execute("UPDATE album_tracks SET position = 3 WHERE album_id = %s", (album,))
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        assert _settle()["slots_onto_copies"] == 1
        _materialise(node)
        held = _slots(cur, album)
        assert [s[:4] for s in held] == [(1, 1, "tag", "Harbour Song" + SUFFIX), (1, 2, "tag", "Low Tide" + SUFFIX),
                                         (1, 3, "mb", "Harbour Song" + SUFFIX), (1, 4, "tag", "Gulls" + SUFFIX),
                                         (1, 5, "tag", "Ferry" + SUFFIX)]
        assert _rowless(cur) == []
        assert _materialise(node) == [] and _slots(cur, album) == held


@pytest.mark.parametrize("held", ("the release", "the release, answered", "nothing of the group"))
def test_a_leftover_slot_at_the_first_place_is_no_tracklist_and_costs_no_file_its_row(node, monkeypatch, held):
    """Another edition's one slot, at 1, of the recording the copy's file 3
    holds. Where the node holds the group's release (a medium of four: the
    dump's, or on a node fed by slices MusicBrainz's answer), the slot is a
    part, read exactly: the disc is the copy's, file 1's place the
    leftover's and its row laid at 5. Where it holds nothing of the group,
    the slot's places read as a whole tracklist of one: the copy's other
    rows laid after it, 2–4 — their order the cost, never a row. Red on the
    round-2 rule: files 1 and 4 held no row (review round 3, Medium 2)."""
    with _cur(node) as cur:
        album, recs = _lanterns(cur)
        cur.execute("DELETE FROM album_tracks WHERE album_id = %s AND position <> 3", (album,))
        cur.execute("UPDATE album_tracks SET position = 1 WHERE album_id = %s", (album,))
        for (t, _), r in zip(SONGS, recs):
            _bind(cur, t + SUFFIX, r)
        assert _settle()["slots_onto_copies"] == 1
        if held != "the release":
            cur.execute("TRUNCATE mb_track")
        if held == "the release, answered":
            import mb_answers
            cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
            release = mbid()
            cur.execute("INSERT INTO mbws_releases (mbid, title, release_group) VALUES (%s, 'Lanterns', %s)",
                        (release, cur.fetchone()["g"]))
            for n, ((t, ms), r) in enumerate(zip(SONGS, recs), 1):
                cur.execute("INSERT INTO mbws_tracks (release, disc, position, title, length_ms, recording) "
                            "VALUES (%s, 1, %s, %s, %s, %s)", (release, n, t, ms, r))
            monkeypatch.setattr(mb_answers, "required", lambda: True)
        _materialise(node)
        held_rows = [s[:4] for s in _slots(cur, album)]
        if held != "nothing of the group":
            assert held_rows == [(1, 1, "mb", "Ferry" + SUFFIX), (1, 2, "tag", "Low Tide" + SUFFIX),
                                 (1, 3, "tag", "Ferry" + SUFFIX), (1, 4, "tag", "Gulls" + SUFFIX),
                                 (1, 5, "tag", "Harbour Song" + SUFFIX)]
        else:
            assert held_rows == [(1, 1, "mb", "Ferry" + SUFFIX), (1, 2, "tag", "Harbour Song" + SUFFIX),
                                 (1, 3, "tag", "Low Tide" + SUFFIX), (1, 4, "tag", "Gulls" + SUFFIX)]
        assert _rowless(cur) == []
        assert _materialise(node) == []


# -- D2: the group the album holds -----------------------------------------------

def _grouped(cur, confidence, sealed=False):
    """An owned album with a group of `confidence`, its one file bound."""
    album = Library(cur.connection.cursor(), ARTIST).album(f"Grouped {uuid.uuid4().hex[:8]}", [("Song", 200.0)])
    group = mbid()
    cur.execute("""UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = %s::mb_match_confidence,
                          imported = %s, signature = %s
                    WHERE id = %s""",
                (group, confidence, sealed, "5e" * 64 if sealed else None, album))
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


@pytest.mark.parametrize("confidence, sealed", [
    (None, False),                  # the mint's: the album holds its tracklist
    ("positional", False), ("ai", False), ("user", False),
    ("overlap_verified", True),     # another node's word, sealed
])
def test_a_group_another_tier_set_stays_whatever_the_plan_finds(node, confidence, sealed):
    """Cleared by a plan that finds none (the seed pick's shape, below),
    replaced by one that finds another (a mint of one group, the copy's
    titles voting a second), relabelled by one that finds the same: none
    happens, each counted where the plans differ."""
    from canon import content
    with _cur(node) as cur:
        album, group = _grouped(cur, confidence, sealed)
        held = _group(cur, album)
        for rg in (None, mbid(), group):
            st = _apply([(album, group)], rg)
            assert _group(cur, album) == held
            assert st["held_groups_kept"] == (rg != group)
        # the resolve reads the copy against it (the re-pick's group)
        cur.execute(content._HELD_GROUP_SQL, {"albums": [album]})
        assert [r["rg"] for r in cur.fetchall()] == [group]


def test_the_release_of_the_plan_s_group_lands_only_where_the_album_holds_that_group(node, monkeypatch):
    """On a node fed by slices the apply keeps the release that covered the
    album on its copies — of the group the album then holds: none where a
    minted group stays against the plan's other one, none where an album
    another node sealed keeps no group, the release where the plan agrees."""
    from canon import confirm
    monkeypatch.setattr(confirm, "required", lambda: True)
    with _cur(node) as cur:
        minted, group = _grouped(cur, None)
        sealed, _ = _grouped(cur, None, sealed=True)
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, signature = %s WHERE id = %s", ("6f" * 64, sealed))
        _apply([(minted, group)], mbid(), release=mbid())
        _apply([(sealed, None)], mbid(), release=mbid())
        assert _group(cur, sealed)[0] is None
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
    slots are a part of a release's stays without, and so does one another
    node sealed without a group (its seal is its author's)."""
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
        cur.execute("UPDATE albums SET musicbrainz_id = NULL, imported = true, signature = %s WHERE id = %s",
                    ("5e" * 64, album))
        assert content.regroup_minted_tracklists([str(artist_uuid(ARTIST))]) == 0
        cur.execute("UPDATE albums SET imported = false, signature = NULL WHERE id = %s", (album,))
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
        assert _slots(cur, album) == [(1, n, "mb", t, True) for n, t in enumerate(files[:9], 1)] + [
            (1, 10, "mb", "Foxes in Summer Fires", False)]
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
    from desktop import sync_client
    from tests.p2p.sealed_records import seal_track
    author, model = Ed25519PrivateKey.generate(), sync_client.model_uuid("clap")
    with _cur(node) as cur:
        album, _group_mbid, _recs, _best = _nights(cur)
        _canon()
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512) "
                    "ON CONFLICT DO NOTHING", (model,))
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
