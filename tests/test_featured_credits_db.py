"""Who else is on an owned track, by its files (TAG-CREDITS-2, B-539).

Until 2026-12-23 a file's tag wrote its first artist alone (since
CANON-SYNC-1, 2026-12-02) and MusicBrainz's credit of the recording a file is
bound to was read by nobody: 2 742 guests of 2 230 owned tracks had no row on
the maintainer's library, and "Brian Auger" found none of the album he plays
on unless a slot of MusicBrainz's named him. credits.derive_featured derives
them from the files: MusicBrainz's credit first, then the tag, then the
title's "(feat. X)".

On a real PostgreSQL built from the migrations, MusicBrainz's rows as a dump
or a slice brings them (mb_fakes); skipped without a cluster."""

import sys
import uuid
from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import credits  # noqa: E402
import mb_fakes  # noqa: E402
import scanner  # noqa: E402
from mb_fakes import FakeMusicBrainz, Slice, credit, drain, mbid  # noqa: E402
from tests.test_canon_with_db import _credit, _cur, node  # noqa: E402,F401
from tests.test_copy_removal_db import _away, _remove_away, library  # noqa: E402,F401
from uuid_utils import artist_uuid, track_uuid  # noqa: E402

UNKNOWN = "125ec42a-7229-4250-afc5-e057484327fe"        # MusicBrainz's "[unknown]"


class Songs:
    """Files scanned one to a copy, and MusicBrainz's recordings they are
    bound to; `kept` its artists by name."""

    def __init__(self, conn):
        self.conn = conn
        self.cur = _cur(conn)
        self.s = Slice(conn.cursor())
        self.kept: dict = {}

    def knows(self, *names, **aliased) -> "Songs":
        for name in names:
            gid = mbid()
            self.kept[name] = (self.s.artist(gid, name), gid)
        return self

    def recording(self, *members, title="Song") -> str:
        """members: a name (joined by ", "), or (name, join phrase[, credited])."""
        rec = mbid()
        rows = [m if isinstance(m, tuple) else (m, ", ") for m in members]
        rows[-1] = (rows[-1][0], "", *rows[-1][2:])
        cid = _credit(self.s, *((self.kept[m[0]][0], m[2] if len(m) > 2 else m[0], m[1]) for m in rows))
        self.s.cur.execute("INSERT INTO mb_recording (id, gid, name, artist_credit, length) "
                           "VALUES (%s, %s, %s, %s, 240000)", (next(mb_fakes._ids), rec, title, cid))
        return rec

    def file(self, artist, title="Song", rec=None, copy="One") -> str:
        """A file of its own copy, bound to `rec` as the canon binds it, and
        its copy settled as the pass's end settles it; returns its track."""
        from config import settings
        root = f"{settings.music_library_path}/{copy}"
        path = f"{root}/01. {title}.flac"
        scanner.import_metadata([(root, {
            "file_path": path, "title": title, "artist": artist, "album_artist": None, "album": copy,
            "track_number": 1, "disc_number": 1, "duration_seconds": 240.0, "file_format": "FLAC",
            "is_lossless": True, "sample_rate": 44100, "bit_depth": 16})], sink=scanner.LOCAL_FILES, stats={})
        if rec:
            self.cur.execute("UPDATE media_files SET recording_mbid = %s WHERE file_path LIKE %s",
                             (rec, f"%/{copy}/%"))
            self.settle(copy)
        self.cur.execute("SELECT track_id::text AS t FROM media_files WHERE file_path LIKE %s", (f"%/{copy}/%",))
        return self.cur.fetchone()["t"]

    def settle(self, *copies) -> dict:
        import database
        from canon import occurrence
        self.cur.execute("SELECT id FROM album_variants WHERE %(c)s = '{}' OR raw_title = ANY(%(c)s)",
                         {"c": list(copies)})
        with database.SessionLocal() as db:
            st = occurrence.settle_copies(db, [r["id"] for r in self.cur.fetchall()], complete=True)
            db.commit()
        return st

    def derive(self, *tracks, **kw) -> dict:
        import database
        with database.SessionLocal() as db:
            st = credits.derive_featured(db, tracks, **kw)
            db.commit()
        return st

    def credited(self, track, role="featured") -> dict:
        self.cur.execute("SELECT a.name, ta.source::text AS s FROM track_artists ta "
                         "JOIN artists a ON a.id = ta.artist_id WHERE ta.track_id = %s AND ta.role = %s",
                         (track, role))
        return {r["name"]: r["s"] for r in self.cur.fetchall()}

    def feature(self, track, name, source=None) -> str:
        aid = str(artist_uuid(name))
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (aid, name))
        self.cur.execute("INSERT INTO track_artists (track_id, artist_id, role, source) "
                         "VALUES (%s, %s, 'featured', %s)", (track, aid, source))
        return aid

    def slot(self, track, rec, *names, album="Elsewhere") -> str:
        """A phantom album of MusicBrainz's group whose one slot, credited to
        `names`, sits on `track` as the mint left it."""
        group, release = mbid(), mbid()
        cid = self.s.credit(*((self.kept[n][0], n) for n in names))
        self.s.release(release, album, self.s.release_group(group, album, cid), cid, [("Song", 240000, rec)])
        aid = str(uuid.uuid4())
        self.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, %s, %s)", (aid, album, group))
        self.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')",
                         (aid, str(artist_uuid(names[0]))))
        self.cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid, length_ms) "
                         "VALUES (%s, %s, 1, 1, %s, 240000)", (aid, track, rec))
        return aid

    def rows(self) -> list:
        self.cur.execute("SELECT ta.*, ta.xmin::text AS x FROM track_artists ta ORDER BY 1, 3, 2")
        return [dict(r) for r in self.cur.fetchall()]


