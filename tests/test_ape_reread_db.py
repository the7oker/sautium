"""The files an APEv2 names are read again, once, at the update, and no other
file is (scanner._READ_BY_OLDER, TAGS_READ_REV 4, SCAN-MORE-1, B-587): what
their numbers and dates then move, and what stays where the owner put it."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

import mutagen  # noqa: E402
from mutagen.id3 import ID3, TALB, TIT2, TPE1, TRCK  # noqa: E402

import folder_pictures  # noqa: E402
import library_root  # noqa: E402
import scanner  # noqa: E402
from database import get_db_context  # noqa: E402
from tests.test_dlna_backend import dsf_bytes  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _scan, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from tests.test_tag_names_db import _mp3, ape_bytes, ape_tagged, tta_bytes  # noqa: E402
from tests.test_wavpack import AUDIO  # noqa: E402
from uuid_utils import track_uuid  # noqa: E402

WV = (AUDIO / "stereo.wv").read_bytes()


def _wv(path: Path, title, artist="Aurora", album="LP", **tags) -> Path:
    return ape_tagged(path, WV, {"Title": title, "Artist": artist, "Album": album,
                                 **{k.capitalize().replace("_", " "): v for k, v in tags.items()}})


def _as_the_reader_before():
    """A scan by the reader of 0.3.20: an APEv2 asked for the Vorbis names."""
    with pytest.MonkeyPatch.context() as old:
        old.setattr(scanner, "TAG_NAMES", {k: v._replace(ape=v.vorbis) for k, v in scanner.TAG_NAMES.items()})
        old.setattr(scanner, "_APE_BESIDE_ID3", frozenset())
        old.setattr(scanner, "TAGS_READ_REV", 3)
        return _scan()


@pytest.fixture
def opened(monkeypatch):
    names = []
    read = scanner.LibraryScanner.extract_metadata
    monkeypatch.setattr(scanner.LibraryScanner, "extract_metadata",
                        staticmethod(lambda path: names.append(path.name) or read(path)))
    return names


def _one_of_each(folder: Path, template: Path) -> None:
    def made(name, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(template), "-metadata", "title=One", "-metadata",
                        "artist=Aurora", "-metadata", "album=LP", "-metadata", "track=1", *args, str(folder / name)],
                       check=True)
    _flac(template, folder / "a.flac", "One", "Aurora", "LP")                   # no number: nor has it another place
    made("b.m4a", "-c:a", "alac")
    made("c.aiff", "-write_id3v2", "1")
    made("d.ogg", "-c:a", "libopus")
    made("e.wav")
    (folder / "f.dsf").write_bytes(dsf_bytes(0.5))
    named = {TIT2: "One", TPE1: "Aurora", TALB: "LP"}
    for name in ("e.wav", "f.dsf"):
        f = mutagen.File(folder / name)
        if f.tags is None:
            f.add_tags()
        for frame, text in named.items():
            f.tags.add(frame(encoding=3, text=[text]))
        f.save()
    _mp3(folder / "g.mp3", {**named, TRCK: "7"}, {})
    _mp3(folder / "h.mp3", named, {})
    _mp3(folder / "i.mp3", named, {"Track": "9"})
    ape_tagged(folder / "j.ape", ape_bytes(), {"Title": "One", "Artist": "Aurora", "Album": "LP"})
    _wv(folder / "k.wv", "One", track="11")
    ape_tagged(folder / "l.tta", tta_bytes(), {"Track": "12"})
    t = ID3()
    for frame, text in named.items():
        t.add(frame(encoding=3, text=[text]))
    t.save(folder / "l.tta")


def test_only_a_file_an_apev2_may_name_is_opened_again_and_once(cur, library, template, opened):
    _clean(cur)
    _one_of_each(library / "LP", template)
    assert _as_the_reader_before()["added"] == 12
    cur.execute("SELECT DISTINCT tags_read_rev FROM media_files")
    assert cur.fetchall() == [(3,)]
    opened.clear()
    assert _scan()["reread"] == 5
    assert sorted(opened) == ["h.mp3", "i.mp3", "j.ape", "k.wv", "l.tta"]
    cur.execute("SELECT split_part(file_path, '/LP/', 2), track_number FROM media_files WHERE tags_read_rev = 4 ORDER BY 1")
    assert cur.fetchall() == [("h.mp3", None), ("i.mp3", 9), ("j.ape", None), ("k.wv", 11), ("l.tta", 12)]
    opened.clear()                                  # h.mp3 and j.ape have no number still: read, and done with
    assert _scan()["reread"] == 0 and opened == []

    cur.execute("UPDATE media_files SET tags_read_rev = 2")         # a node of before rev 3, a row the canon wants read
    assert _scan()["reread"] == 12
    opened.clear()
    assert _scan()["reread"] == 0 and opened == []


def test_a_node_no_event_reaches_walks_its_library_only_for_such_files(cur, library, template):
    """Docker Desktop's bind: the start queues a whole walk while reread_due() says so (library_watch)."""
    _clean(cur)
    cur.execute("DELETE FROM library_left_out")
    library_root.apply()                            # the folder's row, as a start writes it
    (folder,) = library_root.paths()

    def due():
        return scanner.reread_due(folder)
    assert due()                                    # no walk has read this library yet
    _flac(template, library / "LP" / "a.flac", "One", "Aurora", "LP")
    _as_the_reader_before()
    cur.execute("SELECT tags_read_rev, pictures_seen_rev FROM library_folders")
    assert cur.fetchone() == (3, folder_pictures.SEEN_REV) and not due()
    cur.execute("INSERT INTO library_left_out VALUES ('/f', 'a.tta', 'no_title', now())")
    assert not due()                                # no folder of the library's holds it
    cur.execute("UPDATE library_left_out SET folder = %s", (f"{folder}/LP",))
    assert due()                                    # it may be named by what this reader takes
    _scan()                                         # the walk it owes finds nothing to read, and is the last
    cur.execute("SELECT count(*) FROM library_left_out")
    assert cur.fetchone() == (1,) and not due()

    cur.execute("DELETE FROM library_left_out")
    _wv(library / "LP" / "b.wv", "Two", track="2")
    _as_the_reader_before()
    assert due()
    (library / "LP" / "b.wv").write_bytes(b"no music")          # the one due file opens no more: walked, and done
    _scan()
    assert not due()
    cur.execute("SELECT count(*) FROM media_files WHERE tags_read_rev = 3")
    assert cur.fetchone() == (2,)                               # the file no event would bring, and the FLAC
    with get_db_context() as db:
        scanner.read_again(db)                                  # canon/letters asks for one
        db.commit()
    assert due()


