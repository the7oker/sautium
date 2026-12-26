"""A file's track is a function of the file and MusicBrainz alone
(CANON-SYNC-1, 2026-12-02).

Two nodes holding one file reached two track ids: the id read what each node
held besides (a compound artist row a June import left, the copies a fold
chose its keeper among — the smallest uuid —, a binding an older matcher
made). `canon.occurrence.file_identity` reads the file and MusicBrainz's
rows only — a file its tag's title less a remaster note, spelt as the
release prints it where its binding is confident (its recording the track
at its position on the release its copy is identified to, of its length),
and its tag's artist read by fixed rules, bound or not — and
`settle_copies` puts every file where it says, at the import, at the end of
a canon pass and once at the start. Red before: the twins' fold, the node's
compound row and the matcher-1 binding decided.

On a real PostgreSQL — the module's scratch database (test_copy_removal_db's
fixtures).
"""

import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import scanner  # noqa: E402
from canon import content, occurrence  # noqa: E402
from record_sig import MATCHER_VERSION  # noqa: E402
from tests.mb_fakes import Slice, _ids, mbid  # noqa: E402
from tests.test_copy_removal_db import cur, library  # noqa: E402,F401
from uuid_utils import track_uuid  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_mb(cur, monkeypatch):
    """The module's database keeps mb_* rows and MusicBrainz's answers
    between tests; canon.content holds its own name of the session factory."""
    import database
    monkeypatch.setattr(content, "SessionLocal", database.SessionLocal)
    cur.execute("TRUNCATE mb_artist, mb_artist_alias, mb_artist_credit, mb_artist_credit_name, "
                "mb_recording, mb_recording_gid_redirect, mb_track, mb_medium, mb_release, "
                "mb_release_group, track_mbids, "
                "ai_artist_verdicts, artist_loose_candidates, mbws_answers, mbws_artists, "
                "mbws_release_groups, mbws_releases, mbws_recordings, mbws_credits, "
                "mbws_artist_release_groups, mbws_queue CASCADE")
    cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")


@pytest.fixture
def mb(cur):
    return Slice(cur.connection.cursor())


def _md(root, folder, number, title, artist, seconds=240.0, album="Album", composers=None):
    return (f"{root}/{folder}",
            {"file_path": f"{root}/{folder}/{number:02d}. {title}.flac",
             "title": title, "artist": artist, "album_artist": artist, "album": album,
             "track_number": number, "disc_number": 1, "duration_seconds": seconds,
             "composers": composers, "file_format": "FLAC", "is_lossless": True,
             "sample_rate": 44100, "bit_depth": 16})


def _import(*entries):
    scanner.import_metadata(list(entries), sink=scanner.LOCAL_FILES, stats={})


def _settle():
    import database
    with database.SessionLocal() as db:
        st = occurrence.settle_copies(db, complete=True)
        db.commit()
    return st


def _recording(mb, title, *artists):
    """A recording credited to `artists` (names, in credit order); its gid."""
    ids = [(mb.artist(mbid(), a), a) for a in artists]
    gid = mbid()
    c = mb.credit(*ids)
    mb.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                   "VALUES (%s, %s, %s, %s, 240000)", (next(_ids), gid, title, c))
    return gid


def _bind(cur, raw_title, gid, matcher=MATCHER_VERSION):
    cur.execute("UPDATE media_files SET recording_mbid = %s WHERE raw_track_name = %s "
                "RETURNING track_id", (gid, raw_title))
    track = cur.fetchone()["track_id"]
    cur.execute("INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version) "
                "VALUES (%s, %s, 'overlap_verified', %s) ON CONFLICT (recording_mbid) DO NOTHING",
                (gid, track, matcher))


def _on(cur, raw_title):
    cur.execute("SELECT DISTINCT track_id::text AS t FROM media_files WHERE raw_track_name = %s",
                (raw_title,))
    return [r["t"] for r in cur.fetchall()]


def _on_release(cur, mb, folder, title, *artists, position=1, length=240_000):
    """A recording of `title` credited to `artists`, the track at `position`
    of the one release of the group `folder`'s album is identified to: a
    confident binding's ground. Its gid."""
    credit = mb.credit(*[(mb.artist(mbid(), a), a) for a in artists])
    gid = mbid()
    tracks = [(f"filler {i}", 1, mbid()) for i in range(1, position)] + [(title, length, gid, credit)]
    group = mbid()
    mb.release(mbid(), title, mb.release_group(group, title, credit), credit, tracks)
    cur.execute("""UPDATE albums SET musicbrainz_id = %s WHERE id IN (
                     SELECT av.album_id FROM album_variants av WHERE av.directory_path LIKE %s)""",
                (group, f"%/{folder}"))
    return gid


def test_a_bound_title_is_the_tags_less_its_remaster_note_spelt_as_a_confident_release_prints_it():
    t = occurrence.bound_title
    assert t("Mothers Pride (Remastered)", ()) == "Mothers Pride"
    assert t("Cirrus Minor (2011 Remastered Version)", ()) == "Cirrus Minor"
    assert t("Unforgettable - Remastered 2005", ()) == "Unforgettable"
    assert t("Nature Boy (Digitally Restored)", ()) == "Nature Boy"
    # distinctions are never litter: a note naming one stays whole
    for title in ("The Complex (Live)", "Burning Down The House (feat. The Cardigans)",
                  "You Are Not Alone (Single Version)", "Moon River (1965)", "Mothers Pride (Live, Remastered)",
                  "Smalltown Boy (Extended Version)", "If This Is It (New Orleans 1986)", "Concerto (Bonus Track)"):
        assert t(title, ()) == title
    # MusicBrainz's print where it says the same words, folded
    assert t("No Time To Lose", [("b", "No Time to Lose")]) == "No Time to Lose"
    assert t("Voglio restare cosi", [("a", "Voglio restare così")]) == "Voglio restare così"
    assert t("Cirrus minor (2011 Remastered Version)", [("a", "Cirrus Minor")]) == "Cirrus Minor"
    # a print that says less keeps the tag's
    assert t("Quizás (feat. Jennifer Lopez)", [("a", "Quizás")]) == "Quizás (feat. Jennifer Lopez)"
    assert t("Mass Destruction (Live)", [("a", "Mass Destruction")]) == "Mass Destruction (Live)"
    # several releases print several spellings: most of them, a tie to the smallest release MBID
    assert t("Dont Stop", [("c", "Don’t Stop"), ("a", "Don't Stop"), ("b", "Don’t Stop")]) == "Don’t Stop"
    assert t("Dont Stop", [("c", "Don’t Stop"), ("a", "Don't Stop")]) == "Don't Stop"
    # the bound recording's name where it says the same words, before any print (M4)
    assert t("Senorita", [("c", "Senorita")], "Señorita") == "Señorita"
    assert t("Senorita", (), "Señorita") == "Señorita"
    assert t("Cirrus minor (2011 Remastered Version)", (), "Cirrus Minor") == "Cirrus Minor"
    # a name that says less, or other words, leaves the title to the prints and the tag
    assert t("Senorita (Live)", [("a", "Señorita (Live)"), ("b", "Señorita (Live)"), ("c", "Senorita (Live)")],
             "Señorita") == "Señorita (Live)"
    assert t("Senorita (Live)", (), "Señorita") == "Senorita (Live)"
    assert t("Mothers Pride (Remastered)", (), "Mothers Pride (2011 remaster)") == "Mothers Pride"


def test_two_copies_whose_tags_say_one_title_under_their_remaster_notes_are_one_track_on_any_node(
        cur, mb, library):
    """More's "Cirrus Minor (2011 Remastered Version)" and Relics' "(1996
    Remastered Version)": a node holding More alone and one holding both put
    the file on "Cirrus Minor" — no keeper chosen among the copies held. (A
    print that differs from the tag in case alone names the same id: the
    track keeps the spelling it was made with.)"""
    want = str(track_uuid("Cirrus Minor", "Pink Floyd", 1))
    _import(_md(library, "More", 2, "Cirrus minor (2011 Remastered Version)", "Pink Floyd", 318.0, album="More"))
    rec = _on_release(cur, mb, "More", "Cirrus Minor", "Pink Floyd", position=2, length=318_400)
    _bind(cur, "Cirrus minor (2011 Remastered Version)", rec)
    _settle()
    assert _on(cur, "Cirrus minor (2011 Remastered Version)") == [want]
    cur.execute("""INSERT INTO listening_history (track_id, media_file_id, started_at, completed)
                   SELECT track_id, id, now(), TRUE FROM media_files""")

    _import(_md(library, "Relics", 2, "Cirrus Minor (1996 Remastered Version)", "Pink Floyd", 318.0,
                album="Relics"))
    _bind(cur, "Cirrus Minor (1996 Remastered Version)", rec)
    _settle()
    assert _on(cur, "Cirrus Minor (1996 Remastered Version)") == [want]
    cur.execute("SELECT track_id::text AS t FROM listening_history")
    assert [r["t"] for r in cur.fetchall()] == [want]
    assert _settle()["moved"] == 0                                  # idempotent


