"""The album residue tier (CANON-BIND-2): an owned album no other tier gave a
release group, under an artist with an MBID, bound by its positions' lengths
to a group of the artist's recordings — only where the rule is sure; an
abstention keeps its reason and is asked again only when its inputs change.

On a real PostgreSQL built from the migrations, MusicBrainz's rows as a dump
or a slice holds them (mb_fakes.Slice), MusicBrainz's answers faked —
skipped without a cluster. The cases are the copy's (CANON-BIND-2-PROPOSAL):
two performances of "Drumming" an arbitrary order split, "Red Green Blue"'s
other edits a 120 s band let in, a soundtrack ("Flashdance") whose songs by
others did not count, a group of the copy's own title ("Forever and Ever")
the content pass went past; and CANON-COVER-1's, a soundtrack under one
artist ("Curdled") whose other artists' songs the release credits to them."""

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import mb_fakes  # noqa: E402
from mb_fakes import FakeMusicBrainz, Library, Slice, credit, drain  # noqa: E402

REICH = "7a1c0000-0000-4000-8000-0000000000a1"
LOW, HIGH = "00000000-0000-4000-8000-000000000001", "ffffffff-ffff-4fff-8fff-ffffffffffff"
TITLES = ("Part I", "Part II", "Part III", "Part IV")
FILES = (1500.0, 1200.0, 900.0, 1100.0)            # seconds


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    fake = FakeMusicBrainz().install(monkeypatch)
    yield conn, fake
    conn.close()
    pool.closeall()
    engine.dispose()


def _dump_node(cur):
    from desktop.p2p import mb_asks
    cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '\"20261121-002203\"') "
                "ON CONFLICT DO NOTHING", (mb_asks.DUMP_MARKER,))


def _reich(cur, title="Drumming", files=FILES, titles=TITLES):
    """Steve Reich, bound, with one album of `files`; (library, album, slice, credit)."""
    lib = Library(cur, "Steve Reich")
    album = lib.album(title, list(zip(titles, files)))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                (REICH, lib.id))
    s = Slice(cur)
    c = s.credit((s.artist(REICH, "Steve Reich"), "Steve Reich"))
    return lib, album, s, c


def _group(s, cur, title, c, offsets_ms, files=FILES, titles=TITLES, rg=None, recs=None,
           secondary=(), official=1):
    """A group of one release whose tracks are the files' lengths moved by
    `offsets_ms` (None: no track), its own recordings unless `recs`; and
    `official - 1` more official releases of the same tracks."""
    rg = rg or str(uuid.uuid4())
    g = s.release_group(rg, title, c)
    for name in secondary:
        cur.execute("INSERT INTO mb_release_group_secondary_type (id, name) VALUES "
                    "((SELECT coalesce(max(id), 0) + 1 FROM mb_release_group_secondary_type), %s) "
                    "ON CONFLICT DO NOTHING", (name,))
        cur.execute("INSERT INTO mb_release_group_secondary_type_join (release_group, secondary_type) "
                    "SELECT %s, id FROM mb_release_group_secondary_type WHERE name = %s", (g, name))
    recs = recs or [str(uuid.uuid4()) for _ in titles]
    tracks = [(t, round(f * 1000) + o, r) for t, f, o, r in zip(titles, files, offsets_ms, recs) if o is not None]
    rels = [s.release(str(uuid.uuid4()), title, g, c, tracks) for _ in range(official)]
    cur.execute("SELECT gid::text FROM mb_release WHERE id = %s", (rels[0],))
    return rg, cur.fetchone()[0], recs


def _residue(**kw):
    from canon import content
    return content.distill_album_residue(dry_run=False, **kw)


def _group_of(cur, album):
    cur.execute("SELECT musicbrainz_id::text, mb_match_confidence::text FROM albums WHERE id = %s", (album,))
    return cur.fetchone()


def _of_the_files(cur) -> tuple:
    """(title, group) of the one album the files are on: a pass that binds an
    album names it, and a name is an id."""
    cur.execute("SELECT DISTINCT a.title, a.musicbrainz_id::text FROM albums a JOIN album_variants v ON v.album_id = a.id")
    (row,) = cur.fetchall()
    return tuple(row)


def _asked(cur, album):
    cur.execute("SELECT reason::text, best_group::text, rival_group::text FROM album_residue_asked "
                "WHERE album_id = %s", (album,))
    return cur.fetchone()


