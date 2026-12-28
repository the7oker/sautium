"""A file the catalogue holds is read again when its stat moves, in place,
and the folder — not the file — is the unit of album identity
(LIBRARY-WATCH-DESIGN §3.4, §6; the owner's answers §15.1).

Real FLAC files (ffmpeg, tags by mutagen) in a temporary music folder, on
the module's scratch database (test_scan_unreachable's fixtures). Before
this, a re-tag never reached the catalogue (the scan compared paths only), a
canon move of an album's first files sent the later ones to a second album
in the same folder, and a compilation's first file stayed an album of its
own."""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
FLAC = pytest.importorskip("mutagen.flac").FLAC

import library_root  # noqa: E402
import scanner  # noqa: E402
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from tests.test_album_titles_db import old_node  # noqa: E402,F401
from uuid_utils import album_uuid  # noqa: E402

pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode, reason="no ffmpeg")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("flac") / "tone.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-ar", "44100", "-sample_fmt", "s16", str(path)], check=True)
    f = FLAC(path)
    f.save(padding=lambda info: 8192)          # room for an edit in place
    return path


def _flac(template, path: Path, title, artist, album=None, albumartist=None, track=None,
          disc=None, genre=None, totals=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(template, path)
    _tag(path, title=title, artist=artist, album=album, albumartist=albumartist, tracknumber=track,
         discnumber=disc, genre=genre, tracktotal=totals)
    return path


def _tag(path: Path, keep_mtime=False, **tags):
    st = os.stat(path)
    f = FLAC(path)
    for k, v in tags.items():
        if v is None:
            f.pop(k, None)
        else:
            f[k] = str(v)
    f.save(padding=lambda info: info.padding)
    if keep_mtime:
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def _scan(**kw):
    return scanner.LibraryScanner().scan_and_import(**kw)


def _started() -> str:
    """The library's one folder, its row written as a start writes it."""
    library_root.apply()
    (folder,) = library_root.paths()
    return folder


def _rows(cur):
    cur.execute("""SELECT mf.id, mf.file_path, t.title, al.title, av.directory_path, al.id::text
                     FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                     JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id ORDER BY mf.file_path, mf.id""")
    return cur.fetchall()            # a cue image's rows share its path: the id orders them


def _albums(cur):
    cur.execute("SELECT count(DISTINCT av.album_id), count(*) FROM album_variants av "
                "WHERE EXISTS (SELECT 1 FROM media_files mf WHERE mf.album_variant_id = av.id)")
    return cur.fetchone()


def _clean(cur):
    for table in ("listening_sessions", "listening_history", "album_genres", "album_artists",
                  "track_artists", "artists", "genres"):
        cur.execute(f"DELETE FROM {table}")


def test_a_retag_with_its_mtime_kept_is_read_again_and_its_track_follows(cur, library, template):
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "Sunrse", "Aurora", "LP")
    assert _scan()["added"] == 1
    (mf, _p, title, *_r), = _rows(cur)
    cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed) "
                "SELECT track_id, id, now(), true FROM media_files")
    size = os.path.getsize(f)
    _tag(f, keep_mtime=True, title="Sunrise")       # the editor keeps the mtime
    assert os.path.getsize(f) == size               # in the padding: only the ctime moved

    stats = _scan()
    assert (stats["added"], stats["reread"]) == (0, 1)
    (mf2, _p, title2, *_r), = _rows(cur)
    assert (mf2, title2) == (mf, "Sunrise")         # the same row, the track renamed
    cur.execute("SELECT t.title FROM listening_history lh JOIN tracks t ON t.id = lh.track_id")
    assert cur.fetchall() == [("Sunrise",)]
    assert _scan()["reread"] == 0                   # read once