@pytest.mark.parametrize("analysed", ["1-1.wv", "2-1.wv"])
def test_two_tracks_titled_alike_part_and_nothing_of_the_owners_goes(cur, library, analysed):
    """Two discs, an "Interlude" on each. With no numbers both files were one track; now each is its own. The first
    keeps the track, the second takes its listens along, and the analysis goes with the file it was made of; the
    album, its rating, its place among the new, the session begun from it and the queue are as they were."""
    from playback import manager as manager_mod
    from playback.queue import QueueItem
    _clean(cur)
    cur.execute("DELETE FROM user_settings WHERE key = 'player.queue'")
    lp = library / "Aurora" / "LP"
    for disc, n, title in ((1, 1, "Interlude"), (1, 2, "Dawn"), (2, 1, "Interlude"), (2, 2, "Dusk")):
        _wv(lp / f"{disc}-{n}.wv", title, track=str(n), disc=str(disc), year="1999", label="Moon", catalog="MN 1")
    assert _as_the_reader_before()["added"] == 4
    first, second = str(track_uuid("Interlude", "Aurora")), str(track_uuid("Interlude", "Aurora", 2))
    cur.execute("SELECT right(file_path, 6), id, track_id::text FROM media_files ORDER BY 1")
    files = {name: (mf, track) for name, mf, track in cur.fetchall()}
    assert files["1-1.wv"][1] == files["2-1.wv"][1] == first
    mfs = {name: mf for name, (mf, _t) in files.items()}

    cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed) "
                "SELECT track_id, id, now() - id * interval '1 hour', true FROM media_files")
    cur.execute("SELECT album_id::text FROM album_variants")
    (album,), = cur.fetchall()
    cur.execute("UPDATE albums SET user_rating = 4 WHERE id = %s", (album,))
    cur.execute("UPDATE album_variants SET entered_at = '2024-05-01', arrived_at = '2024-04-01'")
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, seed_media_file_id, seed_track_id, track_count) "
                "VALUES ('album', %s, %s, %s, 2) RETURNING id", (album, mfs["2-1.wv"], first))
    session = cur.fetchone()[0]
    cur.execute("INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id, stop_seconds) "
                "VALUES (%s, 1, %s, %s, %s, NULL), (%s, 2, %s, %s, %s, 12.5)",
                (session, first, mfs["1-1.wv"], album, session, first, mfs["2-1.wv"], album))
    queued = [QueueItem(track_id=first, media_file_id=mfs[name], title="Interlude", album_id=album,
                        source={"kind": "file", "path": str(lp / name), "format": "WV"}) for name in ("2-1.wv", "1-1.wv")]
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('player.queue', %s)",
                (json.dumps({"items": [asdict(it) for it in queued]}),))
    live = manager_mod.PlaybackManager()
    live.queue.replace(queued)

    cur.execute("INSERT INTO analysis_sources (track_id, media_file_id, chromaprint, duration_seconds, imported) "
                "VALUES (%s, %s, 'AQAAA', 0.5, false) RETURNING id", (first, mfs[analysed]))
    cur.execute("INSERT INTO audio_features (track_id, analysis_source_id, bpm) VALUES (%s, %s, 97)",
                (first, cur.fetchone()[0]))

    assert _scan()["reread"] == 4
    cur.execute("SELECT f.track_id::text, s.track_id::text, s.media_file_id, f.bpm FROM audio_features f "
                "JOIN analysis_sources s ON s.id = f.analysis_source_id")
    on = first if analysed == "1-1.wv" else second
    assert cur.fetchall() == [(on, on, mfs[analysed], 97.0)]
    cur.execute("SELECT right(file_path, 6), id, track_id::text, track_number, disc_number FROM media_files ORDER BY 1")
    now = cur.fetchall()
    assert [r[:2] for r in now] == [(name, mfs[name]) for name in sorted(mfs)]                       # the same rows
    assert [r[2] for r in now] == [first, files["1-2.wv"][1], second, files["2-2.wv"][1]]
    assert [r[3:] for r in now] == [(1, 1), (2, 1), (1, 2), (2, 2)]
    cur.execute("SELECT h.track_id = mf.track_id FROM listening_history h JOIN media_files mf ON mf.id = h.media_file_id")
    assert cur.fetchall() == [(True,)] * 4
    cur.execute("SELECT id::text, user_rating, release_year, label, catalog_number FROM albums")
    assert cur.fetchall() == [(album, 4, 1999, "Moon", "MN 1")]
    cur.execute("SELECT entered_at::date::text, arrived_at::date::text FROM album_variants")
    assert cur.fetchall() == [("2024-05-01", "2024-04-01")]
    cur.execute("SELECT origin_album_id::text, seed_media_file_id FROM listening_sessions WHERE id = %s", (session,))
    assert cur.fetchone() == (album, mfs["2-1.wv"])
    cur.execute("SELECT position, media_file_id, album_id::text, stop_seconds::float8 FROM session_tracks ORDER BY 1")
    assert cur.fetchall() == [(1, mfs["1-1.wv"], album, None), (2, mfs["2-1.wv"], album, 12.5)]
    live.rebind_files()
    restored = manager_mod.PlaybackManager()
    restored._restore_persisted_queue()
    for queue in (live.queue, restored.queue):
        assert [(it.media_file_id, it.source["kind"], it.track_id) for it in queue.snapshot()] == [
            (mfs["2-1.wv"], "file", second), (mfs["1-1.wv"], "file", first)]