def test_two_performances_of_one_title_are_told_apart_by_length(node):
    """Drumming: two groups of the copy's title, other recordings, every
    position within the fit of both — the order of the MBIDs decided. The
    closer one binds, clearly ahead (a second a position, half the
    difference), whatever its MBID."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (1800, -1800, 1700, -1900), rg=LOW)
        _group(s, cur, "Drumming", c, (100, -150, 120, -90), rg=HIGH)
        st = _residue()
        assert st["bound"] == 1
        assert _group_of(cur, album) == (HIGH, "overlap_verified")
        assert _asked(cur, album) is None


def test_an_album_it_binds_goes_into_the_row_that_has_its_artists_id(node):
    """The files are tagged "Steve Reich & Musicians" and read as Steve
    Reich's; the seed's pick of the group stands under his name. Until the
    album had the group nothing said the two were one (CANON-WHOLE-1)."""
    from uuid_utils import album_uuid
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (100, -150, 120, -90), rg=HIGH)
        tagged, pick = str(album_uuid("Drumming", "Steve Reich & Musicians")), str(album_uuid("Drumming", "Steve Reich"))
        cur.execute("UPDATE albums SET id = %s WHERE id = %s", (tagged, album))
        cur.execute("UPDATE album_variants SET raw_artist = 'Steve Reich & Musicians'")
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Drumming', %s, true)", (pick, HIGH))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists", (pick,))
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 7)", (pick,))
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        st = _residue()
        assert (st["bound"], st["rekeyed"]) == (1, 1)
        cur.execute("SELECT id::text, (SELECT count(*) FROM album_variants v WHERE v.album_id = a.id) FROM albums a")
        assert cur.fetchall() == [(pick, 1)]
        cur.execute("SELECT DISTINCT ar.last_mb_sync IS NULL FROM artists ar JOIN track_artists ta ON ta.artist_id = ar.id")
        assert cur.fetchall() == [(True,)]          # the joined card is dealt with its fellows at his next pass


def test_two_groups_too_close_to_tell_apart_abstain_with_both_named(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (900, -900, 1000, -1000), rg=LOW)
        _group(s, cur, "Drumming", c, (400, -500, 500, -400), rg=HIGH)
        st = _residue()
        assert (st["bound"], st["abstained"]) == (0, {"near_tie": 1})
        assert _group_of(cur, album) == (None, None)
        assert _asked(cur, album) == ("near_tie", HIGH, LOW)


def test_a_rival_fitting_a_position_the_pick_does_not_is_a_near_tie(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (100, 100, 100, 30000), rg=LOW)      # the first three fit
        _group(s, cur, "Drumming", c, (None, 1900, 1900, 1900), rg=HIGH)   # the last three, further off
        assert _residue()["abstained"] == {"near_tie": 1}
        assert _asked(cur, album) == ("near_tie", LOW, HIGH)


def test_a_group_of_the_same_recordings_is_a_duplicate_the_more_official_one_binds(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _rg, _rel, recs = _group(s, cur, "Drumming", c, (0, 0, 0, 0), rg=LOW)
        _group(s, cur, "Drumming", c, (300, 300, 300, 300), rg=HIGH, recs=recs, official=2)
        assert _residue()["bound"] == 1
        assert _group_of(cur, album)[0] == HIGH


def test_a_long_work_close_to_neither_group_is_no_lead(node):
    """Both groups within 2 % of a long work, the pick a second a position
    closer but not half as far: a lead within the band's own width."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (10000, 10000, 10000, 10000), rg=LOW)
        _group(s, cur, "Drumming", c, (12000, 12000, 12000, 12000), rg=HIGH)
        assert _residue()["abstained"] == {"near_tie": 1}
        assert _asked(cur, album) == ("near_tie", LOW, HIGH)