def test_a_rescan_reads_what_it_holds_of_the_walk_a_part_at_a_time(cur, library, template, monkeypatch):
    """What the catalogue holds of the walked files is read db_pool.ID_BATCH
    paths a statement (PostgreSQL plans an array element by element,
    MEM-BOUND-1), and so are the away copies it sees again, the rows of the
    files it reads again, their folders' rows and those rows' albums: one a
    part, the files whose stat moved are read again, the others are skipped
    and the copies are back, as one read of the whole walk finds them."""
    import db_pool
    from tests.test_hqp_library import _Arrays
    _clean(cur)
    files = [_flac(template, library / "A" / f"LP{i}" / f"0{n}.flac", f"T{i}{n}", "Aurora", f"LP{i}", track=n)
             for i in (1, 2, 3) for n in (1, 2)]
    assert _scan()["added"] == 6
    held = [r[1] for r in _rows(cur)]
    dirs = [os.path.dirname(p) for p in held]
    cur.execute("SELECT id FROM media_files")
    ids = [r[0] for r in cur.fetchall()]
    real = scanner.db_query
    found = []
    for batch, retagged in ((1, files[0:4:2]), (10 ** 9, files[2:6:2])):
        monkeypatch.setattr(db_pool, "ID_BATCH", batch)
        for f in retagged:
            _tag(f, keep_mtime=True, title=f"{f.parent.name} again")
        cur.execute("UPDATE album_variants SET absent_since = now()")      # the walk sees them again
        folders = []

        def query(sql, params=None):
            if isinstance(params, dict) and isinstance(params.get("d"), list):
                folders.append(len(set(params["d"]) & set(dirs)))
            return real(sql, params)
        monkeypatch.setattr(scanner, "db_query", query)
        with _Arrays() as sent:
            stats = _scan()
        found.append((stats["added"], stats["reread"], stats["skipped"], stats["back"],
                      sent.most(held, where="WITH w(path"), sent.most(held, where="absent_since IS NOT NULL"),
                      sent.most(held, where="v_title"), max(folders),
                      sent.most(ids, where="mf.disc_number, av.raw_title")))
    assert found == [(0, 2, 4, 3, 1, 1, 1, 1, 1), (0, 2, 4, 3, 6, 6, 2, 2, 2)]
    assert sorted(r[2] for r in _rows(cur)) == ["LP1 again", "LP2 again", "LP3 again", "T12", "T22", "T32"]

def test_a_file_of_two_copies_retagged_alone_moves_alone(cur, library, template):
    _clean(cur)
    _flac(template, library / "A" / "LP" / "01.flac", "Song", "Aurora", "LP")
    b = _flac(template, library / "A" / "Best Of" / "07.flac", "Song", "Aurora", "Best Of")
    _scan()
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed) "
                "SELECT DISTINCT track_id, now(), true FROM media_files")
    _tag(b, title="Song (Live)")
    _scan()
    titles = sorted(r[2] for r in _rows(cur))
    assert titles == ["Song", "Song (Live)"]
    cur.execute("SELECT t.title FROM listening_history lh JOIN tracks t ON t.id = lh.track_id")
    assert cur.fetchall() == [("Song",)]            # a listen is of the track, which keeps it


def test_an_album_retitled_in_all_its_files_renames_the_album(cur, library, template):
    _clean(cur)
    files = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "Albm",
                   track=i, genre="Rock") for i in (1, 2, 3)]
    _scan()
    old = _rows(cur)[0][5]
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id) VALUES ('album', %s)", (old,))
    for f in files:
        _tag(f, album="Album", genre="Jazz")
    stats = _scan()
    assert stats["reread"] == 3
    rows = _rows(cur)
    assert {r[3] for r in rows} == {"Album"} and _albums(cur) == (1, 1)
    new = rows[0][5]
    assert new == str(album_uuid("Album", "Aurora"))
    cur.execute("SELECT origin_album_id::text FROM listening_sessions")
    assert cur.fetchall() == [(new,)]
    cur.execute("""SELECT g.name, ag.count FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                    WHERE ag.album_id = %s AND ag.source = 'filetag'""", (new,))
    assert cur.fetchall() == [("Jazz", 3)]


@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_a_compilation_copied_file_by_file_ends_as_one_album(cur, library, template, order):
    _clean(cur)
    names = [(1, "Aurora"), (2, "Björk"), (3, "Caribou")]
    if order == "reverse":
        names.reverse()
    for i, artist in names:                         # no album artist: the folder decides
        _flac(template, library / "Mixes" / "Summer" / f"{i:02d}.flac", f"T{i}", artist, "Summer",
              track=i)
        _scan()
    rows = _rows(cur)
    assert len(rows) == 3 and _albums(cur) == (1, 1)
    assert rows[0][5] == str(album_uuid("Summer", "Various Artists"))


def _canon_rename(cur, album_id, title, artist="Aurora"):
    """What an edition rename of the canon does: the album re-keyed, its
    copies' scan-time title kept."""
    from canon.identity import _update_album_uuid
    import database
    new = str(album_uuid(title, artist))
    with database.get_db_context() as db:
        _update_album_uuid(db, album_id, new)
        db.execute(scanner.text("UPDATE albums SET title = :t WHERE id = :a"), {"t": title, "a": new})
        db.commit()
    return new