def test_a_print_of_another_length_or_off_the_copys_release_is_not_taken(cur, mb, library):
    """The print's rule, its recording named in other words (a recording
    named as the tag says is the title before any print: M4)."""
    _import(_md(library, "Voglio", 3, "Voglio restare cosi", "Andrea Bocelli", 232.0, album="Bocelli"))
    rec = _on_release(cur, mb, "Voglio", "Voglio restare così", "Andrea Bocelli", position=3)
    cur.execute("UPDATE mb_recording SET name = 'Voglio restare così (1995)' WHERE gid = %s", (rec,))
    _bind(cur, "Voglio restare cosi", rec)
    _settle()
    assert _on(cur, "Voglio restare cosi") == [str(track_uuid("Voglio restare cosi", "Andrea Bocelli"))]
    cur.execute("UPDATE mb_track SET length = 232400 WHERE name = 'Voglio restare così'")
    _settle()
    assert _on(cur, "Voglio restare cosi") == [str(track_uuid("Voglio restare così", "Andrea Bocelli"))]


def test_a_group_the_ai_canon_gave_prints_no_title(cur, mb, library):
    """AI-CANON-ALBUM R6: the AI canon's group is a judgment, and a judgment
    shapes no id — a release of it prints nothing: the file reads as on an
    album with no group. The same group another tier verified prints its
    spelling, as the rule says."""
    _import(_md(library, "Verano", 1, "Senorita", "Lena Marovic", album="Verano"))
    rec = _on_release(cur, mb, "Verano", "Señorita", "Lena Marovic")
    cur.execute("UPDATE mb_recording SET name = 'Señorita (Radio Edit)' WHERE gid = %s", (rec,))
    _bind(cur, "Senorita", rec)
    cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE musicbrainz_id IS NOT NULL")
    group = cur.fetchone()["g"]
    cur.execute("UPDATE albums SET mb_match_confidence = 'ai' WHERE musicbrainz_id = %s", (group,))
    _settle()
    as_tagged = [str(track_uuid("Senorita", "Lena Marovic"))]
    assert _on(cur, "Senorita") == as_tagged
    cur.execute("UPDATE albums SET musicbrainz_id = NULL, mb_match_confidence = NULL WHERE musicbrainz_id = %s",
                (group,))
    _settle()
    assert _on(cur, "Senorita") == as_tagged
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                "WHERE id IN (SELECT album_id FROM album_variants WHERE directory_path LIKE '%%/Verano')", (group,))
    _settle()
    assert _on(cur, "Senorita") == [str(track_uuid("Señorita", "Lena Marovic"))]


def test_the_orm_reads_every_confidence_a_group_is_held_at(cur):
    """The scanner loads an album through the ORM: a confidence its enum
    lacks fails the load, and every new file of the album with it."""
    import models
    cur.execute("SELECT e.enumlabel AS v FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                "WHERE t.typname = 'mb_match_confidence' ORDER BY e.enumsortorder")
    assert list(models.MbMatchConfidenceEnum.enums) == [r["v"] for r in cur.fetchall()]


def test_a_new_file_of_an_album_the_ai_canon_grouped_is_imported(cur, library):
    _import(_md(library, "Verano", 1, "Senorita", "Lena Marovic", album="Verano"))
    cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'ai'", (mbid(),))
    stats = {}
    scanner.import_metadata([_md(library, "Verano", 2, "Otra", "Lena Marovic", album="Verano")],
                            sink=scanner.LOCAL_FILES, stats=stats)
    assert (stats["added"], stats["errors"]) == (1, 0)
    cur.execute("SELECT count(DISTINCT av.album_id) AS n, count(*) AS f FROM media_files mf "
                "JOIN album_variants av ON av.id = mf.album_variant_id")
    assert dict(cur.fetchone()) == {"n": 1, "f": 2}


def _three_prints(cur, mb, folder, artist, artist_gid, recording_name, prints, seconds=191):
    """A recording MusicBrainz names `recording_name`, credited to `artist`,
    at position 1 of three releases of one group, each printing its track as
    `prints` say; the group `folder`'s album is identified to. (recording
    gid, group gid, [release gids])."""
    a = mb.artist(artist_gid, artist)
    c = mb.credit((a, artist))
    rec, group = mbid(), mbid()
    mb.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, %s)",
                   (next(_ids), rec, recording_name, c, seconds * 1000))
    g = mb.release_group(group, folder, c)
    releases = [mbid() for _ in prints]
    for rel, printed in zip(releases, prints):
        mb.release(rel, folder, g, c, [(printed, seconds * 1000, rec)])
    cur.execute("""UPDATE albums SET musicbrainz_id = %s WHERE id IN (
                     SELECT av.album_id FROM album_variants av WHERE av.directory_path LIKE %s)""",
                (group, f"%/{folder}"))
    return rec, group, releases


def _slice_fed(monkeypatch):
    """This node decides on MusicBrainz's answers (canon.confirm.required: its
    mb_* rows came from slices, it holds no dump); MusicBrainz is the fake,
    and an answer wakes nobody."""
    import mb_answers
    import mb_backend
    from tests.mb_fakes import FakeMusicBrainz
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    monkeypatch.setattr(mb_answers, "_wakers", {})
    return FakeMusicBrainz().install(monkeypatch)


def _settle_answered():
    """Settle, answer what the settle asked, again until nothing is asked."""
    from tests.mb_fakes import drain
    for _ in range(6):
        _settle()
        if not drain():
            return


@pytest.mark.parametrize("node", ["dump", "slices"])
def test_one_file_reads_one_title_on_a_dump_node_and_on_a_node_fed_by_slices(node, cur, mb, library, monkeypatch):
    """M4 (CANON-SYNC-1B): the group's releases print the file's track
    "Senorita" twice and "Señorita" once. A node with the dump votes across
    them ("Senorita"); a node fed by slices reads the one release its copy is
    identified to (here a "Senorita" one). The binding is one recording on
    both, which MusicBrainz names "Señorita": its name is the title on both,
    from the tag's track. Red before: both left the file on "Senorita"."""
    from tests.mb_fakes import credit
    _import(_md(library, "Romance", 1, "Senorita", "Camila Cabello", 191.0, album="Romance"))
    assert _on(cur, "Senorita") == [str(track_uuid("Senorita", "Camila Cabello"))]
    artist_gid = mbid()
    rec, group, releases = _three_prints(cur, mb, "Romance", "Camila Cabello", artist_gid, "Señorita",
                                         ("Senorita", "Senorita", "Señorita"))
    _bind(cur, "Senorita", rec)
    if node == "dump":
        import mb_backend
        monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"d1\"')")
        _settle()
    else:
        cur.execute("UPDATE album_variants SET release_mbid = %s", (releases[0],))
        fake = _slice_fed(monkeypatch)
        by = credit(("Camila Cabello", artist_gid))
        fake.artist(artist_gid, "Camila Cabello")
        fake.release_group(group, "Romance", by)
        fake.release(releases[0], "Romance", group, by,
                     [{"title": "Senorita", "length": 191_000, "recording": rec, "recording_title": "Señorita"}])
        _settle_answered()
    assert _on(cur, "Senorita") == [str(track_uuid("Señorita", "Camila Cabello"))]