def test_other_edits_within_the_band_cover_nothing(node):
    """Red Green Blue: the band (_RG_DURTOL) found the group's other edits,
    and the name bound the album to them."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Red Green Blue")
        _group(s, cur, "Red Green Blue", c, (500, 41000, 38000, -52000))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (0, {"no_fit": 1})
        assert _group_of(cur, album) == (None, None)


def test_a_position_within_two_percent_of_a_long_file_fits(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        rg, _rel, _recs = _group(s, cur, "Drumming", c, (25000, 20000, 15000, 18000))   # 1.6–1.7 %
        assert _residue()["bound"] == 1
        assert _group_of(cur, album)[0] == rg


def test_a_track_with_no_length_covers_nothing(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        cur.execute("UPDATE mb_track SET length = NULL")
        cur.execute("UPDATE mb_recording SET length = NULL")
        assert _residue()["abstained"] == {"no_fit": 1}
        assert _group_of(cur, album) == (None, None)


def test_a_soundtrack_counts_every_position_whoever_sings_it(node):
    """Flashdance: the songs by other artists were no position of the album,
    so one song of Irene Cara's covered "all" of it."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        lib, album, s, c = _reich(cur, title="Flashdance", titles=("Flashdance", "Maniac", "Lady", "Romeo"))
        cur.execute("""UPDATE track_artists ta SET artist_id = %s FROM tracks t
                        WHERE t.id = ta.track_id AND t.title <> 'Flashdance'""",
                    (Library(cur, "Michael Sembello").id,))
        _group(s, cur, "Flashdance", c, (0, None, None, None),
               titles=("Flashdance", "Maniac", "Lady", "Romeo"))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (0, {"no_fit": 1})


def test_a_group_of_the_albums_own_title_defers_the_content_tier(node):
    """Forever and Ever: no group named like the copy fits it, one named
    otherwise does — the residue leaves it to a later tier."""
    conn, _fake = node
    titles = tuple(f"Song {i}" for i in range(1, 7))
    files = (200.0, 210.0, 220.0, 230.0, 240.0, 250.0)
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Forever and Ever", files=files, titles=titles)
        _group(s, cur, "Forever and Ever", c, (60000,) * 6, files=files, titles=titles)
        _group(s, cur, "Love Is Blue", c, (0,) * 6, files=files, titles=titles)
        assert _residue()["abstained"] == {"titled_group": 1}
        assert _group_of(cur, album) == (None, None)