def test_files_after_a_canon_move_join_the_moved_album(cur, library, template):
    _clean(cur)
    d = library / "A" / "X (Remastered)"
    for i in (1, 2, 3):
        _flac(template, d / f"{i:02d}.flac", f"T{i}", "Aurora", "X (Remastered)", track=i)
    _scan()
    moved = _canon_rename(cur, _rows(cur)[0][5], "X")
    for i in (4, 5):
        _flac(template, d / f"{i:02d}.flac", f"T{i}", "Aurora", "X (Remastered)", track=i)
    _scan()
    assert {r[5] for r in _rows(cur)} == {moved} and _albums(cur) == (1, 1)


@pytest.mark.parametrize("titles", [("X", "X"), ("X (Disc 1)", "X (Disc 2)")])
def test_a_disc_folder_arriving_later_joins_its_sibling_s_album(cur, library, template, titles):
    _clean(cur)
    for i in (1, 2):
        _flac(template, library / "A" / "X" / "CD1" / f"{i:02d}.flac", f"A{i}", "Aurora", titles[0],
              track=i, disc=1)
    _scan()
    moved = _canon_rename(cur, _rows(cur)[0][5], "X [Deluxe]")
    for i in (1, 2):
        _flac(template, library / "A" / "X" / "CD2" / f"{i:02d}.flac", f"B{i}", "Aurora", titles[1],
              track=i, disc=2)
    _scan()
    rows = _rows(cur)
    assert {r[5] for r in rows} == {moved}
    assert _albums(cur) == (1, 2)                   # one album, a copy per disc folder


def test_two_full_copies_side_by_side_are_not_taken_for_discs(cur, library, template):
    """Sibling folders join only as discs: two copies of a disc 1 are two
    copies, each by its own key."""
    _clean(cur)
    _flac(template, library / "A" / "X (FLAC)" / "01.flac", "A1", "Aurora", "X", track=1, disc=1)
    _scan()
    moved = _canon_rename(cur, _rows(cur)[0][5], "X [Deluxe]")
    _flac(template, library / "A" / "X (MP3)" / "01.flac", "A1", "Aurora", "X", track=1, disc=1)
    _scan()
    assert {r[5] for r in _rows(cur)} == {moved, str(album_uuid("X", "Aurora"))}


def test_arrival_is_the_file_s_birth_here_never_its_mtime(cur, library, template):
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "T1", "Aurora", "LP")
    os.utime(f, ns=(1_400_000_000 * 10**9, 1_400_000_000 * 10**9))   # a copy keeps its source's mtime
    _scan()
    cur.execute("SELECT arrived_at > now() - interval '1 hour', file_modified_at < '2015-01-01' "
                "FROM media_files")
    assert cur.fetchone() == (True, True)
    cur.execute("SELECT arrived_at > now() - interval '1 hour' FROM album_variants")
    assert cur.fetchone() == (True,)


def test_a_read_again_clears_a_refused_decode(cur, library, template):
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "T1", "Aurora", "LP")
    _scan()
    cur.execute("UPDATE media_files SET unread = 'short', unread_rev = 1")
    _scan()
    cur.execute("SELECT unread FROM media_files")
    assert cur.fetchone() == ("short",)             # unchanged: not read, still refused
    _tag(f, comment="the copy finished")
    _scan()
    cur.execute("SELECT unread, unread_rev FROM media_files")
    assert cur.fetchone() == (None, None)


def test_a_cue_sheet_edited_with_the_image_untouched_is_read_again(cur, library, template):
    _clean(cur)
    d = library / "A" / "Live"
    img = _flac(template, d / "image.flac", "image", "Aurora", "Live")
    sheet = d / "image.cue"

    def write(title):
        sheet.write_text(f'PERFORMER "Aurora"\nTITLE "Live"\nFILE "image.flac" WAVE\n'
                         f'  TRACK 01 AUDIO\n    TITLE "{title}"\n    INDEX 01 00:00:00\n'
                         f'  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 00:01:00\n')
    write("Opne")
    _scan()
    ids = [r[0] for r in _rows(cur)]
    write("Open")
    stats = _scan()
    assert stats["reread"] == 2
    rows = _rows(cur)
    assert [r[0] for r in rows] == ids and sorted(r[2] for r in rows) == ["Open", "Two"]
    assert img.exists()