@pytest.fixture
def songs(node):  # noqa: F811
    s = Songs(node)
    yield s
    s.cur.close()


# -- whom a file names ---------------------------------------------------------

@pytest.mark.parametrize("known, tag, title, members, guests", (
    # MusicBrainz's credit of the recording, whatever the tag says
    (("Jeff Golub", "Brian Auger"), "Jeff Golub", "Song", ("Jeff Golub", "Brian Auger"), {"Brian Auger": "mb"}),
    # the file's artist is no first name of the credit
    (("Blue Man Group", "Annette Strean"), "Blue Man Group", "Song", ("Annette Strean", "Blue Man Group"),
     {"Annette Strean": "mb"}),
    # … and a name of the tag's MusicBrainz knows as one artist beside it (Q4)
    (("Lil Jon", "The East Side Boyz", "Too $hort"), "Lil Jon & The East Side Boyz", "Song",
     ("Lil Jon", "Too $hort"), {"Too $hort": "mb", "The East Side Boyz": "tag"}),
    # one MusicBrainz does not know is none there
    (("Lil Jon", "Too $hort"), "Lil Jon feat. Nobody Knows Him", "Song", ("Lil Jon", "Too $hort"),
     {"Too $hort": "mb"}),
    # no recording: the tag
    (("Jeff Golub", "Brian Auger"), "Jeff Golub With Brian Auger", "Song", None, {"Brian Auger": "tag"}),
    (("Riva Starr",), "Riva Starr feat. Elza & Nobody Known", "Song", None,
     {"Elza & Nobody Known": "tag"}),
    (("Riva Starr",), "Riva Starr feat. Elza, vs. Nobody", "Song", None, {"Elza": "tag", "Nobody": "tag"}),
    # MusicBrainz credits the artist alone: the tag
    (("Jeff Golub", "Brian Auger"), "Jeff Golub & Brian Auger", "Song", ("Jeff Golub",), {"Brian Auger": "tag"}),
    # MusicBrainz credits others without him (a DJ mix): nobody of them
    (("Sasha", "Orbital", "Way Out West", "Guest"), "Sasha feat. Guest", "Song", ("Orbital", "Way Out West"),
     {"Guest": "tag"}),
    (("Sasha", "Orbital", "Way Out West"), "Sasha", "Song", ("Orbital", "Way Out West"), {}),
    # the title, where neither names anybody: MusicBrainz's names alone (Q3)
    (("Michael Jackson", "Fats"), "Michael Jackson", "Invincible (feat. Fats)", None, {"Fats": "tag"}),
    (("Michael Jackson", "Fats"), "Michael Jackson", "Invincible [Featuring Fats]", ("Michael Jackson",),
     {"Fats": "tag"}),
    (("Michael Jackson",), "Michael Jackson", "Invincible (feat. DARK dnb remix)", None, {}),
    (("Michael Jackson", "Fats"), "Michael Jackson", "Invincible feat. Fats", None, {}),
    (("Michael Jackson", "Fats", "Slash"), "Michael Jackson & Slash", "Invincible (feat. Fats)", None,
     {"Slash": "tag"}),
    # a composer before MusicBrainz's ";" is none
    (("Vivaldi", "I Musici", "Felix Ayo"), "I Musici", "Song", (("Vivaldi", "; "), "I Musici", "Felix Ayo"),
     {"Felix Ayo": "mb"}),
    (("Vivaldi", "I Musici"), "I Musici feat. Vivaldi", "Song", (("Vivaldi", "; "), "I Musici"), {}),
    # nor is a name no artist is
    (("Mel Tormé", "His Orchestra", "Sonny Burke"), "Mel Tormé", "Song",
     ("Mel Tormé", "Sonny Burke", "His Orchestra"), {"Sonny Burke": "mb"}),
    # ID3v1's field cut the last name off (30 characters)
    (("Sasha",), "Sasha feat. The Way Out West Ba", "Song", None, {"The Way Out West Ba": "tag"}),
    (("Sasha",), "Sasha feat. The Way Out West B", "Song", None, {}),
    # the file's own artist, spelt otherwise by the credit
    (("Sinéad O\u2019Connor", "Terry Hall"), "Sinead O'Connor", "Song", ("Sinéad O\u2019Connor", "Terry Hall"),
     {"Terry Hall": "mb"}),
    # credited under another name: his own
    (("Bob Sinclar", "Gary Pine"), "Bob Sinclar", "Song", ("Bob Sinclar", ("Gary Pine", "", "Gary \u201cNesta\u201d Pine")),
     {"Gary Pine": "mb"}),
))
def test_whom_a_file_names_beside_its_artist(songs, known, tag, title, members, guests):
    songs.knows(*known)
    track = songs.file(tag, title, members and songs.recording(*members, title=title))
    assert songs.credited(track) == guests
    before = songs.rows()
    assert songs.derive(track) == {"written": 0, "let_go": 0, "tracks": 0}
    songs.settle()
    assert songs.rows() == before                       # not a row written again
    songs.cur.execute("SELECT count(*) AS n FROM artist_mbids")
    assert songs.cur.fetchone()["n"] == 0               # an MBID would derive the guest's whole discography


def test_a_credit_on_one_row_of_several_names_is_all_its_names(songs):
    """"Lauge & Baba Gnohm", one artist of MusicBrainz's by its name, on a
    recording MusicBrainz credits to the two."""
    songs.knows("Lauge & Baba Gnohm", "Lauge", "Baba Gnohm")
    track = songs.file("Lauge & Baba Gnohm", rec=songs.recording("Lauge", "Baba Gnohm"))
    assert songs.credited(track, "primary") == {"Lauge & Baba Gnohm": None}
    assert songs.credited(track) == {"Lauge": "mb", "Baba Gnohm": "mb"}