def test_content_alone_binds_a_studio_group_the_album_mostly_is(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        titles = tuple(f"Song {i}" for i in range(1, 7))
        files = (200.0, 210.0, 220.0, 230.0, 240.0, 250.0)
        _lib, album, s, c = _reich(cur, title="Halo 28", files=files, titles=titles)
        rg, _rel, _recs = _group(s, cur, "Hesitation Marks", c, (0,) * 6, files=files, titles=titles)
        st = _residue()
        assert st["bound"] == 1
        assert _of_the_files(cur) == ("Hesitation Marks", rg)


def test_a_compilation_binds_only_when_it_carries_the_album_whole(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Greatest Hits")
        _group(s, cur, "Greatest Hits", c, (0, 0, 0, None), secondary=("Compilation",))
        assert _residue()["abstained"] == {"comp_partial": 1}


def test_a_compilation_carrying_the_album_whole_binds(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Greatest Hits")
        rg, _rel, _recs = _group(s, cur, "Greatest Hits", c, (0, 0, 0, 0), secondary=("Compilation",))
        assert _residue()["bound"] == 1
        assert _group_of(cur, album)[0] == rg


SIX = tuple(f"Song {i}" for i in range(1, 7))
SIX_FILES = (200.0, 210.0, 220.0, 230.0, 240.0, 250.0)


def test_content_the_album_only_partly_is_binds_nothing(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Halo 28", files=SIX_FILES, titles=SIX)
        _group(s, cur, "Hesitation Marks", c, (0, 0, 0, 0, None, None), files=SIX_FILES, titles=SIX)
        assert _residue()["abstained"] == {"weak_content": 1}


@pytest.mark.parametrize("dump, title, four, bound", (
    (True, "Hesitation Mark Sessions", False, False), (True, "Hesitation Mark Sessions", True, True),
    (True, "Hesitation Marks CDS", False, True), (False, "Hesitation Mark Sessions", False, True)))
def test_a_group_of_a_like_name_takes_four_songs_of_five(node, dump, title, four, bound):
    """CANON-FLOOR-1. A name like the album's is not the album's; a slice does
    not say that the group has no more songs."""
    conn, fake = node
    with conn.cursor() as cur:
        _lib, album, s, c = _reich(cur, title=title, files=SIX_FILES[:5], titles=SIX[:5])
        # the last is a song the album has not: one that has all of a release is called by it
        rg, rel, recs = _group(s, cur, "Hesitation Marks", c, (0, 0, 0, 0 if four else None, None, 0 if dump else None),
                               files=(*SIX_FILES[:5], 300.0), titles=(*SIX[:5], "Zero-Sum"))
        if dump:
            _dump_node(cur)
    if not dump:
        _answered(fake, rg, rel, recs[:3], title="Hesitation Marks", files=SIX_FILES[:3], titles=SIX[:3])
        _residue()
        drain()
    st = _residue()
    with conn.cursor() as cur:
        assert (st["bound"], _of_the_files(cur)[1]) == ((1, rg) if bound else (0, None))
        if not bound:
            assert _asked(cur, album) == ("weak_content", rg, None)
            assert _residue()["asked"] == 0


def test_a_release_within_the_band_but_out_of_fit_is_no_fit_not_no_candidate(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Halo 28", files=SIX_FILES, titles=SIX)
        _group(s, cur, "Hesitation Marks", c, (60000,) * 6, files=SIX_FILES, titles=SIX)
        assert _residue()["abstained"] == {"no_fit": 1}


def test_a_duplicate_the_content_tier_would_refuse_never_binds(node):
    """The album the EP's six recordings also sit on has more official
    releases, but the rip is not half of it: the EP binds."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur, title="Halo 28", files=SIX_FILES, titles=SIX)
        ep, _rel, recs = _group(s, cur, "Hesitation Marks", c, (0,) * 6, files=SIX_FILES, titles=SIX)
        g = s.release_group(str(uuid.uuid4()), "Hesitation Marks", c)
        tracks = [(t, round(f * 1000) + 300, r) for t, f, r in zip(SIX, SIX_FILES, recs)]
        tracks += [(f"Other {i}", 200000, str(uuid.uuid4())) for i in range(8)]
        for _ in range(2):
            s.release(str(uuid.uuid4()), "Hesitation Marks", g, c, tracks)
        assert _residue()["bound"] == 1
        assert _of_the_files(cur) == ("Hesitation Marks", ep)


def test_an_album_of_two_artists_bound_under_one_keeps_no_abstention_of_the_other(node):
    conn, _fake = node
    other = "7a1c0000-0000-4000-8000-0000000000b2"
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        zed = Library(cur, "Zed Ensemble")
        s.artist(other, "Zed Ensemble")
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (other, zed.id))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (album, zed.id))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (1, {})
        assert _asked(cur, album) is None


def test_an_album_with_a_group_is_never_asked(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'positional' WHERE id = %s",
                    (LOW, album))
        assert _residue()["asked"] == 0
        assert _group_of(cur, album) == (LOW, "positional")


def test_an_abstention_is_asked_again_only_when_its_inputs_change(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        assert _residue()["abstained"] == {"no_candidate": 1}
        assert _residue()["asked"] == 0
        cur.execute("UPDATE media_files SET duration_seconds = duration_seconds + 1 WHERE track_number = 1")
        assert _residue()["asked"] == 1
        assert _residue()["asked"] == 0
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '"20261205"')
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        st = _residue()
        assert (st["asked"], st["bound"]) == (1, 1)
        assert _asked(cur, album) is None


def test_an_album_another_tier_bound_leaves_the_list(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _residue()
        assert _asked(cur, album)[0] == "no_candidate"
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'positional' WHERE id = %s",
                    (LOW, album))
        _residue()
        assert _asked(cur, album) is None


def test_a_group_the_ai_canon_gave_gives_way_to_a_sure_pick_and_stays_on_an_abstention(node):
    """AI-CANON-ALBUM R3: a group the AI canon gave is a judgment the rule's
    sure verdict replaces. Its abstention stands while the album is as it
    was asked (no second reading, the row kept); asked again, an abstention
    leaves the AI's group and wakes no AI run (the album has a group); a
    sure pick replaces it."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        assert _residue()["abstained"] == {"no_candidate": 1}
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai' WHERE id = %s",
                    (LOW, album))
        assert _residue()["asked"] == 0
        assert _asked(cur, album)[0] == "no_candidate"
        cur.execute("UPDATE media_files SET duration_seconds = duration_seconds + 1 WHERE track_number = 1")
        st = _residue()
        assert (st["asked"], st["abstained"], st["abstained_albums"]) == (1, {"no_candidate": 1}, [])
        assert _group_of(cur, album) == (LOW, "ai")
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '"20261214"')
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
        rg, _rel, _recs = _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        st = _residue()
        assert (st["asked"], st["bound"]) == (1, 1)
        assert _group_of(cur, album) == (rg, "overlap_verified")
        assert _asked(cur, album) is None


def test_one_albums_failure_leaves_the_artists_others(node, monkeypatch):
    from canon import content
    conn, _fake = node
    real = content._residue_album

    def album(cur, a, *rest):
        if a["title"] == "Octet":
            raise RuntimeError("a test's failure")
        return real(cur, a, *rest)

    monkeypatch.setattr(content, "_residue_album", album)
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, drumming, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        Library(cur, "Steve Reich").album("Octet", [("Octet I", 400.0)])
        st = _residue()
        assert (st["bound"], st["failed"]) == (1, 1)
        assert _group_of(cur, drumming)[0] is not None


def test_a_second_pass_binds_and_asks_nothing(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, _album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        Library(cur, "Steve Reich").album("Music for 18 Musicians", [("Pulses", 300.0)])
        first = _residue()
        assert (first["asked"], first["bound"], first["abstained"]) == (2, 1, {"no_candidate": 1})
        assert (_residue()["asked"], _residue()["bound"]) == (0, 0)


def test_an_album_still_arriving_waits_unless_the_pass_takes_it(node):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        _lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
        cur.execute("UPDATE media_files SET track_total = 6")
        assert _residue(take_arriving=False)["asked"] == 0
        assert _residue()["bound"] == 1


# ── another artist's position (CANON-COVER-1) ────────────────────────────

ROSANA = "7a1c0000-0000-4000-8000-0000000000c3"
ZED = "7a1c0000-0000-4000-8000-0000000000d4"
OST = ("Cumbia Del Sol", "El Talisman", "Lunas Rotas", "Obsession Confession")
OST_FILES = (303.0, 217.9, 274.7, 340.0)


def _soundtrack(cur, bound=True, title="Curdled"):
    """Steve Reich's one song and three of Rosana's, under Reich —
    (album, slice, Reich's credit, Rosana's credit, Rosana's library)."""
    _lib, album, s, c = _reich(cur, title=title, files=OST_FILES, titles=OST)
    rosana = Library(cur, "Rosana")
    cur.execute("""UPDATE track_artists ta SET artist_id = %s FROM tracks t
                    WHERE t.id = ta.track_id AND t.title <> %s""", (rosana.id, OST[0]))
    if bound:
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (ROSANA, rosana.id))
    return album, s, c, s.credit((s.artist(ROSANA, "Rosana"), "Rosana")), rosana


def _ost(s, cur, c, credits, offsets=(0, 0, 0, 0), title="Curdled", rg=None, recs=None):
    """The soundtrack's group of one release, each track credited as
    `credits` says (an offset of None: no track); (group, release,
    recordings)."""
    rg = rg or str(uuid.uuid4())
    g = s.release_group(rg, title, c)
    recs = recs or [str(uuid.uuid4()) for _ in OST]
    tracks = [(t, round(f * 1000) + o, r, cr)
              for t, f, o, r, cr in zip(OST, OST_FILES, offsets, recs, credits) if o is not None]
    rel = s.release(str(uuid.uuid4()), title, g, c, tracks)
    cur.execute("SELECT gid::text FROM mb_release WHERE id = %s", (rel,))
    return rg, cur.fetchone()[0], recs


def test_another_artists_positions_are_covered_by_their_own_credit_on_the_release(node):
    """Curdled: the soundtrack carries Rosana's three songs where the album
    has them, each credited to her — the album is the soundtrack whole, not
    one song of four."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, rc, _rosana = _soundtrack(cur)
        rg, _rel, _recs = _ost(s, cur, c, (c, rc, rc, rc))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (1, {})
        assert _group_of(cur, album) == (rg, "overlap_verified")


def test_another_artists_position_the_release_credits_to_someone_else_stays_uncovered(node):
    """The release's tracks of those titles are another performer's (a
    cover, a namesake song): no position of Rosana's — the release carries
    one position of four."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, _rc, _rosana = _soundtrack(cur, title="Score")
        zc = s.credit((s.artist(ZED, "Zed Ensemble"), "Zed Ensemble"))
        _ost(s, cur, c, (c, zc, zc, zc))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (0, {"no_candidate": 1})
        assert _group_of(cur, album) == (None, None)


def test_another_artists_position_fits_by_length_as_the_artists_own(node):
    """Credited right but 45 s off: carried within the band, out of the fit."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, rc, _rosana = _soundtrack(cur, title="Score")
        _ost(s, cur, c, (c, rc, rc, rc), offsets=(0, 45000, -45000, 45000))
        assert _residue()["abstained"] == {"no_fit": 1}
        assert _group_of(cur, album) == (None, None)


@pytest.mark.parametrize("own, reason", [(60000, "no_fit"), (None, "no_candidate")])
def test_a_release_is_never_reached_through_the_others_songs_alone(node, own, reason):
    """Rosana's three songs credited to her and fitting exactly, Reich's own
    60 s off (within the band, out of the fit) or not on the release at all:
    the release is no candidate of Reich's album."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, rc, _rosana = _soundtrack(cur)
        _ost(s, cur, c, (c, rc, rc, rc), offsets=(own, 0, 0, 0))
        st = _residue()
        assert (st["bound"], st["abstained"]) == (0, {reason: 1})
        assert _group_of(cur, album) == (None, None)


def test_another_artists_positions_make_a_rival_of_a_group_with_other_recordings_of_them(node):
    """Two groups of the album's name, the same recording of Reich's song,
    other recordings of Rosana's within a second of each other: no lead."""
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, rc, _rosana = _soundtrack(cur)
        _rg, _rel, recs = _ost(s, cur, c, (c, rc, rc, rc), offsets=(0, 300, 300, 300), rg=LOW)
        _ost(s, cur, c, (c, rc, rc, rc), offsets=(0, 800, -800, 800), rg=HIGH,
             recs=[recs[0]] + [str(uuid.uuid4()) for _ in OST[1:]])
        assert _residue()["abstained"] == {"near_tie": 1}
        assert _asked(cur, album) == ("near_tie", LOW, HIGH)


def test_another_artists_binding_and_the_rules_version_ask_an_abstention_again(node, monkeypatch):
    """Rosana unbound: her positions cover nothing and the album abstains.
    Her MBID bound later is an input of the abstention's digest, and so is
    the rule's version: an album watermarked under the rule before this one
    is asked once more."""
    from canon import content
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, s, c, rc, rosana = _soundtrack(cur, bound=False)
        rg, _rel, _recs = _ost(s, cur, c, (c, rc, rc, rc))
        rule = content.RESIDUE_RULE_VERSION
        monkeypatch.setattr(content, "RESIDUE_RULE_VERSION", 1)
        assert _residue()["abstained"] == {"no_fit": 1}
        assert _residue()["asked"] == 0
        monkeypatch.setattr(content, "RESIDUE_RULE_VERSION", rule)
        assert (_residue()["asked"], _residue()["asked"]) == (1, 0)
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                    (ROSANA, rosana.id))
        st = _residue()
        assert (st["asked"], st["bound"]) == (1, 1)
        assert _group_of(cur, album)[0] == rg


# ── the call sites bind ──────────────────────────────────────────────────

def _two_albums(cur):
    """A whole album and one still arriving, both of which the residue binds."""
    _lib, album, s, c = _reich(cur)
    _group(s, cur, "Drumming", c, (0, 0, 0, 0))
    lib = Library(cur, "Steve Reich")
    late = lib.album("Octet", [("Octet I", 400.0), ("Octet II", 500.0)])
    cur.execute("UPDATE media_files mf SET track_total = 3 FROM album_variants av "
                "WHERE av.id = mf.album_variant_id AND av.album_id = %s", (late,))
    _group(s, cur, "Octet", c, (0, 0), files=(400.0, 500.0), titles=("Octet I", "Octet II"))
    return album, late


def _quiet_import(monkeypatch):
    import notary
    import routers.settings as settings
    from canon import content, migrations, post_import, scrobbles
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: {})
    monkeypatch.setattr(settings, "mb_load_active", lambda: False)
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: False)
    monkeypatch.setattr(settings, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(content, "canonicalize_pending", lambda **kw: {})
    monkeypatch.setattr(post_import, "relink", lambda state, result: None)
    monkeypatch.setattr(post_import, "_ai_since", lambda since, take: None)
    monkeypatch.setattr(notary, "wake", lambda *a: None)
    monkeypatch.setattr(scrobbles, "wake", lambda **kw: None)
    return post_import


@pytest.mark.parametrize("take_arriving", [False, True])
def test_the_imports_canon_binds_and_respects_take_arriving(node, monkeypatch, take_arriving):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, late = _two_albums(cur)
    post_import = _quiet_import(monkeypatch)
    result = {}
    post_import.run({"progress": "", "cancel_requested": False}, result, datetime.now(timezone.utc),
                    take_arriving=take_arriving)
    assert result["mb_canon"]["album_residue_bound"] == (2 if take_arriving else 1)
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] is not None
        assert (_group_of(cur, late)[0] is not None) is take_arriving