def test_a_copy_from_before_its_group_was_kept_is_filled_not_moved(cur, library, template):
    """A copy scanned before raw_title existed (2026-09-28), its album since
    re-keyed by the canon: its group is backfilled, and its first re-read by
    this release moves nothing back to the raw key (review round 1, H1)."""
    _clean(cur)
    for i in (1, 2):
        _flac(template, library / "A" / "X (Remastered)" / f"{i:02d}.flac", f"T{i}", "Aurora",
              "X (Remastered)", track=i)
    _scan()
    moved = _canon_rename(cur, _rows(cur)[0][5], "X")
    cur.execute("UPDATE album_variants SET raw_title = NULL, raw_artist = NULL")
    cur.execute("UPDATE media_files SET stat_mtime_ns = NULL")     # read before this release
    assert scanner.backfill_variant_groups(cur) == 1
    cur.execute("SELECT raw_title, raw_artist FROM album_variants")
    assert cur.fetchone() == ("X (Remastered)", "Aurora")
    cur.execute("UPDATE album_variants SET raw_title = NULL")       # and were it left unfilled
    _scan()
    assert {r[5] for r in _rows(cur)} == {moved} and _albums(cur) == (1, 1)


def test_a_deluxe_edition_beside_the_album_is_not_taken_for_its_disc(cur, library, template):
    _clean(cur)
    _flac(template, library / "A" / "Album" / "01.flac", "A1", "Aurora", "Album", track=1, disc=1)
    _scan()
    moved = _canon_rename(cur, _rows(cur)[0][5], "Album [2009]")
    for d in (1, 2):
        _flac(template, library / "A" / "Album (Deluxe Edition)" / f"{d}-01.flac", f"D{d}", "Aurora",
              "Album (Deluxe Edition)", track=1, disc=d)
    _scan()
    albums = {r[4].rsplit("/", 1)[-1]: r[5] for r in _rows(cur)}
    assert albums["Album"] == moved and albums["Album (Deluxe Edition)"] != moved


def test_a_compilation_copied_file_by_file_keeps_no_first_artist_credit(cur, library, template):
    _clean(cur)
    for i, artist in ((1, "Aurora"), (2, "Björk"), (3, "Caribou")):
        _flac(template, library / "Mixes" / "Summer" / f"{i:02d}.flac", f"T{i}", artist, "Summer",
              track=i)
        _scan()
    cur.execute("""SELECT ar.name FROM album_artists aa JOIN artists ar ON ar.id = aa.artist_id
                    WHERE aa.album_id = %s AND aa.role = 'primary'""",
                (str(album_uuid("Summer", "Various Artists")),))
    assert cur.fetchall() == [("Various Artists",)]


def test_a_read_again_drops_what_was_registered_of_the_file_mid_copy(cur, library, template):
    """A source the passes registered while the file was being copied (its
    print of the part there) holds no record once the decode was refused:
    the file's re-read, its stat moved, drops it (review round 1, M6)."""
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "T1", "Aurora", "LP")
    _scan()
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                 media_file_id, is_lossless, bit_depth)
                   SELECT track_id, 'AQAAA', 3, false, id, true, 16 FROM media_files""")
    _tag(f, comment="the copy finished")
    _scan()
    cur.execute("SELECT count(*) FROM analysis_sources")
    assert cur.fetchone() == (0,)


def test_a_retitled_copy_takes_the_analysis_of_its_material(cur, library, template):
    """The file moves to its new track first, with the analysis made of it;
    only then is the source unlinked for the changed bytes, on the track it
    is now on (review round 2, H-A)."""
    _clean(cur)
    _flac(template, library / "A" / "LP" / "01.flac", "Song", "Aurora", "LP")
    b = _flac(template, library / "A" / "Best Of" / "07.flac", "Song", "Aurora", "Best Of")
    _scan()
    cur.execute("""WITH s AS (
                     INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                   media_file_id, is_lossless, bit_depth)
                     SELECT track_id, 'AQAAA', 3, false, id, true, 16 FROM media_files
                      WHERE file_path LIKE %s RETURNING id, track_id)
                   INSERT INTO audio_features (track_id, analysis_source_id) SELECT track_id, id FROM s""",
                ("%Best Of%",))
    _tag(b, title="Song (Live)")
    _scan()
    cur.execute("""SELECT t.title, s.media_file_id IS NULL FROM analysis_sources s
                     JOIN tracks t ON t.id = s.track_id""")
    assert cur.fetchall() == [("Song (Live)", True)]
    cur.execute("SELECT t.title FROM audio_features af JOIN tracks t ON t.id = af.track_id")
    assert cur.fetchall() == [("Song (Live)",)]


def test_a_change_of_ctime_alone_keeps_the_analysis_linked(cur, library, template):
    """A chmod, a hard-link backup, an archive bit: the file is read again,
    its bytes are the same — its sources stay, and the canon has nothing new
    to read (review round 2, M-B)."""
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "T1", "Aurora", "LP")
    _scan()
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                 media_file_id, is_lossless, bit_depth)
                   SELECT track_id, 'AQAAA', 3, false, id, true, 16 FROM media_files""")
    cur.execute("UPDATE media_files SET content_at = '2026-01-01'")
    os.chmod(f, 0o600)
    assert _scan()["reread"] == 1
    cur.execute("SELECT count(*) FROM analysis_sources WHERE media_file_id IS NOT NULL")
    assert cur.fetchone() == (1,)
    cur.execute("SELECT content_at::date::text FROM media_files")
    assert cur.fetchone() == ("2026-01-01",)
    _tag(f, tracknumber=5)
    _scan()
    cur.execute("SELECT content_at > '2026-01-02' FROM media_files")
    assert cur.fetchone() == (True,)