def test_musicbrainz_s_special_purpose_artists_are_no_guests(songs):
    songs.knows("Sasha")
    songs.kept["[unknown]"] = (songs.s.artist(UNKNOWN, "[unknown]"), UNKNOWN)
    assert songs.credited(songs.file("Sasha", rec=songs.recording("Sasha", "[unknown]"))) == {}


def test_a_merged_recording_reads_the_one_it_went_into(songs):
    songs.knows("Sasha", "Orbital")
    old, new = mbid(), songs.recording("Sasha", "Orbital")
    songs.cur.execute("INSERT INTO mb_recording_gid_redirect (gid, new_id) "
                      "SELECT %s, id FROM mb_recording WHERE gid = %s", (old, new))
    assert songs.credited(songs.file("Sasha", rec=old)) == {"Orbital": "mb"}


def test_a_guest_a_row_of_another_spelling_holds_is_that_artist(songs):
    """The row bound to MusicBrainz's artist, whatever its name; else the one
    on the track that is him."""
    songs.knows("Sasha", "Paul van Dyk")
    songs.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'PvD')", (str(artist_uuid("PvD")),))
    songs.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                      (songs.kept["Paul van Dyk"][1], str(artist_uuid("PvD"))))
    assert songs.credited(songs.file("Sasha", rec=songs.recording("Sasha", "Paul van Dyk"))) == {"PvD": "mb"}


@pytest.mark.parametrize("held_by, his_own_row, credited", (
    ("Marlowe", True, "Marlow"),            # an alias of his, and an artist of its own
    ("Marlow Tribute", True, "Marlow"),     # a name MusicBrainz does not give him
    ("Marlowe", False, "Marlowe"),
    ("DJ Marlow", True, "DJ Marlow"),       # his alias and nobody else's name: he, spelt otherwise
    ("Marlowe", "a namesake's", "Marlowe")))
def test_a_guest_keeps_the_row_of_his_own_name(songs, held_by, his_own_row, credited):
    """CANON-LOWS-1 (B-641, S8): the owner's album by Marlow is tagged
    "Marlowe", so that row holds Marlow's MBID, rightly; a guest "Marlow" of
    another record, whose own name has its row, is not shown as "Marlowe"."""
    songs.knows("Sasha", "Marlowe")
    gid = mbid()
    songs.kept["Marlow"] = (songs.s.artist(gid, "Marlow", ("Marlowe", "DJ Marlow")), gid)
    songs.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(artist_uuid(held_by)), held_by))
    songs.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                      (gid, str(artist_uuid(held_by))))
    if his_own_row:
        songs.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Marlow')", (str(artist_uuid("Marlow")),))
    if his_own_row == "a namesake's":
        songs.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                          (mbid(), str(artist_uuid("Marlow"))))
    by_credit = songs.file("Sasha", rec=songs.recording("Sasha", "Marlow"))
    by_tag = songs.file("Sasha feat. Marlow", "Theme", copy="Two")
    assert (songs.credited(by_credit), songs.credited(by_tag)) == ({credited: "mb"}, {credited: "tag"})
    before = songs.rows()
    songs.derive(by_credit, by_tag)
    assert songs.rows() == before


@pytest.mark.parametrize("fed_by, credited", (("dump", "Marlow"), ("slices", "Tricky Marlow")))
def test_a_name_he_is_not_known_by_is_no_word_on_a_guest_whose_aliases_are_not_here(songs, fed_by, credited):
    """A slice of another artist's brings a guest it credits without his
    aliases (mb_slice_queries.get_slice_one)."""
    from desktop.p2p import mb_asks
    songs.knows("Sasha", "Marlow")
    held_by = str(artist_uuid("Tricky Marlow"))
    songs.cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Tricky Marlow'), (%s, 'Marlow')",
                      (held_by, str(artist_uuid("Marlow"))))
    songs.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                      (songs.kept["Marlow"][1], held_by))
    if fed_by == "slices":
        songs.cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
    rows = [{"track_id": "t", "mbid": songs.kept["Marlow"][1], "name": "Marlow", "mb_name": "Marlow"}]
    credits._resolve(songs.cur, rows, {}, mint=False, of="track_id")
    assert rows[0]["artist_id"] == str(artist_uuid(credited))


def test_a_row_named_after_two_of_the_credit_is_neither_of_them(songs):
    """A canon of June 2026 left the guest's MBID on the compound's row: "Jeff
    Golub With Brian Auger" is no guest of Jeff Golub's, Brian Auger is — the
    tracks' credits and the album's read it alike."""
    songs.knows("Jeff Golub", "Brian Auger", "Percy Faith", "The Percy Faith Orchestra")
    for spelt, name in (("Jeff Golub With Brian Auger", "Brian Auger"),
                        ("Percy Faith and His Orchestra", "The Percy Faith Orchestra")):
        songs.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (str(artist_uuid(spelt)), spelt))
        songs.cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'overlap_verified')",
                          (songs.kept[name][1], str(artist_uuid(spelt))))
    track = songs.file("Jeff Golub With Brian Auger", rec=songs.recording(("Jeff Golub", " with "), "Brian Auger"))
    assert songs.credited(track, "primary") == {"Jeff Golub": None}
    assert songs.credited(track) == {"Brian Auger": "mb"}
    # one more name of his own is his
    his = songs.recording("Percy Faith", "The Percy Faith Orchestra", title="Theme")
    assert songs.credited(songs.file("Percy Faith", "Theme", his, copy="Two")) == {"Percy Faith and His Orchestra": "mb"}
    group = mbid()
    songs.s.release_group(group, "One", _credit(songs.s, (songs.kept["Jeff Golub"][0], "Jeff Golub", " with "),
                                                (songs.kept["Brian Auger"][0], "Brian Auger", "")))
    songs.cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE title = 'One' RETURNING id::text AS id", (group,))
    album = songs.cur.fetchone()["id"]
    credits.derive_album_credits([album])
    songs.cur.execute("SELECT a.name FROM album_credits ac JOIN artists a ON a.id = ac.artist_id "
                      "WHERE ac.album_id = %s ORDER BY ac.position", (album,))
    assert [r["name"] for r in songs.cur.fetchall()] == ["Jeff Golub", "Brian Auger"]