def _quiet_trigger(monkeypatch):
    from tests.test_scan_unreachable import BACKEND
    monkeypatch.chdir(BACKEND)                     # main mounts static/ relative to its directory
    import canon
    import main
    import mb_answers
    import mb_backend
    from canon import ai_canon, content, scrobbles
    monkeypatch.setattr(mb_backend, "refresh", lambda: True)
    monkeypatch.setattr(mb_answers, "ask_genre_list", lambda: None)
    monkeypatch.setattr(content, "canonicalize_pending", lambda **kw: {})
    monkeypatch.setattr(canon, "canonize_phantom_similars", lambda **kw: {})
    monkeypatch.setattr(scrobbles, "wake", lambda **kw: None)
    monkeypatch.setattr(ai_canon, "wake_slices", lambda: None)
    return main


def test_the_canon_trigger_binds_and_leaves_an_album_still_arriving(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, late = _two_albums(cur)
    main = _quiet_trigger(monkeypatch)
    main._canon_run(True, [], [], [])
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] is not None
        assert _group_of(cur, late) == (None, None)


def test_a_woken_artist_s_run_asks_its_residue(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        lib, album, s, c = _reich(cur)
        _group(s, cur, "Drumming", c, (0, 0, 0, 0))
    main = _quiet_trigger(monkeypatch)
    main._canon_run(False, ["00000000-0000-4000-8000-0000000000ff"], [], [])
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
    main._canon_run(False, [lib.id], [], [])
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] is not None