def test_a_copy_moved_onto_a_track_with_its_own_analysis_leaves_its_old_link(cur, library, template):
    """The track the tags now name holds its own analysis, so the file's
    stays with the old track — unlinked from a file no longer its own, and
    relinked by its print (review round 3, outside the diff)."""
    _clean(cur)
    _flac(template, library / "A" / "LP" / "01.flac", "Song", "Aurora", "LP")
    b = _flac(template, library / "A" / "Best Of" / "07.flac", "Song", "Aurora", "Best Of")
    _flac(template, library / "A" / "Live" / "01.flac", "Song (Live)", "Aurora", "Live")
    _scan()
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                 media_file_id, is_lossless, bit_depth)
                   SELECT track_id, 'AQAAA', 3, false, id, true, 16 FROM media_files
                    WHERE file_path LIKE '%%/Best Of/%%' OR file_path LIKE '%%/Live/%%'""")
    _tag(b, keep_mtime=True, title="Song (Live)")
    _scan()
    cur.execute("""SELECT t.title, s.media_file_id IS NULL FROM analysis_sources s
                     JOIN tracks t ON t.id = s.track_id ORDER BY 1""")
    assert cur.fetchall() == [("Song", True), ("Song (Live)", False)]


def test_a_rip_replaced_in_place_with_the_same_tags_is_read_again_by_the_canon(cur, library, template):
    """Other bytes under the same tags (another rip, another length): the
    canon matches recordings by length, so the watermark moves (review
    round 3)."""
    _clean(cur)
    f = _flac(template, library / "A" / "LP" / "01.flac", "T1", "Aurora", "LP")
    _scan()
    cur.execute("UPDATE media_files SET content_at = '2026-01-01'")
    st = os.stat(f)
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert _scan()["reread"] == 1
    cur.execute("SELECT content_at > '2026-01-02' FROM media_files")
    assert cur.fetchone() == (True,)


def test_a_sheet_that_goes_takes_its_slices_tracks_with_it(cur, library, template):
    """The CUE supersede removes the slices' rows and the tracks nothing else
    holds: no album is left holding them with no file, and the whole image
    takes the album's first position alone (PI-NODE-2D item 5)."""
    _clean(cur)
    d = library / "A" / "Live"
    _flac(template, d / "image.flac", "Live (whole)", "Aurora", "Live", track=1)
    sheet = d / "image.cue"
    sheet.write_text('PERFORMER "Aurora"\nTITLE "Live"\nFILE "image.flac" WAVE\n'
                     '  TRACK 01 AUDIO\n    TITLE "Open"\n    INDEX 01 00:00:00\n'
                     '  TRACK 02 AUDIO\n    TITLE "Two"\n    PERFORMER "Aurora feat. Guest"\n    INDEX 01 00:01:00\n')
    _scan()
    cur.execute("SELECT title FROM tracks ORDER BY 1")
    assert cur.fetchall() == [("Open",), ("Two",)]

    # a listen keeps a slice's track, not the guest its file alone named
    cur.execute("SELECT id FROM tracks WHERE title = 'Two'")
    two = cur.fetchone()[0]
    cur.execute("INSERT INTO listening_history (track_id, started_at) VALUES (%s, now())", (two,))
    cur.execute("SELECT count(*) FROM track_artists WHERE track_id = %s AND source = 'tag'", (two,))
    assert cur.fetchone() == (1,)

    sheet.unlink()
    assert _scan()["superseded"] == 2
    cur.execute("SELECT title FROM tracks ORDER BY 1")
    assert cur.fetchall() == [("Live (whole)",), ("Two",)]
    cur.execute("SELECT count(*) FROM track_artists WHERE track_id = %s AND role = 'featured'", (two,))
    assert cur.fetchone() == (0,)
    cur.execute("SELECT count(*) FROM album_tracks")
    assert cur.fetchone() == (0,)