# -- a track is all its files --------------------------------------------------

def test_a_track_s_guests_are_all_its_files_and_a_copy_gone_takes_its_own(songs):
    """Two copies of one track, one bound, one naming another guest; a copy
    gone takes the guest it alone named with it, and the artist nothing names
    any more."""
    songs.knows("Sasha", "Orbital", "Guest")
    track = songs.file("Sasha", rec=songs.recording("Sasha", "Orbital"))
    assert songs.file("Sasha feat. Guest", copy="Two") == track
    assert songs.credited(track) == {"Orbital": "mb", "Guest": "tag"}
    _away(songs.cur, "Two")
    _remove_away()
    songs.cur.execute("SELECT count(*) AS n FROM media_files")
    assert songs.cur.fetchone()["n"] == 1
    assert songs.credited(track) == {"Orbital": "mb"}
    songs.cur.execute("SELECT 1 FROM artists WHERE name = 'Guest'")
    assert songs.cur.fetchone() is None


def test_a_re_read_that_moves_a_file_leaves_no_guest_of_its_on_the_track_others_keep(songs):
    songs.knows("Sasha", "Orbital", "Guest")
    track = songs.file("Sasha feat. Guest")
    assert songs.file("Sasha", copy="Two") == track
    assert songs.credited(track) == {"Guest": "tag"}
    import database
    from config import settings
    root = f"{settings.music_library_path}/One"
    md = {"file_path": f"{root}/01. Song.flac", "title": "Song", "artist": "Orbital feat. Guest",
          "album_artist": None, "album": "One", "track_number": 1, "disc_number": 1, "duration_seconds": 240.0,
          "file_format": "FLAC", "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}
    with database.SessionLocal() as db:
        row = db.execute(scanner._REREAD_ROWS_SQL, {"paths": [md["file_path"]]}).one()
    scanner.reread_metadata([(root, md, row)], {md["file_path"]: ("One", "Orbital", None, None)}, {"errors": 0}, {},
                            set())
    songs.cur.execute("SELECT track_id::text AS t FROM media_files WHERE id = %s", (row.id,))
    moved = songs.cur.fetchone()["t"]
    assert moved == str(track_uuid("Song", "Orbital"))
    assert (songs.credited(moved), songs.credited(track)) == ({"Guest": "tag"}, {})


# -- whose row is whose --------------------------------------------------------

def test_the_derive_takes_over_a_row_it_names_and_gives_a_slot_s_back(songs):
    """A row of the mint's a file names too is the derive's; once no file
    names it, it is the mint's again where a slot names the guest and goes
    where none does. A row no file names and no source marks is never touched."""
    songs.knows("Sasha", "Orbital", "Guest", "Third")
    track = songs.file("Sasha", rec=songs.recording("Sasha", "Orbital", "Guest"))
    songs.slot(track, mbid(), "Sasha", "Orbital")
    songs.feature(track, "Third")
    assert songs.credited(track) == {"Orbital": "mb", "Guest": "mb", "Third": None}
    songs.cur.execute("UPDATE media_files SET recording_mbid = %s", (songs.recording("Sasha", title="Alone"),))
    assert songs.derive(track) == {"written": 0, "let_go": 2, "tracks": 1}
    assert songs.credited(track) == {"Orbital": None, "Third": None}
    songs.cur.execute("SELECT 1 FROM artists WHERE name = 'Guest'")
    assert songs.cur.fetchone() is None
    songs.cur.execute("UPDATE media_files SET raw_artist = 'Sasha feat. Orbital & Guest'")
    assert songs.derive(track)["written"] == 2
    # a slot names the one: MusicBrainz's word, which travels, whatever the tag says
    assert songs.credited(track) == {"Orbital": "mb", "Guest": "tag", "Third": None}


def test_a_file_s_guests_are_its_own_word_whatever_it_was_read_as_before(songs):
    """The scan reads the tag before the canon binds the file: the row the tag
    made is no evidence of whom MusicBrainz credits under that name, nor is
    another copy's tag of a second person."""
    songs.knows("Sasha", "Orbital")
    track = songs.file("Sasha feat. Orbital Bros")
    assert songs.credited(track) == {"Orbital Bros": "tag"}
    rec = songs.recording("Sasha", ("Orbital", "", "Orbital Bros"))
    assert songs.file("Sasha feat. Orbital Bros", rec=rec, copy="Two") == track
    assert songs.credited(track) == {"Orbital": "mb"}
    assert songs.derive(track) == {"written": 0, "let_go": 0, "tracks": 0}


def test_the_ai_s_word_on_a_name_is_a_guest_s_too(songs):
    songs.knows("Sasha", "The Orbital Band")
    songs.cur.execute("INSERT INTO ai_artist_verdicts (name, mb_name, mbid) VALUES ('Orbitall', 'The Orbital Band', %s)",
                      (songs.kept["The Orbital Band"][1],))
    assert songs.credited(songs.file("Orbitall", "Other", copy="Two"), "primary") == {"The Orbital Band": None}
    assert songs.credited(songs.file("Sasha feat. Orbitall")) == {"The Orbital Band": "tag"}


def test_a_slot_whose_key_is_not_here_keeps_musicbrainz_s_word_and_no_tag_s(songs):
    songs.knows("Sasha")
    track = songs.file("Sasha")
    album = str(uuid.uuid4())
    songs.cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'Away', %s)", (album, mbid()))
    songs.cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, recording_mbid) "
                      "VALUES (%s, %s, 1, 1, %s)", (album, track, mbid()))
    songs.feature(track, "Orbital", "mb")
    songs.feature(track, "Guest", "tag")
    songs.derive(track)
    assert songs.credited(track) == {"Orbital": None}
    # nor does a tag that names him make the mint's row a tag's
    songs.cur.execute("UPDATE media_files SET raw_artist = 'Sasha feat. Orbital'")
    assert songs.derive(track)["written"] == 0
    assert songs.credited(track) == {"Orbital": None}


