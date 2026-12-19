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
from record_sig import MATCHER_VERSION  # noqa: E402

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
        # an earlier stamp of this node's, which no file will carry
        stale = str(uuid.uuid4())
        cur.execute("UPDATE media_files SET recording_mbid = %s", (stale,))
        cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
                       SELECT DISTINCT %s::uuid, track_id, 'overlap_verified'::mb_match_confidence, 2
                         FROM media_files""", (stale,))
    assert content.canonicalize_trackonly(guest.id, "A Guest")["artist_mbid"] == GUEST
    with node.cursor() as cur:
        cur.execute("""SELECT av.album_id::text, mf.recording_mbid::text FROM media_files mf
                         JOIN album_variants av ON av.id = mf.album_variant_id""")
        assert dict(cur.fetchall()) == {hits: comp, other: single}
        # the binding the stamps moved away from is pruned, as apply_artist prunes;
        # what the files carry is bound under this matcher
        cur.execute("SELECT recording_mbid::text, matcher_version FROM track_mbids ORDER BY 1")
        assert cur.fetchall() == sorted([(comp, MATCHER_VERSION), (single, MATCHER_VERSION)])


def test_the_track_layer_never_reads_a_group_the_ai_gave(node):
    """AI-CANON-ALBUM Q1: a group the AI canon's album tier gave is its
    judgment, never the source of a recording — its bind wakes nothing, the
    best-of's file is stamped as an ungrouped album's, with the layer's hit —
    until the cascade verifies it, which wakes the layer."""
    from canon import content
    from uuid_utils import artist_uuid
    with node.cursor() as cur:
        guest = Library(cur, "A Guest")
        hits = guest.album("Hits", [("Song", 200.0)])
        owner_id = str(artist_uuid("Various Artists"))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Various Artists')", (owner_id,))
        cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s", (owner_id, hits))
        cur.execute("UPDATE artists SET last_mb_sync = now() WHERE id = %s", (guest.id,))
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai' WHERE id = %s",
                    (COMP_RG, hits))
        cur.execute("SELECT last_mb_sync IS NOT NULL FROM artists WHERE id = %s", (guest.id,))
        assert cur.fetchone() == (True,)
        s = Slice(cur)
        c_guest = s.credit((s.artist(GUEST, "A Guest"), "A Guest"))
        single, in_group = str(uuid.uuid4()), str(uuid.uuid4())
        s.release(str(uuid.uuid4()), "Hits", s.release_group(COMP_RG, "Hits", c_guest), c_guest,
                  [("Song", 203000, in_group)])
        s.release(str(uuid.uuid4()), "Song", s.release_group(str(uuid.uuid4()), "Song", c_guest, "Single"),
                  c_guest, [("Song", 200500, single)])
    assert content.canonicalize_trackonly(guest.id, "A Guest")["artist_mbid"] == GUEST
    with node.cursor() as cur:
        cur.execute("SELECT recording_mbid::text FROM media_files")
        assert cur.fetchall() == [(single,)]
        # the cascade verifies the same group: the guest's layer is due again,
        # and reads the group from then on
        cur.execute("UPDATE artists SET last_mb_sync = now() WHERE id = %s", (guest.id,))
        cur.execute("UPDATE albums SET mb_match_confidence = 'overlap_verified' WHERE id = %s", (hits,))
        cur.execute("SELECT last_mb_sync FROM artists WHERE id = %s", (guest.id,))
        assert cur.fetchone() == (None,)
    content.canonicalize_trackonly(guest.id, "A Guest")
    with node.cursor() as cur:
        cur.execute("SELECT recording_mbid::text FROM media_files")
        assert cur.fetchall() == [(in_group,)]


@pytest.mark.parametrize("guess", ("ai", "phantom"))
def test_the_track_only_verification_raises_a_guess_of_the_same_pair(node, guess):
    """B-433: the AI canon's MBID is the lowest tier: the track-only pass,
    verifying the same pair by the artist's own files, makes it its own
    ('overlap_verified'), as apply_artist does — and so the phantom canon's,
    a name and genres written while the artist had no file (B-487)."""
    from canon import content
    with node.cursor() as cur:
        guest = Library(cur, "A Guest")
        guest.album("Elsewhere", [("Song", 200.2)])
        s = Slice(cur)
        c_guest = s.credit((s.artist(GUEST, "A Guest"), "A Guest"))
        s.release(str(uuid.uuid4()), "Song", s.release_group(str(uuid.uuid4()), "Song", c_guest, "Single"),
                  c_guest, [("Song", 200500, str(uuid.uuid4()))])
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, %s)",
                    (GUEST, guest.id, guess))
    assert content.canonicalize_trackonly(guest.id, "A Guest")["artist_mbid"] == GUEST
    with node.cursor() as cur:
        cur.execute("SELECT artist_id::text, confidence::text FROM artist_mbids WHERE mbid = %s", (GUEST,))
        assert cur.fetchall() == [(guest.id, "overlap_verified")]


@pytest.mark.parametrize("group_title, by_the_guest", (("Part 2", True), ("Part 8", False)))
def test_the_track_layer_keeps_its_exact_hit_over_a_close_title_or_another_singer(node, group_title,
                                                                                    by_the_guest):
    """Review round 1 M1, L2: the best-of's group carries no "Part 8" of the
    artist's, only a close "Part 2" of hers within the 10 s (trigram 0.56,
    "Part N" no number the gate reads) — or the exact title sung by someone
    else. The exact hit stays: a close title never displaces an exact one
    (D2's ranking), and a group track must be credited to the artist."""
    from canon import content
    from uuid_utils import artist_uuid
    with node.cursor() as cur:
        guest = Library(cur, "A Guest")
        hits = guest.album("Hits", [("Part 8", 200.0)])
        owner_id = str(artist_uuid("Various Artists"))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Various Artists')", (owner_id,))
        cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s", (owner_id, hits))
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (COMP_RG, hits))
        s = Slice(cur)
        c_guest = s.credit((s.artist(GUEST, "A Guest"), "A Guest"))
        c_other = s.credit((s.artist(ARTIST, "Another Singer"), "Another Singer"))
        single = str(uuid.uuid4())
        s.release(str(uuid.uuid4()), "Hits", s.release_group(COMP_RG, "Hits", c_guest), c_guest,
                  [(group_title, 203000, str(uuid.uuid4()), c_guest if by_the_guest else c_other)])
        s.release(str(uuid.uuid4()), "Part 8", s.release_group(str(uuid.uuid4()), "Part 8", c_guest, "Single"),
                  c_guest, [("Part 8", 200500, single)])
    assert content.canonicalize_trackonly(guest.id, "A Guest")["artist_mbid"] == GUEST
    with node.cursor() as cur:
        cur.execute("SELECT recording_mbid::text FROM media_files")
        assert cur.fetchall() == [(single,)]