def _album_rows(cur):
    """Each album: its title, its copies, the positions of the tracklist it holds."""
    cur.execute("""SELECT al.title, (SELECT count(*) FROM album_variants av WHERE av.album_id = al.id),
                          ARRAY(SELECT at.position FROM album_tracks at WHERE at.album_id = al.id
                                 ORDER BY at.position)
                     FROM albums al ORDER BY 1""")
    return cur.fetchall()


def _mint(cur, numbers=None):
    """MusicBrainz's tracklist of the copy's album, a slot per file (numbered
    below `numbers` when given), and its release group, as the mint writes them."""
    cur.execute("""INSERT INTO album_tracks (album_id, track_id, disc, position)
                   SELECT av.album_id, mf.track_id, 1, mf.track_number
                     FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE %(n)s::int IS NULL OR mf.track_number < %(n)s""", {"n": numbers})
    cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified' "
                "WHERE id IN (SELECT album_id FROM album_tracks)")


def test_a_copy_retagged_out_of_an_album_musicbrainz_wrote_leaves_its_tracklist(cur, library, template):
    """The album MusicBrainz wrote a tracklist for stays as the phantom it
    was; the copy moves to the album its tags name."""
    _clean(cur)
    files = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP", track=i)
             for i in (1, 2, 3)]
    _scan()
    _mint(cur, numbers=3)
    assert _album_rows(cur) == [("LP", 1, [1, 2])]
    for f in files:
        _tag(f, album="LP (fixed)")
    _scan()
    assert _album_rows(cur) == [("LP", 0, [1, 2]), ("LP (fixed)", 1, [])]


def test_a_copy_retagged_onto_a_listed_album_is_of_its_record(cur, library, template):
    """The canon's word on the copy, a group with no tracklist yet, was on the
    tags it had: the album its new ones name keeps its own record."""
    _clean(cur)
    files = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP", track=i) for i in (1, 2)]
    _scan()
    cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified'")
    listed, group = str(album_uuid("Listed", "Aurora")), str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title, musicbrainz_id, release_year) VALUES (%s, 'Listed', %s, 1973)", (listed, group))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists", (listed,))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position) "
                "SELECT %s, track_id, 1, track_number + 4 FROM media_files", (listed,))
    for f in files:
        _tag(f, album="Listed")
    _scan()
    assert _album_rows(cur) == [("Listed", 1, [5, 6])]
    cur.execute("SELECT al.musicbrainz_id::text, al.release_year, ar.name FROM albums al "
                "JOIN album_artists aa ON aa.album_id = al.id JOIN artists ar ON ar.id = aa.artist_id")
    assert cur.fetchall() == [(group, 1973, "Aurora")]


def test_a_reread_and_a_retag_leave_a_copy_where_it_entered(cur, library, template):
    """A copy enters the library once, at the scan round that made its row
    (album_variants.entered_at): a file read again in place and an album
    re-tagged whole do not make it new on "New in my collection"."""
    from routers import home
    _clean(cur)
    first = [_flac(template, library / "A" / "First" / f"{i:02d}.flac", f"F{i}", "Aurora", "First", track=i)
             for i in (1, 2)]
    _scan()
    _flac(template, library / "A" / "Second" / "01.flac", "S1", "Aurora", "Second", track=1)
    _scan()

    def shelf():
        return [a["title"] for a in home.get_new_in_library(
            limit=20, before=None, before_arrived=None, before_id=None)["albums"]]

    def entered():
        cur.execute("SELECT id, entered_at FROM album_variants ORDER BY id")
        return cur.fetchall()
    assert shelf() == ["Second", "First"]
    at = entered()
    assert at[0][1] < at[1][1]                      # two scans, two rounds

    _tag(first[0], title="F1 (fixed)")
    assert _scan()["reread"] == 1
    assert (shelf(), entered()) == (["Second", "First"], at)
    for f in first:
        _tag(f, album="First (fixed)")
    _scan()
    assert (shelf(), entered()) == (["Second", "First (fixed)"], at)