def _single(cur, mb, library, slice_name):
    """"Senorita" on an album with no group (no print to read), bound to a
    recording the slice names `slice_name`. (artist gid, recording gid)."""
    _import(_md(library, "Single", 1, "Senorita", "Camila Cabello", 191.0, album="Single"))
    artist_gid, rec = mbid(), mbid()
    a = mb.artist(artist_gid, "Camila Cabello")
    mb.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) VALUES (%s, %s, %s, %s, 191000)",
                   (next(_ids), rec, slice_name, mb.credit((a, "Camila Cabello"))))
    _bind(cur, "Senorita", rec)
    return artist_gid, rec


def test_on_a_node_fed_by_slices_the_recordings_name_is_musicbrainzs_answer_the_copy_waiting_for_it(
        cur, mb, library, monkeypatch):
    """The slice names the recording "SENORITA" — the tag's words, spelt
    otherwise —, MusicBrainz "Señorita": the copy stays on its tag's track,
    the recording asked, until the answer is here — then the title is
    MusicBrainz's spelling, not the slice's."""
    from tests.mb_fakes import credit
    artist_gid, rec = _single(cur, mb, library, "SENORITA")
    fake = _slice_fed(monkeypatch)
    fake.artist(artist_gid, "Camila Cabello")
    fake.recording(rec, "Señorita", 191_000, credit(("Camila Cabello", artist_gid)))
    _settle()
    assert _on(cur, "Senorita") == [str(track_uuid("Senorita", "Camila Cabello"))]
    cur.execute("SELECT kind::text AS k FROM mbws_queue WHERE mbid = %s", (rec,))
    assert [r["k"] for r in cur.fetchall()] == ["recording"]
    _settle_answered()
    assert _on(cur, "Senorita") == [str(track_uuid("Señorita", "Camila Cabello"))]


def test_on_a_node_fed_by_slices_a_name_that_is_the_tags_word_for_word_is_asked_nothing(
        cur, mb, library, monkeypatch):
    """L-b (CANON-SYNC-1C): the slice names the recording "Senorita", the
    tag's own words: nothing is asked and the title is the tag's — though
    MusicBrainz has renamed it "Señorita" since (the staleness every slice
    has; a falsified slice could decide nothing here)."""
    from tests.mb_fakes import credit
    artist_gid, rec = _single(cur, mb, library, "Senorita")
    fake = _slice_fed(monkeypatch)
    fake.artist(artist_gid, "Camila Cabello")
    fake.recording(rec, "Señorita", 191_000, credit(("Camila Cabello", artist_gid)))
    _settle_answered()
    assert ("recording", rec) not in fake.asked
    assert _on(cur, "Senorita") == [str(track_uuid("Senorita", "Camila Cabello"))]


def test_on_a_node_fed_by_slices_a_name_musicbrainz_does_not_bear_out_is_not_the_title(
        cur, mb, library, monkeypatch):
    """The slice names the recording "Señorita", MusicBrainz "Señorita
    (Remix)" — other words: the title is the tag's (no print to read)."""
    from tests.mb_fakes import credit
    artist_gid, rec = _single(cur, mb, library, "Señorita")
    fake = _slice_fed(monkeypatch)
    fake.artist(artist_gid, "Camila Cabello")
    fake.recording(rec, "Señorita (Remix)", 191_000, credit(("Camila Cabello", artist_gid)))
    _settle_answered()
    cur.execute("SELECT count(*) AS n FROM mbws_answers WHERE mbid = %s AND kind = 'recording'", (rec,))
    assert cur.fetchone()["n"] == 1
    assert _on(cur, "Senorita") == [str(track_uuid("Senorita", "Camila Cabello"))]


def test_a_recording_named_in_other_words_leaves_the_title_to_the_prints_as_before(cur, mb, library):
    """M4 reads the recording's name only where it says what the tag says:
    "Senorita (Live)", bound to a recording MusicBrainz names "Señorita"
    (its live album's "(Live)" not in the name), keeps today's rule — spelt
    as the releases print it where the binding is confident, else as
    tagged."""
    _import(_md(library, "Live", 1, "Senorita (Live)", "Camila Cabello", 191.0, album="Live"))
    rec, _group, _releases = _three_prints(cur, mb, "Live", "Camila Cabello", mbid(), "Señorita",
                                           ("Señorita (Live)", "Señorita (Live)", "Senorita (Live)"))
    _bind(cur, "Senorita (Live)", rec)
    _settle()
    assert _on(cur, "Senorita (Live)") == [str(track_uuid("Señorita (Live)", "Camila Cabello"))]
    cur.execute("UPDATE mb_track SET length = 200000")
    _settle()
    assert _on(cur, "Senorita (Live)") == [str(track_uuid("Senorita (Live)", "Camila Cabello"))]


def test_copies_whose_tags_tell_them_apart_stay_apart_bound_or_not(cur, mb, library):
    """"feat." is a distinction, not litter: the album's word alone no longer
    folds two copies (a node holding one could not see the other), and
    MusicBrainz's binding does not either."""
    _import(_md(library, "Black Sands", 4, "Eyesdown (feat. Andreya Triana)", "Bonobo"),
            _md(library, "Black Sands (Remastered)", 4, "Eyesdown ft. Andreya Triana", "Bonobo"))
    apart = (_on(cur, "Eyesdown (feat. Andreya Triana)"), _on(cur, "Eyesdown ft. Andreya Triana"))
    assert apart[0] != apart[1]
    rec = _recording(mb, "Eyesdown", "Bonobo")
    _bind(cur, "Eyesdown (feat. Andreya Triana)", rec)
    _bind(cur, "Eyesdown ft. Andreya Triana", rec)
    _settle()
    assert (_on(cur, "Eyesdown (feat. Andreya Triana)"), _on(cur, "Eyesdown ft. Andreya Triana")) == apart


def test_a_bound_files_artist_is_its_tags_whoever_the_credit_names_first(cur, mb, library):
    """Q9: the credit never names the artist — Get Lucky's tag compound
    reads Daft Punk, Vårfest stays the orchestra's though its credit names
    the composer first, and Gladiator's Hans Zimmer stays though Gavin
    Greenaway's credit is the recording's."""
    _import(_md(library, "RAM", 1, "Get Lucky", "Daft Punk feat. Pharrell Williams & Nile Rodgers"),
            _md(library, "Vårfest", 1, "Vårfest", "Trondheim Symfoniorkester",
                composers=["Henning Sommerro"]),
            _md(library, "Gladiator", 1, "The Might of Rome", "Hans Zimmer and Lisa Gerrard",
                composers=["Hans Zimmer"]))
    lucky = _on_release(cur, mb, "RAM", "Get Lucky", "Daft Punk", "Pharrell Williams", "Nile Rodgers")
    spring = _on_release(cur, mb, "Vårfest", "Vårfest", "Henning Sommerro", "Trondheim Symfoniorkester")
    rome = _on_release(cur, mb, "Gladiator", "The Might of Rome", "Gavin Greenaway", "Hans Zimmer",
                       "Lisa Gerrard")
    _bind(cur, "Get Lucky", lucky)
    _bind(cur, "Vårfest", spring)
    _bind(cur, "The Might of Rome", rome)
    _settle()
    assert _on(cur, "Get Lucky") == [str(track_uuid("Get Lucky", "Daft Punk"))]
    assert _on(cur, "Vårfest") == [str(track_uuid("Vårfest", "Trondheim Symfoniorkester"))]
    assert _on(cur, "The Might of Rome") == [str(track_uuid("The Might of Rome", "Hans Zimmer"))]


def test_whichever_pass_binds_the_file_it_stays_on_its_tags_artist(cur, mb, library):
    """Two artists' passes bound one Gladiator file in turn to two
    recordings, each credited otherwise: had the credit named the file's
    artist, each pass would have handed it to the other for ever."""
    _import(_md(library, "Gladiator", 3, "Progeny", "Hans Zimmer and Lisa Gerrard"))
    mb.artist(mbid(), "Hans Zimmer")
    mb.artist(mbid(), "Lisa Gerrard")
    own = str(track_uuid("Progeny", "Hans Zimmer"))
    _settle()
    assert _on(cur, "Progeny") == [own]
    for credit in (("Gavin Greenaway", "Hans Zimmer"), ("Lisa Gerrard",)):
        cur.execute("UPDATE media_files SET recording_mbid = %s", (_recording(mb, "Progeny", *credit),))
        _settle()
        assert _on(cur, "Progeny") == [own]