def test_the_dumps_post_load_binds(node, monkeypatch):
    conn, _fake = node
    with conn.cursor() as cur:
        _dump_node(cur)
        album, late = _two_albums(cur)
    import library_counts
    import routers.settings as settings
    from canon import content, scrobbles

    class Job:
        def set_phase(self, *a):
            pass

        def music(self):
            pass

    monkeypatch.setattr(content, "canonicalize_pending", lambda **kw: {})
    monkeypatch.setattr(library_counts, "moved", lambda: None)
    monkeypatch.setattr(scrobbles, "wake", lambda **kw: None)
    monkeypatch.setattr(settings, "start_aicanon_job", lambda **kw: False)
    import mb_backend
    monkeypatch.setattr(mb_backend, "refresh", lambda: True)
    settings._mb_post_load(Job(), {})
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] is not None
        assert _group_of(cur, late)[0] is not None       # a dump load is an explicit act


# ── a node fed by slices: the pick re-made on MusicBrainz's answers ──────

def _answered(fake, rg, rel, recs, title="Drumming", offsets=(0, 0, 0, 0), files=FILES, titles=TITLES):
    who = credit(("Steve Reich", REICH))
    fake.artist(REICH, "Steve Reich")
    fake.release_group(rg, title, who)
    fake.release(rel, title, rg, who, [{"title": t, "length": round(f * 1000) + o, "recording": r}
                                       for t, f, o, r in zip(titles, files, offsets, recs)])