def _pick(cur, title):
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, 1 FROM albums WHERE title = %s",
                (title,))


def _picked(cur):
    cur.execute("SELECT al.title FROM seed_picks sp JOIN albums al ON al.id = sp.album_id")
    return [r[0] for r in cur.fetchall()]


def test_a_picks_album_stays_behind_its_retagged_copy(cur, library, template):
    """An album the seed picked is not nothing apart from its copy: its
    tracklist, MusicBrainz's written whole, is the seed's to export.
    Re-tagged whole, the copy moves and the album stays with its slots and
    its pick (PI-NODE-2D, review round 1 B2)."""
    _clean(cur)
    files = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP", track=i)
             for i in (1, 2)]
    _scan()
    _mint(cur)
    _pick(cur, "LP")
    for f in files:
        _tag(f, album="LP (fixed)")
    _scan()
    assert _album_rows(cur) == [("LP", 0, [1, 2]), ("LP (fixed)", 1, [])]
    assert _picked(cur) == ["LP"]


@pytest.mark.parametrize("picked", [True, False], ids=["picked", "not-picked"])
def test_a_folder_retagged_into_two_albums_leaves_only_a_pick_behind(cur, library, template, picked):
    """The files of one album re-tagged as two: each half moves to its own
    album. The album they left, held by nothing, goes — unless the seed
    picked it."""
    _clean(cur)
    files = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP", track=i)
             for i in (1, 2, 3, 4)]
    _scan()
    if picked:
        _pick(cur, "LP")
    for n, f in enumerate(files):
        _tag(f, album="North" if n < 2 else "South", tracknumber=n % 2 + 1)
    _scan()
    halves = [("North", 1, []), ("South", 1, [])]
    assert _album_rows(cur) == ([("LP", 0, [])] if picked else []) + halves
    assert _picked(cur) == (["LP"] if picked else [])


@pytest.mark.parametrize("held_by", ["mb", "pick"])
def test_a_superseded_copy_leaves_an_album_its_tracklist_holds(cur, library, template, held_by):
    """The CUE supersede's album delete asked only for copies: an album
    MusicBrainz wrote a tracklist for went with its slots when a sheet's
    removal emptied its copy, and so would a pick. It asks for slots and
    picks as every other album delete does."""
    _clean(cur)
    d = library / "A" / "Live"
    _flac(template, d / "image.flac", "The Whole Set", "Aurora", "Live (image)", track=1)
    sheet = d / "image.cue"
    sheet.write_text('PERFORMER "Aurora"\nTITLE "Live"\nFILE "image.flac" WAVE\n'
                     '  TRACK 01 AUDIO\n    TITLE "Open"\n    INDEX 01 00:00:00\n'
                     '  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 00:01:00\n')
    _scan()
    if held_by == "mb":
        _mint(cur)
    else:
        _pick(cur, "Live")
    slots = [1, 2] if held_by == "mb" else []
    assert _album_rows(cur) == [("Live", 1, slots)]

    sheet.unlink()
    assert _scan()["superseded"] == 2
    assert _album_rows(cur) == [("Live", 0, slots), ("Live (image)", 1, [])]
    cur.execute("SELECT title FROM tracks ORDER BY 1")
    assert cur.fetchall() == ([("Open",), ("The Whole Set",), ("Two",)] if held_by == "mb"
                              else [("The Whole Set",)])
    assert _picked(cur) == (["Live"] if held_by == "pick" else [])