def test_a_track_no_file_is_on_keeps_musicbrainz_s_guests_as_the_mint_s(songs):
    songs.knows("Sasha", "Orbital", "Guest")
    track = songs.file("Sasha", rec=songs.recording("Sasha", "Orbital"))
    songs.feature(track, "Guest", "tag")
    songs.cur.execute("DELETE FROM media_files")
    songs.derive(track)
    assert songs.credited(track) == {"Orbital": None}


def test_a_re_mint_takes_off_the_slots_rows_and_no_file_s(songs):
    """The two writers of a slot's credit: a featured row the credit no
    longer names comes off, one a file of the track names stays."""
    import database
    import discography
    songs.knows("Sasha", "Orbital", "Guest")
    rec = songs.recording("Sasha", "Orbital")
    track = songs.file("Sasha feat. Guest")
    album = songs.slot(track, rec, "Sasha", "Orbital")
    songs.feature(track, "Retired")
    with database.SessionLocal() as db:
        key = discography.held_slot_keys(album, db)[(1, 1)]
        discography._credit_slot_track(db, {**key, "track_id": track})
        db.commit()
    assert songs.credited(track) == {"Orbital": None, "Guest": "tag"}
    songs.feature(track, "Retired")
    songs.cur.execute("SELECT musicbrainz_id::text AS g FROM albums WHERE id = %s", (album,))
    assert discography._persist_phantom_tracklist(album, str(artist_uuid("Sasha")), "Sasha",
                                                  songs.cur.fetchone()["g"])
    assert songs.credited(track) == {"Orbital": None, "Guest": "tag"}


def test_a_merge_of_artists_or_tracks_keeps_who_says_the_credit(songs):
    import database
    from canon.identity import _update_track_uuid, repoint_track_artists
    songs.knows("Sasha")
    one, two = songs.file("Sasha", "One"), songs.file("Sasha", "Two", copy="Two")
    spelt = songs.feature(one, "Orbitall", "mb")
    his = songs.feature(one, "Orbital", "tag")
    songs.feature(two, "Orbitall", "tag")
    with database.SessionLocal() as db:
        repoint_track_artists(db, spelt, his)
        db.commit()
    assert (songs.credited(one), songs.credited(two)) == ({"Orbital": "mb"}, {"Orbital": "tag"})
    songs.feature(two, "Guest", "tag")
    songs.feature(one, "Guest")
    with database.SessionLocal() as db:
        _update_track_uuid(db, one, two)
        db.commit()
    assert songs.credited(two) == {"Orbital": "mb", "Guest": "tag"}


# -- the first artist once ------------------------------------------------------

BOTH_AT_ONCE = """
    SELECT t.title, a.name FROM track_artists g JOIN track_artists p USING (track_id, artist_id)
      JOIN tracks t ON t.id = g.track_id JOIN artists a ON a.id = g.artist_id
     WHERE g.role = 'featured' AND p.role = 'primary' ORDER BY 1, 2"""


def test_the_name_a_move_makes_the_first_is_a_guest_no_more(songs, monkeypatch):
    """A track of "Gabriel Le Mar" that holds the tag's whole name as a guest
    of no file's (an earlier reading's), its files moved to that name: until
    2026-12-25 he was its first artist and its guest at once, and so was he on
    the track made for a phantom slot the move sent on."""
    from canon.occurrence import _ArtistReading
    whole = "Gabriel Le Mar vs. Cylancer"
    songs.knows(whole, "Gabriel Le Mar", "Cylancer", "George Din")
    with monkeypatch.context() as m:
        m.setattr(_ArtistReading, "_registered", lambda self, names: set())
        track = songs.file(whole, "Azure-Te", songs.recording(whole, "George Din", title="Azure-Te"))
        songs.feature(track, whole)
        songs.slot(track, songs.recording("Gabriel Le Mar", title="Azure-T\u00e8"), "Gabriel Le Mar")
        # a release this node holds no more: the slot goes by its track's credit
        songs.cur.execute("DELETE FROM mb_release")
    assert (songs.credited(track, "primary"), songs.credited(track)) == (
        {"Gabriel Le Mar": None}, {"Cylancer": "tag", whole: None})
    songs.settle()
    songs.cur.execute("SELECT track_id::text AS t FROM media_files")
    track = songs.cur.fetchone()["t"]
    assert (songs.credited(track, "primary"), songs.credited(track)) == ({whole: None}, {"George Din": "mb"})
    songs.cur.execute("SELECT t.title, a.name FROM album_tracks s JOIN tracks t ON t.id = s.track_id "
                      "JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary' "
                      "JOIN artists a ON a.id = ta.artist_id")
    assert [dict(r) for r in songs.cur.fetchall()] == [{"title": "Azure-T\u00e8", "name": whole}]
    songs.cur.execute(BOTH_AT_ONCE)
    assert songs.cur.fetchall() == []