def _guest_file(cur, album, name, title, seconds, number):
    """A file on `album` whose track is `name`'s alone: a guest with no album of
    its own here (the track layer's)."""
    from uuid_utils import artist_uuid, track_uuid
    aid, tid = str(artist_uuid(name)), str(track_uuid(title, name))
    cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (aid, name))
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, title))
    cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')", (tid, aid))
    cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, sample_rate, bit_depth,
                                            duration_seconds, track_number, disc_number)
                   SELECT %s, av.id, av.directory_path || %s, 44100, 16, %s, %s, 1
                     FROM album_variants av WHERE av.album_id = %s""",
                (tid, f"/{number:02d}.flac", seconds, number, album))
    return aid


def test_an_album_s_group_set_or_changed_wakes_the_track_only_artists_of_its_files(node):
    """M2: the event the track layer waits on. The guest is woken; the album's
    own artist is not (its canon set the group), nor a guest with an album of
    its own; a write of the same group wakes nobody."""
    with node.cursor() as cur:
        lib = Library(cur, "Artist")
        album = lib.album("Songs", [("One", 201.0)])
        guest = _guest_file(cur, album, "A Guest", "Two", 222.0, 2)
        other = Library(cur, "Holder")
        other.album("Own", [("Mine", 180.0)])
        holder = _guest_file(cur, album, "Holder", "Three", 243.0, 3)
        assert holder == other.id
        cur.execute("UPDATE artists SET last_mb_sync = now()")

        def woken():
            cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL ORDER BY name")
            return [r[0] for r in cur.fetchall()]
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (STUDIO_RG, album))
        assert woken() == ["A Guest"]
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        cur.execute("UPDATE albums SET musicbrainz_id = %s, title = 'Songs!' WHERE id = %s", (STUDIO_RG, album))
        assert woken() == []
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (LIVE_RG, album))
        assert woken() == ["A Guest"]
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        cur.execute("UPDATE albums SET musicbrainz_id = NULL WHERE id = %s", (album,))   # a wrong group cleared
        assert woken() == ["A Guest"]
        # an artist that is primary album artist only of a mix of others' tracks has
        # no album of its own to the canon (its plan is empty): the track layer's
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        mixer = _guest_file(cur, album, "A Mixer", "Four", 264.0, 4)
        mix = Library(cur, "Someone Else").album("The Mix", [("Five", 300.0)])
        cur.execute("UPDATE album_artists SET artist_id = %s WHERE album_id = %s", (mixer, mix))
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id = %s", (STUDIO_RG, album))
        assert woken() == ["A Guest", "A Mixer"]


def test_one_pass_sets_the_group_before_the_track_layer_stamps(node):
    """M2: a guest whose name sorts first and whose only file is on the
    album artist's album; the album's group carries the guest's take. One
    canon pass binds the album, then stamps the guest's file with the group's
    take — not the guest's own single, which the layer reached first before."""
    from canon.content import canonicalize_pending
    titles, lengths = ("One", "Two", "Three", "Four"), (201000, 222000, 243000, 264000)
    with node.cursor() as cur:
        album = Library(cur, "Zed").album("Songs", [(t, ms / 1000) for t, ms in zip(titles, lengths)])
        _guest_file(cur, album, "Aardvark", "Guest Song", 200.0, 5)
        s = Slice(cur)
        c_zed = s.credit((s.artist(ARTIST, "Zed"), "Zed"))
        c_guest = s.credit((s.artist(GUEST, "Aardvark"), "Aardvark"))
        group_take, single = str(uuid.uuid4()), str(uuid.uuid4())
        s.release(str(uuid.uuid4()), "Songs", s.release_group(STUDIO_RG, "Songs", c_zed), c_zed,
                  [(t, ms, str(uuid.uuid4())) for t, ms in zip(titles, lengths)]
                  + [("Guest Song", 203000, group_take, c_guest)])
        s.release(str(uuid.uuid4()), "Guest Song",
                  s.release_group(str(uuid.uuid4()), "Guest Song", c_guest, "Single"), c_guest,
                  [("Guest Song", 200500, single)])
    st = canonicalize_pending(take_arriving=False)
    assert st["errors"] == 0
    with node.cursor() as cur:
        cur.execute("SELECT musicbrainz_id::text FROM albums WHERE id = %s", (album,))
        assert cur.fetchone() == (STUDIO_RG,)
        cur.execute("SELECT recording_mbid::text FROM media_files WHERE track_number = 5")
        assert cur.fetchone() == (group_take,)