def test_a_scan_hands_in_the_pictures_and_opens_no_music_again(cur, library, template, monkeypatch):
    """PHOTO-FREE-2: the walk that looks for music meets the pictures too, by
    their stored paths; a library already scanned gives them at its next scan
    with no audio file read, and a folder scanned alone for a picture that
    went (the folder watch's word) takes it off the list."""
    import folder_pictures
    from database import get_db_context
    _clean(cur)
    cur.execute("DELETE FROM library_pictures")
    folder = _started()
    _flac(template, library / "Sade" / "Promise" / "01.flac", "Maureen", "Sade", "Promise")
    assert _scan()["added"] == 1
    assert not scanner.reread_due(folder)          # its pictures are handed in, though it has none
    photo = library / "Sade" / "Sade.jpg"
    photo.write_bytes(b"any bytes: no scan opens it")
    sleeve = library / "Sade" / "Promise" / "cover.jpg"
    sleeve.write_bytes(b"a sleeve by its name")
    monkeypatch.setattr(scanner.LibraryScanner, "extract_metadata",
                        lambda path: pytest.fail(f"{path} was read again"))
    assert _scan()["skipped"] == 1

    def listed():
        cur.execute("SELECT path, bytes FROM library_pictures ORDER BY path DESC")
        return cur.fetchall()
    from config import settings
    stored = settings.translate_to_host_path(str(photo))
    beside = (settings.translate_to_host_path(str(sleeve)), sleeve.stat().st_size)
    assert listed() == [(stored, photo.stat().st_size), beside]
    with get_db_context() as db:
        folder_pictures.settle(db)
    cur.execute("SELECT a.name, p.path FROM artist_photos p JOIN artists a ON a.id = p.artist_id")
    assert cur.fetchall() == [("Sade", stored)]
    photo.unlink()
    _scan(scopes=[(settings.translate_to_host_path(str(library / "Sade")), False)])
    assert listed() == [beside]


def _shelf(cur):
    """{album: (its rating, its files' track numbers)}"""
    cur.execute("""SELECT al.title, al.user_rating::float, array_agg(mf.track_number ORDER BY mf.file_path)
                     FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
                     JOIN albums al ON al.id = av.album_id GROUP BY al.id ORDER BY 1""")
    return {title: (rating, numbers) for title, rating, numbers in cur.fetchall()}


def test_a_copy_that_leaves_for_two_albums_takes_its_album_along_with_the_larger(cur, library, template):
    """Every file of a rated folder album re-tagged into two albums: the card
    he rated becomes the larger one, and its history card still opens an album
    (until KEY-SCRIPT-2 the album went, its rating with it)."""
    _clean(cur)
    names = ("Anna", "Boris", "Vera", "Gnat", "Dana")
    files = [_flac(template, library / "Mix" / f"{n}.flac", f"T{n}", a, "Mix", albumartist="Various Artists", track=n)
             for n, a in enumerate(names, 1)]
    _scan()
    cur.execute("UPDATE albums SET user_rating = 5")
    cur.execute("""INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                   SELECT 'album', title, id, now() FROM albums""")
    for n, f in enumerate(files, 1):
        album, track = ("Winter", n) if n < 3 else ("Summer", n - 2)
        _tag(f, album=album, tracknumber=track)
    _scan()
    assert _shelf(cur) == {"Summer": (5.0, [1, 2, 3]), "Winter": (None, [1, 2])}
    cur.execute("SELECT al.title FROM listening_sessions s JOIN albums al ON al.id = s.origin_album_id")
    assert cur.fetchall() == [("Summer",)]


def test_two_samplers_the_key_of_before_made_one_are_read_again(cur, library, template, old_node):
    """Two samplers in one folder were one album named after the folder, their
    files numbered 1..5 (KEY-SCRIPT-2, B-547): the files' own numbers are in
    their tags alone, so the step marks them and the next walk parts them."""
    from canon import album_titles
    _clean(cur)
    for album, names in (("Зимова збірка", ("Анна", "Борис")), ("Літня збірка", ("Гнат", "Дана", "Ерік"))):
        for n, a in enumerate(names, 1):
            _flac(template, library / "Збірки" / f"{album} {n}.flac", f"Пісня {a}", a, album,
                  albumartist="Various Artists", track=n)
    folder = _started()
    with old_node():
        _scan()
    assert _shelf(cur) == {"Збірки": (None, [1, 2, 3, 4, 5])}
    cur.execute("UPDATE albums SET user_rating = 5")
    assert not scanner.reread_due(folder)
    st = album_titles.run()
    assert (st["files"], st["reread"]) == (0, 5) and scanner.reread_due(folder)
    assert album_titles.run()["reread"] == 5            # until the walk, and it moves nothing
    assert _scan()["reread"] == 5
    assert _shelf(cur) == {"Зимова збірка": (None, [1, 2]), "Літня збірка": (5.0, [1, 2, 3])}
    assert album_titles.run()["reread"] == 0 and not scanner.reread_due(folder)