def test_on_a_slice_fed_node_the_bind_waits_for_musicbrainz_and_then_binds(node):
    conn, fake = node
    with conn.cursor() as cur:
        _lib, album, s, c = _reich(cur)
        rg, rel, recs = _group(s, cur, "Drumming", c, (0, 0, 0, 0))
    _answered(fake, rg, rel, recs)
    st = _residue()
    assert (st["bound"], st["waiting"]) == (0, 1)
    with conn.cursor() as cur:
        assert _asked(cur, album) is None                 # a wait is no abstention
    drain()
    assert _residue()["bound"] == 1
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] == rg
        cur.execute("SELECT release_mbid::text FROM album_variants WHERE album_id = %s", (album,))
        assert cur.fetchone() == (rel,)


def test_on_a_slice_fed_node_musicbrainz_s_lengths_refute_the_slice(node):
    """A slice's lengths fit the files, MusicBrainz's do not: the content
    check runs on MusicBrainz's tracklist, not on the group's filing alone."""
    conn, fake = node
    with conn.cursor() as cur:
        _lib, album, s, c = _reich(cur)
        rg, rel, recs = _group(s, cur, "Drumming", c, (0, 0, 0, 0))
    _answered(fake, rg, rel, recs, offsets=(0, 0, 0, 45000))
    _residue()
    drain()
    st = _residue()
    assert (st["bound"], st["abstained"]) == (0, {"unconfirmed": 1})
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _asked(cur, album)[0] == "unconfirmed"