@pytest.mark.parametrize("source", (None, "tag", "mb"))
def test_the_derive_takes_off_a_first_artist_an_earlier_release_left_a_guest(songs, source):
    songs.knows("Sasha", "Orbital")
    track = songs.file("Sasha", rec=songs.recording("Sasha", "Orbital"))
    songs.feature(track, "Sasha", source)
    # a slot whose key is not held keeps MusicBrainz's word, not that he is his own guest
    songs.slot(track, mbid(), "Sasha", "Orbital")
    songs.cur.execute("DELETE FROM mb_release")
    assert songs.derive(track) == {"written": 0, "let_go": 1, "tracks": 1}
    assert (songs.credited(track, "primary"), songs.credited(track)) == ({"Sasha": None}, {"Orbital": "mb"})
    assert songs.derive(track) == {"written": 0, "let_go": 0, "tracks": 0}


def test_a_merge_leaves_the_first_artist_once(songs):
    """Neither of artists (one track's first, the other its guest) nor of
    tracks (the survivor's first the other's guest): no derive follows either."""
    import database
    from canon.identity import _update_track_uuid, repoint_track_artists
    songs.knows("Sasha", "Orbital")
    first, guest = songs.file("Sasha", "One"), songs.file("Orbital", "Two", copy="Two")
    spelt = songs.feature(first, "Sascha", "mb")
    songs.cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Three')", (three := str(uuid.uuid4()),))
    songs.cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                      (three, spelt))
    songs.feature(three, "Sasha")
    songs.feature(guest, "Sascha")
    with database.SessionLocal() as db:
        repoint_track_artists(db, spelt, str(artist_uuid("Sasha")))
        db.commit()
    assert [(songs.credited(t, "primary"), songs.credited(t)) for t in (first, three, guest)] == [
        ({"Sasha": None}, {}), ({"Sasha": None}, {}), ({"Orbital": None}, {"Sasha": None})]
    songs.feature(three, "Orbital")
    with database.SessionLocal() as db:
        _update_track_uuid(db, three, guest)
        db.commit()
    # the two were on both, each the other way round: they stay as the survivor has them
    assert (songs.credited(guest, "primary"), songs.credited(guest)) == ({"Orbital": None}, {"Sasha": None})


def test_a_credit_that_names_its_head_again_mints_him_once():
    from discography import slot_keys
    lso, name, gid = str(artist_uuid("London Symphony Orchestra")), "London Symphony Orchestra", mbid()
    slot, = slot_keys("", lso, name, [{
        "disc": 1, "position": 1, "title": "Song", "recording_mbid": None, "length_ms": 240000,
        "credit_names": [{"name": "The LSO", "gid": gid}, {"name": "Orbital", "gid": mbid()},
                         {"name": name, "gid": gid}]}],
        album_rows=[{"id": lso, "name": name, "mbid": gid}])
    assert (slot["head"], [n for _id, n in slot["featured"]]) == (name, ["Orbital"])