def test_a_binding_the_current_matcher_did_not_state_goes_with_its_files_stamps(cur, mb, library):
    """Get Lucky, bound by matcher 1 to Karen Souza's cover: her pass under
    this release's matcher states it no more, and the binding and the file's
    stamp go — the file, its tag's all along, stays on Daft Punk's track."""
    _import(_md(library, "RAM", 1, "Get Lucky", "Daft Punk"))
    cover = _on_release(cur, mb, "RAM", "Get Lucky", "Karen Souza")
    _bind(cur, "Get Lucky", cover, matcher=1)
    _settle()
    daft = str(track_uuid("Get Lucky", "Daft Punk"))
    assert _on(cur, "Get Lucky") == [daft]
    cur.execute("SELECT artist_id::text AS a FROM track_artists WHERE track_id = %s", (daft,))
    ids = [r["a"] for r in cur.fetchall()]

    cur.execute("UPDATE track_mbids SET matcher_version = %s", (MATCHER_VERSION,))
    unconfirmed = {"ids": ids, "mv": MATCHER_VERSION, "held": [], "every_file": False}
    assert content.db_execute(content._UNCONFIRMED_BINDINGS, unconfirmed) \
        == {"bindings": 0, "files": 0}
    cur.execute("UPDATE track_mbids SET matcher_version = 1")
    assert content.db_execute(content._UNCONFIRMED_BINDINGS, unconfirmed) \
        == {"bindings": 1, "files": 1}
    cur.execute("SELECT recording_mbid FROM media_files")
    assert cur.fetchone()["recording_mbid"] is None
    _settle()
    assert _on(cur, "Get Lucky") == [daft]


def test_a_files_artist_is_read_at_the_artist_layer_whatever_rows_the_node_holds(
        cur, mb, library):
    """The tag's artist cleaned, a featuring compound's first part, a name
    MusicBrainz registers whole kept, a compound whose every part it knows
    its first part; then one MusicBrainz artist by name (the unaccent fold),
    alias or inverted sort name, written as its name — never a compound row
    the node made before (the June "Yello feat. Malia")."""
    for name in ("Bei Bei", "Shawn Lee", "Simon & Garfunkel", "Paul Simon", "Jon and Vangelis"):
        mb.artist(mbid(), name)
    mb.artist(mbid(), "Elvis Presley", sort_name="Presley, Elvis")
    mb.artist(mbid(), "Леонид Утёсов")
    mb.artist(mbid(), "喜多郎", sort_name="Kitaro", aliases=["Kitaro"])
    _import(_md(library, "Yello", 1, "Oh Yeah", "Yello feat. Malia"),
            _md(library, "Into the Green", 1, "Into the Green", "Bei Bei & Shawn Lee"),
            _md(library, "Bookends", 1, "America", "Simon & Garfunkel"),
            _md(library, "Private Collection", 1, "Deborah", "Jon & Vangelis"),
            _md(library, "Unknowns", 1, "Somewhere", "Nobody Known & Bei Bei"),
            _md(library, "HitStory", 1, "Heartbreak Hotel", "Presley, Elvis"),
            _md(library, "Silk Road", 1, "Silk Road", "Kitaro"),
            _md(library, "Утёсов", 1, "Сердце", "Леонид Утесов"))
    # history: the June import kept the compound whole and its row stands
    from canon.identity import _ensure_artist
    import database
    with database.SessionLocal() as db:
        june = str(_ensure_artist(db, "Yello feat. Malia"))
        old = str(track_uuid("Oh Yeah", "Yello feat. Malia"))
        db.execute(content._sql("INSERT INTO tracks (id, title) VALUES (:t, 'Oh Yeah') "
                                "ON CONFLICT DO NOTHING"), {"t": old})
        db.execute(content._sql("INSERT INTO track_artists (track_id, artist_id, role) "
                                "VALUES (:t, :a, 'primary') ON CONFLICT DO NOTHING"), {"t": old, "a": june})
        db.execute(content._sql("UPDATE media_files SET track_id = :t WHERE raw_track_name = 'Oh Yeah'"),
                   {"t": old})
        db.commit()
    _settle()
    assert _on(cur, "Oh Yeah") == [str(track_uuid("Oh Yeah", "Yello"))]
    assert _on(cur, "Into the Green") == [str(track_uuid("Into the Green", "Bei Bei"))]
    assert _on(cur, "America") == [str(track_uuid("America", "Simon & Garfunkel"))]
    assert _on(cur, "Deborah") == [str(track_uuid("Deborah", "Jon and Vangelis"))]
    assert _on(cur, "Somewhere") == [str(track_uuid("Somewhere", "Nobody Known & Bei Bei"))]
    # an inverted name is its sort name's artist; an alias and the unaccent
    # fold write MB's name, in its own script too
    assert _on(cur, "Heartbreak Hotel") == [str(track_uuid("Heartbreak Hotel", "Elvis Presley"))]
    assert _on(cur, "Silk Road") == [str(track_uuid("Silk Road", "喜多郎"))]
    assert _on(cur, "Сердце") == [str(track_uuid("Сердце", "Леонид Утёсов"))]


def test_a_name_of_several_artists_is_the_one_whose_discography_holds_the_files_album_or_title(
        cur, mb, library):
    """"Kitaro" is one artist's name and 喜多郎's alias: the file's own album
    (Silk Road, 喜多郎's) decides; else one title of the file's length, or two
    of its copy's titles, that are one candidate's recordings while no title
    is another's; else — one common title of no fitting length, a title of
    each — the name read (here the namesake's own: a name beats another
    artist's alias)."""
    kitaro = mb.artist(mbid(), "喜多郎", aliases=["Kitaro"])
    other = mb.artist(mbid(), "Kitaro")
    for artist, name, album, titles in ((kitaro, "喜多郎", "Silk Road", ("Theme", "Oasis")),
                                        (other, "Kitaro", "Pulse", ("Echo",))):
        c = mb.credit((artist, name))
        mb.release(mbid(), album, mb.release_group(mbid(), album, c), c,
                   [(t, 200_000, mbid()) for t in titles])
    _import(_md(library, "Silk Road", 1, "Caravansary", "Kitaro", album="Silk Road"),
            _md(library, "Single", 1, "Theme", "Kitaro", seconds=201.5, album="Single"),
            _md(library, "Single Long", 1, "Theme", "Kitaro", seconds=240.0, album="Single Long"),
            _md(library, "Pair", 1, "Theme", "Kitaro", seconds=240.0, album="Pair"),
            _md(library, "Pair", 2, "Oasis", "Kitaro", seconds=240.0, album="Pair"),
            _md(library, "Mixed", 1, "Theme", "Kitaro", seconds=240.0, album="Mixed"),
            _md(library, "Mixed", 2, "Oasis", "Kitaro", seconds=240.0, album="Mixed"),
            _md(library, "Mixed", 3, "Echo", "Kitaro", seconds=240.0, album="Mixed"),
            _md(library, "Live", 1, "Matsuri", "Kitaro", album="Live"))

    def artist_of(folder):
        cur.execute("""SELECT DISTINCT a.name FROM media_files mf
                         JOIN album_variants av ON av.id = mf.album_variant_id
                         JOIN track_artists ta ON ta.track_id = mf.track_id AND ta.role = 'primary'
                         JOIN artists a ON a.id = ta.artist_id WHERE av.directory_path LIKE %s""",
                    (f"%/{folder}",))
        return [r["name"] for r in cur.fetchall()]
    assert artist_of("Silk Road") == ["喜多郎"]
    assert artist_of("Single") == ["喜多郎"]           # one title, of its length
    assert artist_of("Single Long") == ["Kitaro"]      # one title of another length decides nothing
    assert artist_of("Pair") == ["喜多郎"]             # two titles
    assert artist_of("Mixed") == ["Kitaro"]            # a title of the other's too
    assert artist_of("Live") == ["Kitaro"]


def _sliced(cur, key, gid):
    """The slice of the name `key`, answered with the artist `gid`, is here."""
    cur.execute("INSERT INTO mb_slice_fetches (name_key, matched_ids, payload_sha256) VALUES (%s, 1, repeat('0', 64))",
                (key,))
    cur.execute("INSERT INTO slice_index (family, key, author, relay, payload_sha256, dump_version, subject_artists) "
                "VALUES ('mb', %s, repeat('a', 64), repeat('a', 64), repeat('0', 64), 'v', ARRAY[%s]::uuid[])",
                (key, gid))