def test_on_a_slice_fed_node_a_wait_is_not_asked_again_until_its_answers_wake_it(node, monkeypatch):
    conn, fake = node
    import mb_answers
    with conn.cursor() as cur:
        _lib, album, s, c = _reich(cur)
        rg, rel, recs = _group(s, cur, "Drumming", c, (0, 0, 0, 0))
    _answered(fake, rg, rel, recs)
    assert _residue()["waiting"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM mbws_queue")
        queued = cur.fetchone()[0]
        cur.execute("SELECT DISTINCT subject::text, subject_key FROM mbws_waiters WHERE subject = 'album_residue'")
        assert cur.fetchall() == [("album_residue", album)]
    st = _residue()                                     # an import meanwhile
    assert (st["asked"], st["waiting"]) == (0, 0)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM mbws_queue")
        assert cur.fetchone()[0] == queued
    woken = []
    monkeypatch.setitem(mb_answers._wakers, "album_residue", woken.extend)
    drain()
    assert woken == [album]
    main = _quiet_trigger(monkeypatch)
    main._canon_run(False, [], [], woken)               # the trigger's scoped run
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] == rg


def _answered_ost(fake, rg, rel, recs, credits, title="Curdled"):
    who = credit(("Steve Reich", REICH))
    fake.artist(REICH, "Steve Reich")
    fake.release_group(rg, title, who)
    fake.release(rel, title, rg, who, [{"title": t, "length": round(f * 1000), "recording": r, "credit": cr}
                                       for t, f, r, cr in zip(OST, OST_FILES, recs, credits)])


def test_on_a_slice_fed_node_another_artists_position_binds_as_musicbrainz_credits_it(node):
    conn, fake = node
    with conn.cursor() as cur:
        album, s, c, rc, _rosana = _soundtrack(cur)
        rg, rel, recs = _ost(s, cur, c, (c, rc, rc, rc))
    rosana = credit(("Rosana", ROSANA))
    _answered_ost(fake, rg, rel, recs, (credit(("Steve Reich", REICH)), rosana, rosana, rosana))
    assert _residue()["waiting"] == 1
    drain()
    assert _residue()["bound"] == 1
    with conn.cursor() as cur:
        assert _group_of(cur, album)[0] == rg


@pytest.mark.parametrize("who", [(("Zed Ensemble", ZED),), (("Steve Reich", REICH),)])
def test_on_a_slice_fed_node_musicbrainz_crediting_another_performer_refutes_the_position(node, who):
    """The slice credits Rosana's positions to her, MusicBrainz two of them
    to someone else — another performer, or the album's own artist: the
    content check sees the same rule on its answers."""
    conn, fake = node
    with conn.cursor() as cur:
        album, s, c, rc, _rosana = _soundtrack(cur)
        rg, rel, recs = _ost(s, cur, c, (c, rc, rc, rc))
    other = credit(*who)
    _answered_ost(fake, rg, rel, recs, (credit(("Steve Reich", REICH)), other, credit(("Rosana", ROSANA)), other))
    _residue()
    drain()
    st = _residue()
    assert (st["bound"], st["abstained"]) == (0, {"unconfirmed": 1})
    with conn.cursor() as cur:
        assert _group_of(cur, album) == (None, None)
        assert _asked(cur, album)[0] == "unconfirmed"