def test_a_re_read_stopped_half_way_leaves_no_guest_of_a_moved_file(songs, monkeypatch):
    """A re-read commits what it read every 100 files; the settle that follows
    the last may never come."""
    songs.knows("Sasha", "Orbital")
    track = songs.file("Sasha feat. Guest")
    import database
    from config import settings
    root = f"{settings.music_library_path}/One"
    md = {"file_path": f"{root}/01. Song.flac", "title": "Song", "artist": "Orbital", "album_artist": None,
          "album": "One", "track_number": 1, "disc_number": 1, "duration_seconds": 240.0, "file_format": "FLAC",
          "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}
    with database.SessionLocal() as db:
        row = db.execute(scanner._REREAD_ROWS_SQL, {"paths": [md["file_path"]]}).one()

    def stopped(*a, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(scanner, "settle_copies", stopped)
    with pytest.raises(KeyboardInterrupt):
        scanner.reread_metadata([(root, md, row)], {md["file_path"]: ("One", "Orbital", None, None)},
                                {"errors": 0, "reread": 99}, {}, set())
    songs.cur.execute("SELECT track_id::text AS t FROM media_files")
    moved = songs.cur.fetchone()["t"]
    assert (moved != track, songs.credited(moved), songs.credited(track)) == (True, {}, {})


def test_an_hqplayer_s_copy_forgotten_takes_the_guest_it_alone_named(songs):
    import hqp_library
    from database import get_db_context
    from tests.test_copy_removal_db import _hqp_copies
    songs.knows("Sasha")
    track = songs.file("Sasha")
    held = _hqp_copies(songs.cur)
    songs.cur.execute("UPDATE hqp_library_files SET raw_artist = 'Sasha feat. Guest', raw_track_name = 'Song'")
    songs.derive(track)
    assert songs.credited(track) == {"Guest": "tag"}
    with get_db_context() as db:
        hqp_library._forget(db, held)
        db.commit()
    assert songs.credited(track) == {}


def test_a_removal_s_plan_asks_musicbrainz_nothing(songs, monkeypatch):
    songs.knows("Sasha", "Orbital")
    track = songs.file("Sasha")
    assert songs.file("Sasha", copy="Two") == track
    _fed(songs, monkeypatch)
    songs.cur.execute("UPDATE media_files SET raw_artist = 'Sasha feat. Orbital'")
    _away(songs.cur, "Two")
    scanner.plan_away_removal()
    songs.cur.execute("SELECT count(*) AS n FROM mbws_queue")
    assert songs.cur.fetchone()["n"] == 0
    songs.derive(track)
    songs.cur.execute("SELECT count(*) AS n FROM mbws_queue")
    assert songs.cur.fetchone()["n"] > 0


# -- a derive that fails -------------------------------------------------------

def test_a_track_that_fails_takes_no_other_with_it(songs, monkeypatch):
    import database
    songs.knows("Sasha")
    bad, good = songs.file("Sasha", "Bad"), songs.file("Sasha", "Good", copy="Two")
    songs.cur.execute("UPDATE media_files SET raw_artist = 'Sasha feat. Guest', raw_composers = '{A Writer}'")
    songs.cur.execute("INSERT INTO credits_due (track_id) VALUES (%s)", (bad,))
    named_by = credits._named_by

    def failing(f, *a):
        if f["title"] == "Bad":
            raise RuntimeError("a failure")
        return named_by(f, *a)
    monkeypatch.setattr(credits, "_named_by", failing)
    with database.SessionLocal() as db:
        credits.derive_composers(db, [bad, good])
        db.commit()
    songs.cur.execute("SELECT track_id::text AS t FROM track_credits")
    assert {r["t"] for r in songs.cur.fetchall()} == {bad, good}
    songs.derive(bad, good)
    assert (songs.credited(bad), songs.credited(good)) == ({}, {"Guest": "tag"})
    songs.cur.execute("SELECT track_id::text AS t FROM credits_due")
    assert [r["t"] for r in songs.cur.fetchall()] == [bad]


def test_a_failed_derive_waits_and_the_next_derives_both_kinds(songs, monkeypatch):
    """A track whose derive failed keeps its rows and waits in credits_due;
    whichever derive takes it again writes its composers and its guests."""
    songs.knows("Sasha")
    track = songs.file("Sasha")
    songs.cur.execute("UPDATE media_files SET raw_artist = 'Sasha feat. Guest', raw_composers = '{A Writer}'")
    with monkeypatch.context() as m:
        def failing(*a):
            raise RuntimeError("a failure")
        m.setattr(credits, "_named_by", failing)
        assert songs.derive(track)["written"] == 0
    songs.cur.execute("SELECT count(*) AS n FROM credits_due")
    assert (songs.cur.fetchone()["n"], songs.credited(track)) == (1, {})
    import database
    songs.cur.execute("UPDATE credits_due SET failed_at = now() - interval '1 hour'")
    with database.SessionLocal() as db:
        credits.derive_composers(db, [])
        db.commit()
    songs.cur.execute("SELECT a.name FROM track_credits tc JOIN artists a ON a.id = tc.artist_id")
    assert [r["name"] for r in songs.cur.fetchall()] == ["A Writer"]
    assert songs.credited(track) == {"Guest": "tag"}
    songs.cur.execute("SELECT count(*) AS n FROM credits_due")
    assert songs.cur.fetchone()["n"] == 0


# -- the canon's pass ----------------------------------------------------------

def test_a_copy_the_positional_tier_binds_has_its_guests_from_the_same_pass(node):  # noqa: F811
    """The files of an ensemble's album take their recordings from their
    positions; the pass's settle reads who else is on them, though none of
    the pass's own artists is on the copy."""
    from canon import content
    from tests.test_canon_positional_db import ENSEMBLE, LEADER, _dump_node, _polarity, _release
    with node.cursor() as cur:
        _dump_node(cur)
        _polarity(cur)
        s = Slice(cur)
        leader, ens = s.artist(LEADER, "Jan Gunnar Hoff"), s.artist(ENSEMBLE, "Hoff Ensemble")
        _release(s, cur, mbid(), "Polarity", [(ens, "Hoff Ensemble"), (leader, "Jan Gunnar Hoff")])
        cur.execute("UPDATE artists SET last_mb_sync = now()")
        st = content.canonicalize_pending(take_arriving=True)
        assert st["positional"]["bound_copies"] == 1 and "variants" not in st["positional"]
        cur.execute("""SELECT a.name, ta.source::text, count(*) FROM track_artists ta
                         JOIN artists a ON a.id = ta.artist_id WHERE ta.role = 'featured' GROUP BY 1, 2""")
        got = cur.fetchall()
    assert len(got) == 1 and got[0][1:] == ("mb", 4)


# -- a node fed by slices ------------------------------------------------------

def _fed(songs, monkeypatch) -> FakeMusicBrainz:
    import mb_answers
    from desktop.p2p import mb_asks
    songs.cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_asks.DUMP_MARKER,))
    monkeypatch.setattr(mb_answers, "_wakers", {})
    mb = FakeMusicBrainz().install(monkeypatch)
    for name, (_id, gid) in songs.kept.items():
        mb.artist(gid, name)
    return mb


def test_a_slice_node_waits_for_musicbrainz_s_answer_and_keeps_its_rows_meanwhile(songs, monkeypatch):
    songs.knows("Sasha", "Orbital")
    mb = _fed(songs, monkeypatch)
    rec = mbid()
    mb.recording(rec, "Song", 240000, credit(("Sasha", songs.kept["Sasha"][1], ", "),
                                             ("Orbital", songs.kept["Orbital"][1])))
    track = songs.file("Sasha", rec=rec)
    songs.feature(track, "Guest", "tag")
    songs.feature(track, "Sasha")               # his own guest, whatever the answer says
    songs.derive(track)
    assert songs.credited(track) == {"Guest": "tag"}
    songs.cur.execute("SELECT count(*) AS n FROM mbws_queue WHERE kind = 'recording' AND mbid = %s", (rec,))
    assert songs.cur.fetchone()["n"] == 1
    for _ in range(4):
        drain()
        songs.settle()
    assert songs.credited(track) == {"Orbital": "mb"}