def test_a_similar_name_whose_songs_are_not_here_is_taken_by_his_album(cur, mb, library, monkeypatch):
    """A node fed by slices holds "Stone Gardens" as another's guest, without
    his recordings: MusicBrainz's answer says the album is his, and what is
    not here speaks against nobody. A node with the dump finds the song."""
    from tests.mb_fakes import credit
    gardens = mbid()
    mb.artist(gardens, "Stone Gardens")
    fake = _slice_fed(monkeypatch)
    fake.artist(gardens, "Stone Gardens")
    fake.release_group(mbid(), "Weathervane", credit(("Stone Gardens", gardens)))
    _import(_md(library, "Weathervane", 1, "Harbour", "The Stone Gardens", album="Weathervane"))
    _settle_answered()
    assert _on(cur, "Harbour") == [str(track_uuid("Harbour", "Stone Gardens"))]


@pytest.mark.parametrize("node", ["dump", "slices"])
def test_a_similar_name_with_an_everyday_album_is_not_the_artist(node, cur, mb, library, monkeypatch):
    """MusicBrainz lacks "Stone Garden" and holds "Stone Gardens", whose "Live"
    has other songs: the album's title alone took the four files to him
    (CANON-MEND-2, M5). It counts where he has one of the copy's songs too,
    under the title less its guests: MusicBrainz names them in the credit."""
    from tests.mb_fakes import credit
    gardens, group, songs = mbid(), mbid(), {t: mbid() for t in ("Opening", "Harbour", "Kingfisher")}
    c = mb.credit((mb.artist(gardens, "Stone Gardens"), "Stone Gardens"))
    mb.release(mbid(), "Live", mb.release_group(group, "Live", c), c,
               [(t, 240_000, rec) for t, rec in songs.items()])
    if node == "slices":
        fake = _slice_fed(monkeypatch)
        by = credit(("Stone Gardens", gardens))
        fake.artist(gardens, "Stone Gardens")
        fake.release_group(group, "Live", by)
        for t, rec in songs.items():
            fake.recording(rec, t, 240_000, by)
        _sliced(cur, "stone gardens", gardens)
    _import(_md(library, "Garden Live", 1, "Wheat", "Stone Garden", album="Live"),
            _md(library, "Garden Live", 2, "Tin Roof", "Stone Garden", album="Live"),
            _md(library, "Gardens Live", 1, "Harbour (feat. Ann)", "The Stone Gardens", album="Live"),
            _md(library, "Gardens Live", 2, "Encore", "The Stone Gardens", album="Live"))
    _settle_answered()
    assert _on(cur, "Wheat") == [str(track_uuid("Wheat", "Stone Garden"))]
    assert _on(cur, "Tin Roof") == [str(track_uuid("Tin Roof", "Stone Garden"))]
    for title in ("Harbour (feat. Ann)", "Encore"):
        assert _on(cur, title) == [str(track_uuid(title, "Stone Gardens"))]
    assert _settle()["moved"] == 0


def test_a_name_no_artist_bears_takes_a_looser_candidate_only_by_its_album(cur, mb, library):
    """"The Neon Overdrive" is no MB artist's name; "Neon Overdrive" (the
    prefix stripped) is its looser candidate, taken where the copy's album is
    one of its and holds one of the copy's songs — never by a title alone.
    Elsewhere the tag's spelling."""
    neon = mb.artist(mbid(), "Neon Overdrive")
    c = mb.credit((neon, "Neon Overdrive"))
    mb.release(mbid(), "Retro Nights", mb.release_group(mbid(), "Retro Nights", c), c,
               [("Drive", 240_000, mbid()), ("Night", 240_000, mbid())])
    _import(_md(library, "Retro Nights", 1, "Drive", "The Neon Overdrive", album="Retro Nights"),
            _md(library, "Bootleg", 1, "Night", "The Neon Overdrive", album="Bootleg"),
            _md(library, "Bootleg", 2, "Drive", "The Neon Overdrive", album="Bootleg"))
    cur.execute("""SELECT DISTINCT av.raw_title, a.name FROM media_files mf
                     JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN track_artists ta ON ta.track_id = mf.track_id AND ta.role = 'primary'
                     JOIN artists a ON a.id = ta.artist_id ORDER BY 1""")
    assert [(r["raw_title"], r["name"]) for r in cur.fetchall()] == [
        ("Bootleg", "The Neon Overdrive"), ("Retro Nights", "Neon Overdrive")]
    # the looser candidates are kept under the MB rows' mark, and read again
    # when it changes (a dump load, a slice import)
    cur.execute("SELECT name, data_mark FROM artist_loose_candidates")
    [(name, mark)] = [(r["name"], r["data_mark"]) for r in cur.fetchall()]
    assert name == "The Neon Overdrive"
    cur.execute("UPDATE artist_loose_candidates SET gids = '{}'")
    _settle()
    assert _on(cur, "Night") == [str(track_uuid("Night", "The Neon Overdrive"))]
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"2\"') "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    try:
        _settle()
        cur.execute("SELECT data_mark, cardinality(gids) AS n FROM artist_loose_candidates")
        row = cur.fetchone()
        assert row["data_mark"] != mark and row["n"] == 1
    finally:
        cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.db_version'")


def test_the_ai_canons_verdict_is_taken_only_where_the_reading_left_the_name_undecided(cur, mb, library):
    """A verdict on a name moves its undecided copies (namesakes none of
    which holds the copy's album or titles); a copy whose album one of them
    holds is decided by it, and a name with one fit is never asked."""
    mb.artist(mbid(), "Jon")
    other = mb.artist(mbid(), "Jon")
    anderson = mbid()
    mb.artist(anderson, "Jon Anderson")
    c = mb.credit((other, "Jon"))
    mb.release(mbid(), "Jon Sings", mb.release_group(mbid(), "Jon Sings", c), c, [("Song", 240_000, mbid())])
    mb.artist(mbid(), "Vangelis")
    cur.execute("INSERT INTO ai_artist_verdicts (name, mbid, mb_name) VALUES "
                "('Jon', %s, 'Jon Anderson'), ('Vangelis', %s, 'Jon Anderson')", (anderson, anderson))
    _import(_md(library, "Cairo", 1, "State of Independence", "Jon", album="The Friends of Mr. Cairo"),
            _md(library, "Jon Sings", 1, "Song", "Jon", album="Jon Sings"),
            _md(library, "Opera", 1, "Movement", "Vangelis", album="Opera Sauvage"))
    assert _on(cur, "State of Independence") == [str(track_uuid("State of Independence", "Jon Anderson"))]
    assert _on(cur, "Song") == [str(track_uuid("Song", "Jon"))]
    assert _on(cur, "Movement") == [str(track_uuid("Movement", "Vangelis"))]


def test_the_ai_canons_renames_of_before_are_kept_as_its_verdicts_at_the_start(cur, mb, library):
    """db_migrate's file_identity_v1 seeds a verdict from the row the AI
    canon had renamed (artist_mbids 'ai'), by the name its files' tags read
    as, and the replay keeps the files on it (review round 2, H-a)."""
    import db_migrate
    mb.artist(mbid(), "Jon")
    mb.artist(mbid(), "Jon")
    anderson = mbid()
    mb.artist(anderson, "Jon Anderson")
    _import(_md(library, "Cairo", 1, "State of Independence", "Jon", album="The Friends of Mr. Cairo"))
    cur.execute("SELECT ta.artist_id::text AS a FROM track_artists ta JOIN media_files mf "
                "ON mf.track_id = ta.track_id WHERE mf.raw_track_name = 'State of Independence'")
    row = cur.fetchone()["a"]
    # the AI canon renamed the row (recanonicalize_artist: its id with its name)
    from uuid_utils import artist_uuid
    renamed = str(artist_uuid("Jon Anderson"))
    cur.execute("UPDATE artists SET id = %s, name = 'Jon Anderson' WHERE id = %s", (renamed, row))
    cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'ai')",
                (anderson, renamed))

    assert db_migrate._seed_ai_verdicts() == 1
    _settle()

    cur.execute("SELECT name, mbid::text AS m, mb_name FROM ai_artist_verdicts")
    assert [tuple(r.values()) for r in cur.fetchall()] == [("Jon", anderson, "Jon Anderson")]
    assert _on(cur, "State of Independence") == [str(track_uuid("State of Independence", "Jon Anderson"))]