def test_a_collaboration_is_read_only_from_recordings_its_candidates_are_credited_on(node):
    """M4: a pick reached through a candidate's track whose recording other
    performers carry (D1) says who performed, not who the artist is: the two
    performers' credit splits nothing; the candidate's own two-artist credit
    still does."""
    from canon.content import _collab_members
    with node.cursor() as cur:
        s = Slice(cur)
        cand = s.artist(REICH, "Anna")
        p1, p2 = s.artist(PLAYERS, "Mutter"), s.artist(GUEST, "Soloists")
        performers = s.credit((p1, "Mutter"), (p2, "Soloists"))
        duo = s.credit((cand, "Anna"), (p2, "Soloists"))
        by_performers, by_duo = str(uuid.uuid4()), str(uuid.uuid4())
        g = s.release_group(STUDIO_RG, "X", performers)
        s.release(str(uuid.uuid4()), "X", g, performers, [("A", 200000, by_performers, performers)])
        s.release(str(uuid.uuid4()), "Y", g, duo, [("B", 200000, by_duo, duo)])

    def plan(rec):
        return {"albums": [{"recordings": {str(uuid.uuid4()): rec}}], "artist_mbids": [REICH]}
    assert _collab_members(str(uuid.uuid4()), "Anna & Bert", plan(by_performers)) == []
    assert _collab_members(str(uuid.uuid4()), "Anna & Bert", plan(by_duo)) == [("Anna", REICH),
                                                                               ("Soloists", GUEST)]



def test_a_collaboration_keeps_every_part_of_its_name_that_musicbrainz_knows(node):
    """CANON-SYNC-1 Q7, Gladiator: "Hans Zimmer and Lisa Gerrard"'s recordings
    carry "Lisa Gerrard & Klaus Badelt" most often — a credit without Hans
    Zimmer, who is an MB artist, does not testify; the most frequent one
    that names both does; with none, the name's own parts are the members."""
    from canon.content import _collab_members
    zimmer, gerrard, badelt = (f"7b2c0000-0000-4000-8000-0000000000b{i}" for i in (1, 2, 3))
    with node.cursor() as cur:
        s = Slice(cur)
        z, g, b = s.artist(zimmer, "Hans Zimmer"), s.artist(gerrard, "Lisa Gerrard"), \
            s.artist(badelt, "Klaus Badelt")
        pair = s.credit((g, "Lisa Gerrard"), (b, "Klaus Badelt"))
        trio = s.credit((z, "Hans Zimmer"), (g, "Lisa Gerrard"), (b, "Klaus Badelt"))
        by_pair, by_trio = _recs(3), _recs(1)
        group = s.release_group(STUDIO_RG, "Gladiator", trio)
        s.release(str(uuid.uuid4()), "Gladiator", group, trio,
                  [(f"T{i}", 200000, r, pair) for i, r in enumerate(by_pair)]
                  + [("Battle", 200000, by_trio[0], trio)])

    def plan(recs):
        return {"albums": [{"recordings": {str(uuid.uuid4()): r for r in recs}}],
                "artist_mbids": [gerrard]}
    name = "Hans Zimmer and Lisa Gerrard"
    assert _collab_members(str(uuid.uuid4()), name, plan(by_pair + by_trio)) == [
        ("Hans Zimmer", zimmer), ("Lisa Gerrard", gerrard), ("Klaus Badelt", badelt)]
    assert _collab_members(str(uuid.uuid4()), name, plan(by_pair)) == [
        ("Hans Zimmer", zimmer), ("Lisa Gerrard", gerrard)]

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