def test_a_slice_s_name_wakes_the_artist_whose_title_names_a_guest(songs):
    from desktop import mb_slice_client
    songs.knows("Sasha")
    songs.file("Sasha", "One (feat. Orbital)", copy="A")
    songs.file("Sasha", "Orbital", copy="B")
    songs.cur.execute("UPDATE artists SET last_mb_sync = now()")

    def woken() -> bool:
        songs.cur.execute("SELECT last_mb_sync IS NULL AS w FROM artists WHERE name = 'Sasha'")
        return songs.cur.fetchone()["w"]
    mb_slice_client._wake_naming(songs.conn, ["orbit"])
    assert not woken()
    songs.cur.execute("UPDATE media_files SET raw_track_name = 'One' WHERE raw_track_name LIKE 'One%'")
    mb_slice_client._wake_naming(songs.conn, ["orbital"])
    assert not woken()                                  # a title that is the name is no guest
    songs.cur.execute("UPDATE media_files SET raw_track_name = 'One (Feat. Orbital)' WHERE raw_track_name = 'One'")
    mb_slice_client._wake_naming(songs.conn, ["orbital"])
    assert woken()


# -- a tag's guest never leaves the node ---------------------------------------

def test_a_tag_s_guest_is_in_no_share_no_seed_and_on_no_file_less_track(songs):
    import database
    import seed_export
    import share
    from canon.occurrence import _key_parts
    songs.knows("Sasha", "Orbital")
    track = songs.file("Sasha", rec=songs.recording("Sasha", "Orbital"))
    assert songs.file("Sasha feat. Guest", copy="Two") == track
    songs.feature(track, "Minted")
    assert songs.credited(track) == {"Orbital": "mb", "Guest": "tag", "Minted": None}
    songs.cur.execute("SELECT id::text AS id FROM albums")
    albums = [r["id"] for r in songs.cur.fetchall()]
    ids = {n: str(artist_uuid(n)) for n in ("Sasha", "Orbital", "Guest", "Minted")}
    tracks, artists = seed_export.collect_ids(songs.conn, albums, copies=True)
    assert set(artists) == {ids["Sasha"], ids["Orbital"], ids["Minted"]}
    rows = dict(seed_export.structural_sections(songs.conn, albums, tracks, artists))["track_artists"]
    assert {r["artist_id"] for r in rows} == set(artists)
    assert all("source" not in r for r in rows)
    assert share.scope_albums(songs.conn, "artists", artists=["Guest"])[0] == []
    assert sorted(share.scope_albums(songs.conn, "artists", artists=["Orbital"])[0]) == sorted(albums)
    with database.SessionLocal() as db:
        assert sorted(n for _i, n in _key_parts(db, track)["featured"]) == ["Minted", "Orbital"]


def test_a_guest_has_no_key_of_his_own_on_the_dht(songs):
    """B-569: the announce tail and the rare search name first artists."""
    from desktop.p2p import sync_queries
    songs.knows("Sasha")
    track = songs.file("Sasha feat. Guest")
    sasha, guest = str(artist_uuid("Sasha")), str(artist_uuid("Guest"))
    assert sync_queries.get_rare_search_uuids(songs.conn) == [sasha]
    songs.cur.execute("INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds) "
                      "VALUES (%s, 'AQAA', 240) RETURNING id", (track,))
    songs.cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id) VALUES (%s, 120, %s)",
                      (track, songs.cur.fetchone()["id"]))
    tail = sync_queries.get_announce_tail_uuids(songs.conn, 10)
    assert sasha in tail and guest not in tail


# -- featured_credits_v1 -------------------------------------------------------

def test_the_step_credits_the_library_once_and_takes_off_what_nothing_bears_out(songs):
    import db_migrate
    songs.knows("Sasha", "Orbital", "Michael", "Levan", "Michael & Levan", "Gabor Szabo", "Yuki Resnick", "Slot Guest")
    bound = songs.file("Sasha", "Bound", songs.recording("Sasha", "Orbital", "Yuki Resnick"), copy="A")
    duo = songs.file("Michael & Levan", "Duo", copy="B")
    whole = songs.file("Gabor Szabo & Bobby Womack", "Whole", copy="C")
    slotted = songs.file("Sasha", "Slotted", copy="D")
    songs.slot(slotted, mbid(), "Sasha", "Slot Guest")
    songs.cur.execute("DELETE FROM track_artists WHERE role = 'featured'")
    songs.feature(bound, "Sasha")               # himself
    songs.feature(bound, "Yuki")                # MusicBrainz names her otherwise
    songs.feature(duo, "Levan")                 # a piece of MusicBrainz's whole
    songs.feature(whole, "Bobby Womack")        # in the tag's text alone
    songs.feature(whole, "A Stranger")          # nowhere
    songs.feature(slotted, "Slot Guest")
    st = db_migrate._featured_credits(songs.conn)
    assert st["written"] == 2 and st["let_go"] == 1
    assert Counter(st["old"]) == Counter({"spoken": 1, "contradicted": 1, "nobody": 1, "kept_slot": 1,
                                          "kept_text": 1})
    after = {t: songs.credited(t) for t in (bound, duo, whole, slotted)}
    assert after == {bound: {"Orbital": "mb", "Yuki Resnick": "mb"}, duo: {}, whole: {"Bobby Womack": None},
                     slotted: {"Slot Guest": None}}
    rows = songs.rows()
    st = db_migrate._featured_credits(songs.conn)
    assert (st["written"], st["let_go"]) == (0, 0)
    assert Counter(st["old"]) == Counter({"kept_slot": 1, "kept_text": 1})
    assert songs.rows() == rows