UNKNOWN = "125ec42a-7229-4250-afc5-e057484327fe"        # MusicBrainz's [unknown]


def test_a_word_a_special_purpose_artist_bears_names_nobody_but_an_artist_so_called(cur, mb, library):
    """MusicBrainz's [unknown] carries the words a ripper writes with no
    network ("Unknown Artist") and everyday ones ("Nature") as aliases: a file
    tagged so was read as "[unknown]". It keeps its tag's word; and an artist
    whose name the word is ("Nature") is still found as himself, an alias or a
    similar name of another's never (CANON-MEND-2, L1)."""
    c = mb.credit((mb.artist(UNKNOWN, "[unknown]", aliases=("Unknown Artist", "Nature", "No Name")), "[unknown]"))
    mb.release(mbid(), "Unknown Album", mb.release_group(mbid(), "Unknown Album", c), c,
               [("Track 1", 240_000, mbid())])
    nature = mbid()
    mb.artist(nature, "Nature")
    for name, aliases in (("Somebody", ("No Name",)), ("Unknown Artists", ())):
        his = mb.credit((mb.artist(mbid(), name, aliases=aliases), name))
        mb.release(mbid(), "Unknown Album", mb.release_group(mbid(), "Unknown Album", his), his,
                   [("Track 1", 240_000, mbid()), ("Track 2", 240_000, mbid())])
    _import(_md(library, "Rip", 1, "Track 1", "Unknown Artist", album="Unknown Album"),
            _md(library, "Rip 2", 1, "Track 2", "No Name", album="Unknown Album"),
            _md(library, "Woods", 1, "Birds", "Nature", album="Woods"),
            _md(library, "Bare", 1, "Hum", "[unknown]", album="Bare"))
    for title, artist in (("Track 1", "Unknown Artist"), ("Track 2", "No Name"), ("Birds", "Nature"),
                          ("Hum", "[unknown]")):
        assert _on(cur, title) == [str(track_uuid(title, artist))]
    assert _settle()["moved"] == 0
    read = occurrence._ArtistReading()
    assert read.head("Nature").gids == {nature}
    assert read.head("Unknown Artist").gids == read.head("[unknown]").gids == frozenset()


def test_a_various_placeholder_is_musicbrainz_various_artists(cur, mb, library):
    _import(_md(library, "Hits", 1, "Hit", "Various", album="Hits"),
            _md(library, "More Hits", 1, "Another", "VA", album="More Hits"))
    assert _on(cur, "Hit") == [str(track_uuid("Hit", "Various Artists"))]
    assert _on(cur, "Another") == [str(track_uuid("Another", "Various Artists"))]


def test_the_canon_never_renames_or_splits_an_artist_a_files_identity_names(cur, mb, library):
    """One writer (CANON-SYNC-1 Q10): the canon's rename of an artist row
    and its split of a compound leave a row a file's identity names where it
    is — its tracks and albums stay; the facts are still written."""
    from canon.identity import recanonicalize_artist
    from canon.split import normalize_compound_artist
    from uuid_utils import artist_uuid
    import database
    _import(_md(library, "Solo", 1, "Alone", "Jon Smith", album="Solo"),
            _md(library, "Duo", 1, "Together", "Ann Lee & Bob Ray", album="Duo"))
    solo, duo = str(artist_uuid("Jon Smith")), str(artist_uuid("Ann Lee & Bob Ray"))
    before = {t: _on(cur, t) for t in ("Alone", "Together")}
    with database.SessionLocal() as db:
        assert str(recanonicalize_artist(db, solo, "John Smith")) == solo
        normalize_compound_artist(db, duo, "Ann Lee & Bob Ray", ["Ann Lee", "Bob Ray"])
        db.commit()
    assert {t: _on(cur, t) for t in ("Alone", "Together")} == before
    cur.execute("SELECT count(*) AS n FROM artists WHERE id IN (%s, %s)", (solo, duo))
    assert cur.fetchone()["n"] == 2


def test_a_slice_wakes_the_files_whose_tag_spells_its_name_otherwise(cur, library):
    """The name asked is often MusicBrainz's own ("Sinéad O’Connor", a seed
    pick, a renamed row), the tag's another spelling of it: the reading looks
    the tag up with accents, punctuation and doubled spaces aside, so its slice wakes the
    file's artist. Red before: compared as spelt, the compound stayed whole
    until something else woke it."""
    from desktop import mb_slice_client
    tags = {"Haunted": "U2 & Sinéad O'Connor", "Bend": "Bono & Sinead O`Connor", "Other": "U2 & Sinead O'Conor",
            "Spaced": "Boy  Meets Girl"}
    for title, tag in tags.items():
        _import(_md(library, title, 1, title, tag, album=title))
    for name, woken in (("sinéad o\u2019connor", {"Haunted", "Bend"}), ("sinead o`connor", {"Haunted", "Bend"}),
                        ("o\u2019conor", {"Other"}), ("bon", set()), ("boy meets girl", {"Spaced"}),
                        ("boy  meets", {"Spaced"}), ("boymeets girl", set())):
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        mb_slice_client._wake_naming(cur.connection, [name])
        cur.execute("""SELECT mf.raw_track_name AS t FROM media_files mf
                         JOIN track_artists ta ON ta.track_id = mf.track_id AND ta.role = 'primary'
                         JOIN artists a ON a.id = ta.artist_id WHERE a.last_mb_sync IS NULL""")
        assert {r["t"] for r in cur.fetchall()} == woken


def test_slices_first_then_the_dump_land_on_the_dump_nodes_id(cur, mb, library):
    """The Pi's cause (b): a node fed by slices met the file before
    MusicBrainz's row of one part had come, and kept the compound whole.
    When the row comes (a slice of that name, the dump) the file's artist's
    canon is woken, its pass ends by settling the copy, and the file lands
    where a node that held every row from the start put it."""
    mb.artist(mbid(), "Bei Bei")
    _import(_md(library, "Into the Green", 1, "Into the Green", "Bei Bei & Shawn Lee"))
    whole = str(track_uuid("Into the Green", "Bei Bei & Shawn Lee"))
    assert _on(cur, "Into the Green") == [whole]

    from desktop import mb_slice_client
    cur.execute("UPDATE artists SET last_mb_sync = now()")
    mb.artist(mbid(), "Shawn Lee")
    mb_slice_client._wake_naming(cur.connection, ["air"])      # a word, not a substring
    cur.execute("SELECT count(*) AS n FROM artists WHERE last_mb_sync IS NULL")
    assert cur.fetchone()["n"] == 0
    mb_slice_client._wake_naming(cur.connection, ["shawn lee"])
    cur.execute("""SELECT a.name FROM artists a JOIN track_artists ta ON ta.artist_id = a.id
                    WHERE ta.track_id = %s AND a.last_mb_sync IS NULL""", (whole,))
    assert [r["name"] for r in cur.fetchall()] == ["Bei Bei & Shawn Lee"]

    _settle()
    assert _on(cur, "Into the Green") == [str(track_uuid("Into the Green", "Bei Bei"))]


def _phantom_slot_on(cur, track, artist, rec, group=None):
    """A phantom album (no copy) of `group` by `artist` whose one slot, of
    the recording `rec`, sits on `track`."""
    from uuid_utils import artist_uuid
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Sings', %s)",
                (album, group or mbid()))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                (album, str(artist_uuid(artist))))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid) "
                "VALUES (%s, %s, 1, 1, %s)", (album, track, rec))
    return album


def _slot_of(cur, album):
    cur.execute("SELECT at.track_id::text AS t, tr.title, a.name FROM album_tracks at "
                "JOIN tracks tr ON tr.id = at.track_id "
                "JOIN track_artists ta ON ta.track_id = tr.id AND ta.role = 'primary' "
                "JOIN artists a ON a.id = ta.artist_id WHERE at.album_id = %s", (album,))
    return [tuple(r.values()) for r in cur.fetchall()]