def test_a_folder_named_album_takes_the_name_its_files_say(cur, library):
    """Files of several artists with no numbers are a loose mix, an album by the folder's name; numbered, they are
    the compilation their tags name. The album is the same card: its rating, its place, its session."""
    _clean(cur)
    folder = library / "va_1999_[wv]"
    for n, artist in enumerate(("Aurora", "Boreas", "Zephyr"), 1):
        _wv(folder / f"{n}.wv", f"Song {n}", artist, "Winds of the North", track=str(n), year="1999")
    _as_the_reader_before()
    cur.execute("SELECT DISTINCT al.title, al.release_year FROM albums al JOIN album_variants av ON av.album_id = al.id")
    assert cur.fetchall() == [("va_1999_[wv]", None)]
    cur.execute("UPDATE albums SET user_rating = 5")
    cur.execute("UPDATE album_variants SET entered_at = '2024-05-01'")
    cur.execute("INSERT INTO listening_sessions (origin, origin_album_id, track_count) SELECT 'album', id, 3 FROM albums")
    assert _scan()["reread"] == 3
    cur.execute("SELECT al.title, al.release_year, al.user_rating, av.entered_at::date::text, "
                "       (SELECT count(*) FROM listening_sessions s WHERE s.origin_album_id = al.id) "
                "FROM albums al JOIN album_variants av ON av.album_id = al.id")
    assert cur.fetchall() == [("Winds of the North", 1999, 5, "2024-05-01", 1)]
    cur.execute("SELECT count(*) FROM albums")
    assert cur.fetchone() == (1,)


@pytest.mark.parametrize("stands, is_now", [
    ("release_year = NULL", (1999, "Moon", "MN 1")),
    ("release_year = 1975, musicbrainz_id = gen_random_uuid()", (1975, "Moon", "MN 1")),        # MusicBrainz's
    ("label = 'Sun'", (1999, "Sun", "MN 1")),
    ("imported = true, musicbrainz_id = gen_random_uuid()", (None, None, None)),                # another author's row
    ("loose = true", (None, None, None)),
])
def test_an_albums_year_and_label_are_filled_only_where_it_has_none(cur, library, stands, is_now):
    _clean(cur)
    _wv(library / "Aurora" / "LP" / "1.wv", "One", track="1", year="1999", label="Moon", catalog="MN 1")
    _as_the_reader_before()
    cur.execute("UPDATE albums SET release_year = NULL, label = NULL, catalog_number = NULL")
    cur.execute(f"UPDATE albums SET {stands}")
    _scan()
    cur.execute("SELECT release_year, label, catalog_number FROM albums")
    assert cur.fetchall() == [is_now]