@pytest.mark.parametrize("held", [True, False])
def test_a_rehome_takes_its_recordings_slots_and_puts_another_recordings_on_its_key(cur, mb, library, held):
    """A phantom slot of the recording MusicBrainz names "Azure‐tè" sits on
    the track the owned file of "Azure‐té" held (the master's copy had one
    such, Nat King Cole). The file's rehome takes the track whole, and the
    other recording's slot goes to its own key: the mint's off the release
    the node holds ("Azure‐tè (Live)", as it prints it), else the old
    track's credit under the recording's name (B-267 (d))."""
    artist = "Nat King Cole"
    _import(_md(library, "Azure", 1, "Azure‐te", artist, 180.0, album="Azure"))
    (old,) = _on(cur, "Azure‐te")
    _bind(cur, "Azure‐te", _recording(mb, "Azure‐té", artist))
    other, group = _recording(mb, "Azure‐tè", artist), mbid()
    if held:
        credit = mb.credit((mb.artist(mbid(), artist), artist))
        mb.release(mbid(), "Sings", mb.release_group(group, "Sings", credit), credit,
                   [("Azure‐tè (Live)", 181_000, other)])
    album = _phantom_slot_on(cur, old, artist, other, group)
    _settle()
    assert _on(cur, "Azure‐te") == [str(track_uuid("Azure‐té", artist))]
    title = "Azure‐tè (Live)" if held else "Azure‐tè"
    assert _slot_of(cur, album) == [(str(track_uuid(title, artist)), title, artist)]


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("path", ["from_0_3_3", "through_0_3_4"])
def test_a_node_reaches_one_state_whichever_release_it_came_through(cur, mb, library, monkeypatch,
                                                                     held, path):
    """The "Azure‐tè" slot of the test above, on a node that came from 0.3.3
    (the replay sends it on) and on one that came through 0.3.4 (its replay
    carried it along with the file; the start's slots_off_owned_v1 sends it
    on): one slot, one key (CANON-SYNC-1E)."""
    import db_migrate
    artist = "Nat King Cole"
    _import(_md(library, "Azure", 1, "Azure‐te", artist, 180.0, album="Azure"))
    (old,) = _on(cur, "Azure‐te")
    _bind(cur, "Azure‐te", _recording(mb, "Azure‐té", artist))
    other, group = _recording(mb, "Azure‐tè", artist), mbid()
    if held:
        credit = mb.credit((mb.artist(mbid(), artist), artist))
        mb.release(mbid(), "Sings", mb.release_group(group, "Sings", credit), credit,
                   [("Azure‐tè (Live)", 181_000, other)])
    album = _phantom_slot_on(cur, old, artist, other, group)
    owned = str(track_uuid("Azure‐té", artist))
    if path == "through_0_3_4":
        with monkeypatch.context() as m:
            m.setattr(occurrence, "slots_off_owned", lambda db, tracks=None: {})
            _settle()
        assert _slot_of(cur, album) == [(owned, "Azure‐té", artist)]
    else:
        _settle()
    st = db_migrate._slots_off_owned()
    assert st["slots"] == (1 if path == "through_0_3_4" else 0)
    title = "Azure‐tè (Live)" if held else "Azure‐tè"
    assert _on(cur, "Azure‐te") == [owned]
    assert _slot_of(cur, album) == [(str(track_uuid(title, artist)), title, artist)]
    assert db_migrate._slots_off_owned()["slots"] == 0


def test_a_slot_no_file_move_reached_goes_to_its_key_and_one_the_files_cannot_tell_apart_stays(
        cur, mb, library):
    """An owned track whose file never moved holds a phantom slot of another
    recording: the step sends it to its key. A slot of the file's own
    recording stays, and so does one on a track a file bound to no recording
    also holds (it tells nothing apart)."""
    import db_migrate
    artist = "Nat King Cole"
    _import(_md(library, "Azure", 1, "Azure‐té", artist, 180.0, album="Azure"),
            _md(library, "Mona", 1, "Mona Lisa", artist, 200.0, album="Mona"),
            _md(library, "Mona Live", 1, "Mona Lisa", artist, 205.0, album="Mona Live"))
    _settle()
    (azure,) = _on(cur, "Azure‐té")
    _bind(cur, "Azure‐té", _recording(mb, "Azure‐té", artist))
    mona = _on(cur, "Mona Lisa")
    assert len(set(mona)) == 1
    cur.execute("UPDATE media_files SET recording_mbid = %s WHERE id = (SELECT min(id) FROM media_files "
                "WHERE raw_track_name = 'Mona Lisa')", (_recording(mb, "Mona Lisa", artist),))
    cur.execute("SELECT recording_mbid::text FROM media_files WHERE track_id = %s", (azure,))
    own = cur.fetchone()["recording_mbid"]
    other = _recording(mb, "Azure‐tè", artist)
    moved = _phantom_slot_on(cur, azure, artist, other)
    kept = _phantom_slot_on(cur, azure, artist, own)
    told_nothing = _phantom_slot_on(cur, mona[0], artist, _recording(mb, "Mona Lísa", artist))
    assert db_migrate._slots_off_owned()["slots"] == 1
    assert _slot_of(cur, moved) == [(str(track_uuid("Azure‐tè", artist)), "Azure‐tè", artist)]
    assert _slot_of(cur, kept) == [(azure, "Azure‐té", artist)]
    assert [t for t, _, _ in _slot_of(cur, told_nothing)] == [mona[0]]


def test_the_slots_of_a_settles_tracks_go_a_part_at_a_time_as_one_read_sends_them(cur, mb, library, monkeypatch):
    """The slots of other recordings on a settle's tracks are read
    db_pool.ID_BATCH tracks a statement — PostgreSQL plans an id array
    element by element, 45 MB above a backend's own for a 35 000-track import in one
    (MEM-BOUND-1, B-373) — and go where one read of the whole set sends
    them."""
    import database
    import db_pool
    from sqlalchemy import event, text
    from sqlalchemy.engine import Engine
    artist = "Nat King Cole"
    # each owned track holds a slot of a recording spelt otherwise
    titles = {"Azure‐té": "Azure‐tè", "Mona Lisa": "Mona Lísa", "Nature Boy": "Nature Bóy",
              "Too Young": "Tóo Young"}
    _import(*[_md(library, t, 1, t, artist, 180.0 + i, album=t) for i, t in enumerate(titles)])
    _settle()
    tracks = []
    for t in titles:
        _bind(cur, t, _recording(mb, t, artist))
        (track,) = _on(cur, t)
        tracks.append(track)
        _phantom_slot_on(cur, track, artist, _recording(mb, titles[t], artist))
    runs = []
    for batch in (10 ** 9, 1):
        monkeypatch.setattr(db_pool, "ID_BATCH", batch)
        named = []

        def seen(conn, cursor, statement, params, context, executemany):
            if "FROM album_tracks atr" in statement:
                named.append(len(params["tracks"]))
        event.listen(Engine, "before_cursor_execute", seen)
        try:
            with database.SessionLocal() as s:
                st = occurrence.slots_off_owned(s, tracks)
                slots = [tuple(r) for r in s.execute(text("""
                    SELECT at.album_id::text, at.track_id::text, t.title, a.name
                      FROM album_tracks at JOIN tracks t ON t.id = at.track_id
                      JOIN track_artists ta ON ta.track_id = t.id JOIN artists a ON a.id = ta.artist_id
                     ORDER BY 1, 2, 4"""))]
                s.rollback()
        finally:
            event.remove(Engine, "before_cursor_execute", seen)
        runs.append((st, slots, max(named)))
    (whole, whole_slots, _), (parted, parted_slots, most) = runs
    assert whole["slots"] == 4 and whole_slots and not set(tracks) & {t for _a, t, _n, _r in whole_slots}
    assert (parted, parted_slots) == (whole, whole_slots)
    assert most == 1



def test_a_move_of_slots_settles_and_sweeps_a_part_at_a_time(cur, mb, library, monkeypatch):
    """The slots a settle moves onto their keys: their albums' tracklists are
    read, and the tracks they left swept, db_pool.ID_BATCH a statement
    (MEM-BOUND-1) — one a part lands where one statement over all lands."""
    import database
    import db_pool
    from sqlalchemy import text
    from canon import occurrence
    from tests.test_hqp_library import _Arrays
    artist = "Nat King Cole"
    titles = {"Azure‐té": "Azure‐tè", "Mona Lisa": "Mona Lísa", "Nature Boy": "Nature Bóy"}
    _import(*[_md(library, t, 1, t, artist, 180.0 + i, album=t) for i, t in enumerate(titles)])
    _settle()
    tracks, albums = [], []
    for t in titles:
        _bind(cur, t, _recording(mb, t, artist))
        (track,) = _on(cur, t)
        tracks.append(track)
        albums.append(_phantom_slot_on(cur, track, artist, _recording(mb, titles[t], artist)))
    real = occurrence._settle_slots
    runs = []
    for batch in (10 ** 9, 1):
        monkeypatch.setattr(db_pool, "ID_BATCH", batch)
        settled = []

        class Seen:
            def __init__(self, cur):
                self.cur = cur

            def execute(self, sql, params=None):
                if params and params.get("a") is not None:
                    settled.append(len(params["a"]))
                return self.cur.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self.cur, name)
        monkeypatch.setattr(occurrence, "_settle_slots", lambda cur, ids, st: real(Seen(cur), ids, st))
        with database.SessionLocal() as s:
            with _Arrays() as sent:
                st = occurrence.slots_off_owned(s, tracks)
            state = [tuple(r) for r in s.execute(text("""
                SELECT at.album_id::text, at.position, at.track_id::text, t.title
                  FROM album_tracks at JOIN tracks t ON t.id = at.track_id ORDER BY 1, 2"""))]
            kept = sorted(r[0] for r in s.execute(text("SELECT id::text FROM tracks")))
            s.rollback()
        runs.append((st, state, kept, max(settled), sent.most(tracks, where="DELETE FROM tracks")))
    (whole, whole_state, whole_kept, _, _), (parted, parted_state, parted_kept, settled, swept) = runs
    assert whole["slots"] == 3 and runs[0][3] == 3
    assert (parted, parted_state, parted_kept) == (whole, whole_state, whole_kept)
    assert (settled, swept) == (1, 1)

def test_a_slot_a_later_stamp_tells_apart_leaves_at_the_next_settle(cur, mb, library):
    """A carried slot of another recording on a track whose file is bound to
    nothing stays (a collapse nulls the stamps it doubts); the canon's next
    pass stamps the file and ends with a settle, which sends the slot on —
    a node reaches the same state whether the stamp came before its start's
    sweep or after (CANON-SYNC-1E review round 1)."""
    import db_migrate
    artist = "Nat King Cole"
    _import(_md(library, "Azure", 1, "Azure‐té", artist, 180.0, album="Azure"))
    _settle()
    (azure,) = _on(cur, "Azure‐té")
    album = _phantom_slot_on(cur, azure, artist, _recording(mb, "Azure‐tè", artist))
    assert db_migrate._slots_off_owned()["slots"] == 0
    _bind(cur, "Azure‐té", _recording(mb, "Azure‐té", artist))
    cur.execute("SELECT album_variant_id FROM media_files WHERE track_id = %s", (azure,))
    copy = cur.fetchone()["album_variant_id"]
    from database import SessionLocal
    with SessionLocal() as db:        # as the canon's pass ends: its artists' copies
        occurrence.settle_copies(db, [copy], complete=True)
        db.commit()
    assert _slot_of(cur, album) == [(str(track_uuid("Azure‐tè", artist)), "Azure‐tè", artist)]
    assert _on(cur, "Azure‐té") == [azure]


@pytest.mark.parametrize("shape", ["slot_merged", "file_merged", "both_merged", "forwarded"])
def test_a_slot_of_the_files_recording_under_another_mbid_goes_with_the_file(cur, mb, library, shape):
    """The phantom slot and the file name one recording under two MBIDs — one
    merged into the other, both into a third (the dump's redirect), or one
    MusicBrainz answered forwarded to the other: it is the file's slot and
    goes with it."""
    artist = "Nat King Cole"
    _import(_md(library, "Azure", 1, "Azure‐te", artist, 180.0, album="Azure"))
    (old,) = _on(cur, "Azure‐te")
    rec = _recording(mb, "Azure‐té", artist)
    merged, other = mbid(), mbid()

    def redirect(gid):
        cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                    "SELECT %s, id FROM mb_recording WHERE gid = %s", (gid, rec))
    file_rec, slot_rec = {"slot_merged": (rec, merged), "file_merged": (merged, rec),
                          "both_merged": (merged, other), "forwarded": (rec, merged)}[shape]
    if shape == "forwarded":
        cur.execute("INSERT INTO mbws_answers (kind, mbid, status, target) "
                    "VALUES ('recording', %s, 'forwarded', %s)", (merged, rec))
    else:
        redirect(merged)
        if shape == "both_merged":
            redirect(other)
    _bind(cur, "Azure‐te", file_rec)
    album = _phantom_slot_on(cur, old, artist, slot_rec)
    _settle()
    new = str(track_uuid("Azure‐té", artist))
    assert _on(cur, "Azure‐te") == [new]
    assert _slot_of(cur, album) == [(new, "Azure‐té", artist)]


def _merged_away(cur, mb, title, artist):
    """A recording MusicBrainz names `title` and an MBID it merged into it
    since (the dump holds the target's row and the redirect alone)."""
    target = _recording(mb, title, artist)
    old = mbid()
    cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                "SELECT %s, id FROM mb_recording WHERE gid = %s", (old, target))
    return old


def test_a_file_stamped_with_a_merged_recordings_mbid_reads_the_recording_it_went_into(
        cur, mb, library, monkeypatch):
    """B-265: the file's binding names an MBID MusicBrainz has since merged
    into the recording it names "Señorita"; a node with the dump reads that
    name through the dump's redirect, as a node fed by slices follows
    MusicBrainz's forward. Red before: the file stayed on its tag's title."""
    import mb_backend
    monkeypatch.setattr(mb_backend, "LOCAL_DUMP", True)
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('musicbrainz.db_version', '\"d1\"')")
    _import(_md(library, "Romance", 1, "Senorita", "Camila Cabello", 191.0, album="Romance"))
    _bind(cur, "Senorita", _merged_away(cur, mb, "Señorita", "Camila Cabello"))
    _settle()
    assert _on(cur, "Senorita") == [str(track_uuid("Señorita", "Camila Cabello"))]


def test_the_redirects_loaded_after_the_dump_wake_the_artists_of_the_files_they_redirect(
        cur, mb, library, monkeypatch, tmp_path):
    """A dump node whose load predates the table loads it at its next update
    (a table its completed load lacks) and wakes the canon of the owned
    artists whose files carry a merged MBID — no one else's."""
    import mb_dump_load
    from uuid_utils import artist_uuid
    _import(_md(library, "Romance", 1, "Senorita", "Camila Cabello", 191.0, album="Romance"),
            _md(library, "Sorcerer", 1, "Aida", "Miles Davis", 300.0, album="Sorcerer"))
    _bind(cur, "Senorita", _merged_away(cur, mb, "Señorita", "Camila Cabello"))
    _bind(cur, "Aida", _recording(mb, "Aida", "Miles Davis"))
    cur.execute("UPDATE artists SET last_mb_sync = now()")
    loaded = []
    monkeypatch.setattr(mb_dump_load, "latest_version", lambda: "v1")
    monkeypatch.setattr(mb_dump_load, "loaded_version", lambda: "v1")
    monkeypatch.setattr(mb_dump_load, "stats", lambda: {"loaded": True,
                                                        "missing_tables": ["mb_recording_gid_redirect"]})
    monkeypatch.setattr(mb_dump_load, "download", lambda version, archive, cb, hold: str(tmp_path / archive))
    monkeypatch.setattr(mb_dump_load, "stream_load",
                        lambda archive, version, cb, tables, hold, last: loaded.extend(tables))
    assert mb_dump_load.download_and_load()["added"] == ["mb_recording_gid_redirect"]
    assert loaded == [("mb_recording_gid_redirect", "recording_gid_redirect")]
    cur.execute("SELECT id::text AS id FROM artists WHERE last_mb_sync IS NULL")
    assert [r["id"] for r in cur.fetchall()] == [str(artist_uuid("Camila Cabello"))]
