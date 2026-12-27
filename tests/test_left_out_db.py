"""The files a scan met and did not add, and why (backend/left_out.py;
SCAN-LEFT-1, B-572, B-573): on real files in a temporary music folder and the
module's scratch database (test_scan_unreachable's fixtures).

Until then such a file was a line of the log. The list is the walk's word:
what the library holds is never on it, a round takes off it only what that
round looked at, and a file still being written is never said."""

import asyncio
import errno
import os
import re
import shutil
import struct
import sys
from collections import Counter
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

import cue_sheet  # noqa: E402
import left_out  # noqa: E402
import library_watch  # noqa: E402
import scanner  # noqa: E402
from mutagen.apev2 import APEv2  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_library_reread_db import _flac, _tag, pytestmark, template  # noqa: E402,F401
from tests.test_library_watch_db import _settled, _source, watching  # noqa: E402,F401
from tests.test_scan_unreachable import _job_ended, _wait_until, cur, heard, library, main_module  # noqa: E402,F401
from tests.test_wavpack import AUDIO, at_rate  # noqa: E402


@pytest.fixture(autouse=True)
def fresh(cur, monkeypatch):  # noqa: F811
    from canon import post_import
    cur.execute("DELETE FROM library_left_out")
    monkeypatch.setattr(left_out, "_onset", None)
    monkeypatch.setattr(left_out, "landed", left_out.Landed())
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: None)


def _wv(path: Path, data: bytes, **tags) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if tags:
        ape = APEv2()
        for k, v in tags.items():
            ape[k] = v
        ape.save(path)
    return path


def _round(main_module, scopes=None, explicit=True, **kw):
    main_module.request_scan(scopes, explicit=explicit, **kw)
    main_module._scan_thread.join()
    assert _job_ended(main_module)
    return main_module._scan_state["result"], main_module._scan_state["progress"]


def _list(cur):
    cur.execute("SELECT folder || '/' || name, reason::text FROM library_left_out ORDER BY 1")
    return {path.rpartition("Music/")[2]: reason for path, reason in cur.fetchall()}


def _notice():
    return next((n for n in settings_router._notice_items() if n["key"] == "library.left_out"), None)


def test_each_file_left_out_is_said_with_its_reason_and_the_others_come_in(
        cur, library, template, main_module, heard):
    stereo = (AUDIO / "stereo.wv").read_bytes()
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _flac(template, library / "LP" / "02.flac", None, "Aurora", "LP")
    _flac(template, library / "LP" / "03.flac", "Three", None, "LP")
    _wv(library / "DXD" / "01.wv", at_rate(stereo, 352800), Title="Prelude", Artist="Aurora", Album="DXD")
    _wv(library / "DXD" / "02.wv", (AUDIO / "tone.wv").read_bytes(), Title="Solo", Artist="Aurora", Album="DXD")
    (library / "LP" / "04.flac").write_bytes(b"no music" * 99)
    (library / "LP" / "05.opus").write_bytes(b"OggS")
    for passed_over in ("booklet.pdf", "rip.log", "film.mp4", "list.m3u", "._01.flac", "._01.opus"):
        (library / "LP" / passed_over).write_bytes(b"x")

    result, progress = _round(main_module)
    assert result["added"] == 3
    cur.execute("SELECT file_path, sample_rate, channels, duration_seconds FROM media_files WHERE file_format = 'WV'")
    dxd = {path[-5:]: rest for path, *rest in cur.fetchall()}
    assert dxd["01.wv"][:2] == [352800, 2] and dxd["02.wv"][:2] == [44100, 1]

    assert _list(cur) == {"LP/02.flac": "no_title", "LP/03.flac": "no_artist", "LP/04.flac": "unreadable",
                          "LP/05.opus": "format"}
    assert result["left_out"] == {"no_title": 1, "no_artist": 1, "unreadable": 1, "format": 1}
    assert progress == ("Scan complete — 4 files were not added: 1 has no title tag, 1 has no artist tag, "
                        "1 could not be read, 1 is in a format Sautium does not read")
    assert heard()
    notice = _notice()
    assert (notice["kind"], notice["domain"]) == ("warning", "library")
    assert notice["data"] == {"files": result["left_out"], "news": {notice["since"]: result["left_out"]}}


def test_a_file_leaves_the_list_when_it_is_taken_renamed_or_gone(cur, library, template, main_module):
    for n in (1, 2, 3):
        _flac(template, library / "LP" / f"{n}.flac", None, "Aurora", "LP")
    _round(main_module)
    assert len(_list(cur)) == 3
    _tag(library / "LP" / "1.flac", title="One")
    (library / "LP" / "2.flac").rename(library / "LP" / "two.flac")
    (library / "LP" / "3.flac").unlink()
    result, progress = _round(main_module)
    assert result["added"] == 1
    assert _list(cur) == {"LP/two.flac": "no_title"}
    _tag(library / "LP" / "two.flac", title="Two")
    result, progress = _round(main_module)
    assert (_list(cur), result["left_out"], progress) == ({}, {}, "Scan complete")
    assert _notice() is None


def test_a_file_in_the_library_is_never_on_the_list(cur, library, template, main_module, monkeypatch):
    """A file whose tags went bad later keeps its row as it was; an image cut
    by a cue sheet is there by the slices that could be made."""
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _round(main_module)
    _tag(library / "LP" / "01.flac", title=None)
    result, _ = _round(main_module)
    assert result["errors"] == 1 and result["left_out"] == {} and _list(cur) == {}

    _flac(template, library / "Image" / "image.flac", None, None)
    (library / "Image" / "image.cue").write_text(
        'PERFORMER "Aurora"\nTITLE "Image"\nFILE "image.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "First"\n'
        '    INDEX 01 00:00:00\n  TRACK 02 AUDIO\n    TITLE "Second"\n    INDEX 01 00:01:00\n')
    real = scanner.track_uuid

    def one_bad_slice(title, *a, **kw):
        if title == "Second":
            raise ValueError("a slice no row can be made of")
        return real(title, *a, **kw)
    monkeypatch.setattr(scanner, "track_uuid", one_bad_slice)
    result, _ = _round(main_module)
    assert result["added"] == 1 and result["errors"] == 2      # the second slice, and the row kept above
    assert _list(cur) == {}


def test_only_a_file_the_round_looked_at_leaves_the_list(cur, library, template, main_module, monkeypatch):
    for folder in ("A", "B", "B/deep", "C"):
        _flac(template, library / folder / "x.flac", None, "Aurora")
    _round(main_module)
    everything = _list(cur)
    assert len(everything) == 4
    import library_root
    top = library_root.env_folder()
    for folder in ("A", "B", "C"):
        (library / folder / "x.flac").unlink()

    # a folder walked alone, as the watcher's are
    _round(main_module, {f"{top}/A": False}, explicit=False)
    assert set(_list(cur)) == {"B/x.flac", "B/deep/x.flac", "C/x.flac"}
    _round(main_module, {f"{top}/B": False}, explicit=False)
    assert set(_list(cur)) == {"B/deep/x.flac", "C/x.flac"}

    # a folder that could not be read says nothing of its files
    real, _shut = os.scandir, _shut_folders(monkeypatch, {str(library / "C"): errno.EACCES})
    result, _ = _round(main_module)
    assert result["unread"] == 1
    assert _list(cur) == {"B/deep/x.flac": "no_title", "C/x.flac": "no_title", "C": "folder_closed"}
    monkeypatch.setattr(scanner.os, "scandir", real)
    cur.execute("DELETE FROM library_left_out WHERE reason = 'folder_closed'")

    # nor does a round cut short
    (library / "B" / "deep" / "x.flac").unlink()
    walk = scanner.LibraryScanner.find_audio_files

    def cut_short(self, *a, **kw):
        out = walk(self, *a, **kw)
        main_module._scan_state["cancel_requested"] = True
        return out
    monkeypatch.setattr(scanner.LibraryScanner, "find_audio_files", cut_short)
    _flac(template, library / "A" / "new.flac", None, "Aurora")
    _result, progress = _round(main_module)
    assert progress == "Scan cancelled"
    assert set(_list(cur)) == {"B/deep/x.flac", "C/x.flac"}
    monkeypatch.setattr(scanner.LibraryScanner, "find_audio_files", walk)
    _round(main_module)
    assert set(_list(cur)) == {"A/new.flac"}


# ── a folder no scan went into (B-589, B-698) ────────────────────────────────

def _shut_folders(monkeypatch, shut):
    """The folders of `shut` ({path: errno}) do not open to the walk."""
    real = os.scandir

    def scandir(path="."):
        if str(path) in shut:
            raise OSError(shut[str(path)], os.strerror(shut[str(path)]), str(path))
        return real(path)
    monkeypatch.setattr(scanner.os, "scandir", scandir)
    return shut


@pytest.mark.parametrize("failed, reason, words", [
    (errno.EACCES, "folder_closed", "1 is closed to Sautium"),
    (errno.EPERM, "folder_closed", "1 is closed to Sautium"),
    (errno.ENOENT, "folder_gone", "1 was gone when its turn came"),
    (errno.ESTALE, "folder_gone", "1 was gone when its turn came"),
    (errno.EIO, "folder_failed", "1 could not be read")])
def test_a_folder_that_does_not_open_is_said_with_the_systems_reason(
        cur, library, template, main_module, monkeypatch, failed, reason, words):
    """Until then the outcome counted it, and only the log had its name."""
    import library_root
    top = library_root.env_folder()
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _flac(template, library / "Shut" / "deep" / "01.flac", "Two", "Aurora", "Shut")
    _flac(template, library / "Shut" / "02.flac", None, "Aurora", "Shut")
    shut = _shut_folders(monkeypatch, {str(library / "Shut"): failed})
    result, progress = _round(main_module)
    assert (_list(cur), result["left_out"], result["unread"]) == ({"Shut": reason}, {reason: 1}, 1)
    assert progress == f"Scan complete — 1 folder was not scanned: {words}"
    # its parent, walked alone, has no word on it; a round that opens it has
    _round(main_module, {top: False}, explicit=False)
    assert _list(cur) == {"Shut": reason}
    shut.clear()
    _round(main_module, {f"{top}/Shut": False}, explicit=False)
    left_out.landed.say()
    assert _list(cur) == {"Shut/02.flac": "no_title"}
    result, progress = _round(main_module)
    assert (result["added"], result["left_out"]) == (1, {"no_title": 1})


def test_a_closed_folder_gone_from_its_parent_leaves_the_list(cur, library, template, main_module, monkeypatch):
    import library_root
    for folder in ("A", "B"):
        _flac(template, library / folder / "01.flac", "One", "Aurora", folder)
    _shut_folders(monkeypatch, {str(library / folder): errno.EACCES for folder in ("A", "B")})
    _round(main_module)
    assert set(_list(cur)) == {"A", "B"}
    shutil.rmtree(library / "A")
    _round(main_module, {f"{library_root.env_folder()}/A": True}, explicit=False)    # the watcher's word
    assert set(_list(cur)) == {"B"}
    shutil.rmtree(library / "B")
    _round(main_module)
    assert _list(cur) == {}


def test_a_folder_of_the_library_itself_is_never_on_the_list(cur, library, template, main_module, monkeypatch):
    """It has its state on the Library page, and words of its own."""
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _shut_folders(monkeypatch, {str(library): errno.EACCES})
    monkeypatch.setattr(scanner, "refuse_if_unreachable", lambda folders=None: list(folders or ()))
    result, progress = _round(main_module)
    assert (_list(cur), result["unread"]) == ({}, 1)
    assert progress == "No audio files found — 1 folder(s) could not be read"


@pytest.mark.skipif(sys.platform == "win32", reason="a link needs a right there")
def test_a_linked_folder_is_said_and_not_followed(cur, library, template, main_module, tmp_path):
    """One that leads out of the library, one that hangs (a container sees
    nothing outside its mounts) — and not one that stays inside, to a folder
    the scan meets under its own name or to itself, nor a link to a file."""
    elsewhere = tmp_path / "Elsewhere"
    song = _flac(template, elsewhere / "01.flac", "One", "Aurora", "LP")
    _flac(template, library / "LP" / "02.flac", "Two", "Aurora", "LP")
    for name, to in (("Linked", elsewhere), ("Vol. 2", tmp_path / "nowhere"), ("Round", library / "Round"),
                     ("Again", library / "LP"), ("lost.flac", tmp_path / "lost.flac"), ("LP/01.flac", song)):
        os.symlink(to, library / name)
    result, progress = _round(main_module)
    assert (result["added"], result["unread"]) == (2, 0)
    assert _list(cur) == {"Linked": "folder_link", "Vol. 2": "folder_link"}
    assert progress == "Scan complete — 2 folders were not scanned: 2 are links"
    (library / "Linked").unlink()
    elsewhere.rename(library / "Linked")            # the music itself, moved in
    (library / "Vol. 2").unlink()
    result, _ = _round(main_module)
    assert (_list(cur), result["left_out"]) == ({}, {})


# ── the folders a disk keeps for itself (system_folders) ─────────────────────

ACCOUNT = "S-1-5-21-1004336348-1177238915-682003330-1001"
BINS = [f"$RECYCLE.BIN/{ACCOUNT}", f"RECYCLER/{ACCOUNT}", ".Trash-1000/files", ".Trash/1000/files", ".Trashes/501",
        "#recycle", "@Recycle"]


@pytest.mark.parametrize("place", BINS)
def test_music_a_person_deleted_does_not_come_back_from_the_disks_bin(cur, library, template, main_module, place):
    """A music folder at a disk's root holds the disk's bin: a file thrown
    away lies there under a name of the bin's, an album under its own."""
    for album in ("Kept", "Gone"):
        for n in (1, 2):
            _flac(template, library / album / f"0{n}.flac", f"{album} {n}", "Aurora", album)
    _round(main_module)
    (library / place).mkdir(parents=True)
    (library / "Gone").rename(library / place / "Gone")
    (library / "Kept" / "02.flac").rename(library / place / "$R7QK2ZD.flac")
    (library / place / "$I7QK2ZD.flac").write_bytes(bytes(544))         # what Windows keeps of it beside it
    (library / place / "$RT41XX0.opus").write_bytes(b"OggS")
    result, progress = _round(main_module)
    assert (result["added"], result["left_out"], _list(cur)) == (0, {}, {})
    assert (result["away"], result["files_away"]) == (1, 1) and "2 album" not in progress
    cur.execute("SELECT count(*) FROM media_files")
    assert cur.fetchone()[0] == 4


def test_a_folder_the_system_keeps_closed_for_itself_is_not_said(cur, library, template, main_module, monkeypatch):
    """`lost+found` at the root of every ext4 disk: nothing for a person to do about it."""
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    own = ["lost+found", "System Volume Information", ".Trashes", ".Spotlight-V100", "LP/@eaDir"]
    for name in own:
        (library / name).mkdir()
    _shut_folders(monkeypatch, {str(library / name): errno.EACCES for name in own})
    result, progress = _round(main_module)
    assert (result["unread"], result["left_out"], _list(cur)) == (0, {}, {})
    assert progress == "Scan complete" and _notice() is None


def test_a_folder_a_person_named_a_little_alike_is_music(cur, library, template, main_module):
    for name in ("[[trash]]", "Recycle", "Recycler", "Trash", "Found", "Snapshots", "lost + found"):
        _flac(template, library / name / "01.flac", name, "Aurora", name)
    result, _ = _round(main_module)
    assert (result["added"], result["left_out"]) == (7, {})


def test_what_came_in_from_a_bin_before_is_away_and_goes_only_by_the_owners_yes(
        cur, library, template, main_module, monkeypatch):
    """The rows a node of 0.3.22 has from its disk's bin, and the list's."""
    bin_ = library / "$RECYCLE.BIN" / ACCOUNT
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _flac(template, library / "LP" / "02.flac", "Two", "Aurora", "LP")
    thrown = _flac(template, bin_ / "$RABCDEF" / "01.flac", "Thrown away", "Aurora", "Old LP")
    (bin_ / "$IABCDEF.flac").write_bytes(bytes(544))
    with monkeypatch.context() as before:
        before.setattr(scanner, "is_system_folder", lambda name: False)
        before.setattr(scanner, "lies_in_one", lambda path, folder: False)
        assert _round(main_module)[0]["added"] == 3
    assert _list(cur) == {f"$RECYCLE.BIN/{ACCOUNT}/$IABCDEF.flac": "unreadable"}
    result, _ = _round(main_module)
    assert (result["away"], result["files_away"], result["left_out"], _list(cur)) == (1, 0, {}, {})
    cur.execute("SELECT av.raw_title, av.absent_since IS NOT NULL FROM album_variants av ORDER BY 1")
    assert cur.fetchall() == [("LP", False), ("Old LP", True)]
    for _again in range(2):                                         # nothing of ours removes it
        _round(main_module)
    result, _ = _round(main_module, prune=True)
    assert main_module._scan_state["prune_plan"] is None            # nor does a Rescan ask: it is in Away, where he looks
    plan = scanner.plan_away_removal()
    asked = scanner.prune_counts(plan)
    done = scanner.prune_missing_files(plan["file_ids"], asked)
    assert asked["files"] == 1 and scanner.prune_counts(done) == asked
    cur.execute("SELECT raw_track_name FROM media_files ORDER BY 1")
    assert cur.fetchall() == [("One",), ("Two",)] and thrown.exists()       # the row went; the file never does


def test_files_and_folders_are_counted_apart(cur, library, template, main_module, monkeypatch):
    for n in (1, 2):
        _flac(template, library / "LP" / f"{n}.flac", None, "Aurora", "LP")
    (library / "Shut").mkdir()
    _shut_folders(monkeypatch, {str(library / "Shut"): errno.EACCES})
    result, progress = _round(main_module)
    assert progress == ("Scan complete — 2 files were not added: 2 have no title tag — "
                        "1 folder was not scanned: 1 is closed to Sautium")
    assert [(g["reason"], g["files"]) for g in left_out.listed()] == [("folder_closed", 1), ("no_title", 2)]
    assert _notice()["data"]["files"] == {"folder_closed": 1, "no_title": 2}
    # the toast, the line and the page count one list, whatever is on it
    (library / "LP" / "3.opus").write_bytes(b"OggS")
    os.symlink(library.parent, library / "Linked")
    (library / "LP" / "tape.flac").write_bytes(b"no music" * 99)
    result, _progress = _round(main_module)
    page = {g["reason"]: g["files"] for g in settings_router.get_library_left_out()["reasons"]}
    assert page == {"folder_closed": 1, "folder_link": 1, "no_title": 2, "unreadable": 1, "format": 1}
    assert _notice()["data"]["files"] == result["left_out"] == page
    assert Counter(r for news in _notice()["data"]["news"].values() for r in Counter(news).elements()) == page


def test_the_reasons_of_a_folder_come_to_a_node_that_ran_the_earlier_files(cur):
    """148 on the type as 137 made it, twice: 001's own, in its order."""
    migrations = BACKEND.parent / "desktop" / "migrations"
    delta = (migrations / "148_folders_left_out.sql").read_text(encoding="utf-8")
    earlier = (migrations / "137_library_left_out.sql").read_text(encoding="utf-8")
    values = "SELECT array_agg(enumlabel ORDER BY enumsortorder)::text[] FROM pg_enum WHERE enumtypid = 'left_out_reason'::regtype"
    cur.execute(values)
    whole = cur.fetchone()[0]
    assert set(whole) == set(left_out._SAID) | {left_out.SHEET_EMPTY}
    cur.execute("CREATE SCHEMA earlier; SET search_path = earlier")
    try:
        cur.execute(earlier)
        cur.execute(values)
        assert not {v for v in cur.fetchone()[0] if v.startswith("folder_")}
        for _again in range(2):
            cur.execute(delta)
            cur.execute(values)
            assert cur.fetchone()[0] == whole
        cur.execute("INSERT INTO library_left_out VALUES ('/f', 'Shut', 'folder_closed', now())")
    finally:
        cur.execute("RESET search_path; DROP SCHEMA earlier CASCADE")


def test_a_folder_that_leaves_during_the_walk_loses_and_gains_nothing(cur, library, template, main_module, monkeypatch):
    _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    _flac(template, library / "LP" / "02.flac", None, "Aurora", "LP")
    _round(main_module)
    said = _list(cur)
    away = library.with_name("pulled")
    real = scanner.LibraryScanner.extract_metadata

    def pulled(path):
        if library.exists():
            library.rename(away)
        return real(path)
    monkeypatch.setattr(scanner.LibraryScanner, "extract_metadata", staticmethod(pulled))
    _flac(template, library / "LP" / "03.flac", None, "Aurora", "LP")
    _round(main_module)
    assert _list(cur) == said
    away.rename(library)


def test_a_folder_that_leaves_the_library_takes_its_files_off_the_list(cur, library, template, main_module, heard):
    from db_pool import transaction
    _flac(template, library / "LP" / "02.flac", None, "Aurora", "LP")
    _round(main_module)
    cur.execute("INSERT INTO library_left_out VALUES ('/an/old/folder', 'a.flac', 'no_title', now())")
    _round(main_module)                             # what lies under no folder of the library
    assert set(_list(cur)) == {"LP/02.flac"}
    heard()
    from database import get_db_context
    import library_root
    with get_db_context() as db:
        left_out.forget(db, library_root.env_folder())
        db.commit()
    assert _list(cur) == {} and heard()


# ── a name that is no Unicode ────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform != "linux", reason="a name of any bytes is Linux's")
def test_a_name_that_is_no_unicode_stops_no_scan_and_is_said(cur, library, template, main_module):
    """One such file, off a disk written under another encoding, stopped the
    whole scan: no text column takes the name."""
    good = _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    folder = os.fsencode(str(library / "LP"))
    for name in (b"caf\xe9.flac", b"caf\xe8.flac", b"\xe9t\xe9.flac"):
        shutil.copy(good, os.path.join(folder, name))
    os.mkdir(os.path.join(folder, b"d\xe9j\xe0"))
    shutil.copy(good, os.path.join(folder, b"d\xe9j\xe0", b"vu.flac"))
    shutil.copy(good, os.path.join(folder, b"d\xe9j\xe0", b"vu.jpg"))
    result, progress = _round(main_module)
    assert result["added"] == 1
    assert progress == "Scan complete — 4 files were not added: 4 have a name in an unknown encoding"
    # two names never share a row, and each is read back as what can be read
    cur.execute("""SELECT folder, name FROM library_left_out ORDER BY name COLLATE "C" """)
    rows = [(f.rpartition("Music/")[2], n) for f, n in cur.fetchall()]
    assert rows == [("LP", "//xE9t//xE9.flac"), ("LP", "caf//xE8.flac"), ("LP", "caf//xE9.flac"),
                    ("LP/d//xE9j//xE0", "vu.flac")]
    reason, = left_out.listed()
    assert (reason["reason"], reason["files"]) == ("name", 4)
    assert [(f["folder"], f["names"]) for f in reason["folders"]] == [
        ("LP", ["caf�.flac", "caf�.flac", "�t�.flac"]), ("LP/d�j�", ["vu.flac"])]

    # renamed, it is a file like any other; a folder of such a name asked for
    # by the watcher is walked like any other
    import library_root
    os.rename(os.path.join(folder, b"caf\xe9.flac"), os.path.join(folder, "café.flac".encode()))
    os.unlink(os.path.join(folder, b"d\xe9j\xe0", b"vu.flac"))
    top = library_root.env_folder()
    _result, progress = _round(main_module, {f"{top}/LP": False, f"{top}/LP/" + os.fsdecode(b"d\xe9j\xe0"): True},
                               explicit=False)
    assert progress.startswith("Scan complete")
    cur.execute("""SELECT name FROM library_left_out ORDER BY name COLLATE "C" """)
    assert [n for n, in cur.fetchall()] == ["//xE9t//xE9.flac", "caf//xE8.flac"]
    cur.execute("SELECT count(*) FROM media_files")
    assert cur.fetchone()[0] == 2


def test_two_paths_never_share_a_key():
    raw = [b"/m/a\xe9", b"/m/a\xe8", b"/m/a\xc3\xa9", b"/m/a\xc3", b"/m/a\\xE9", b"/m/ax\xe9", b"/m/a\xc3/\xa9",
           "/m/a�".encode(), b"/m/ax/xE9", b"/m/a/xE9"]
    keys = [left_out.storable(os.fsdecode(p)) for p in raw]
    assert len(set(keys)) == len(raw)
    for p, key in zip(raw, keys):
        assert (key == os.fsdecode(p)) == ("//" not in key)
        key.encode()


# ── a file still being written ───────────────────────────────────────────────

def _parts(library):
    """A WavPack file as a slow writer leaves it: its tags are at its end, so
    each part but the last reads as a file with no title."""
    whole = _wv(library.parent / "whole.wv", (AUDIO / "tone.wv").read_bytes(), Title="Solo", Artist="Aurora",
                Album="LP").read_bytes()
    third = len(whole) // 3
    return whole[:third], whole[third:2 * third], whole[2 * third:]


def _made_and_watched(folder):
    """A new folder with its watch placed: what was written in it before is
    its walk's to find and to read, no file seen being written
    (library_watch's add_tree)."""
    folder.mkdir()
    assert _wait_until(lambda: str(folder) in _source().paths.values())


def test_an_album_copied_in_is_one_word_at_its_end_and_a_growing_file_none(
        cur, library, template, watching, main_module):
    """The folder watcher scans while the album lands, a round a file: no
    file is said while another is being written, a file that grows over three
    rounds is never said, and the last one's end says what stays untaken."""
    lp = library / "LP"
    _made_and_watched(lp)
    source = _flac(template, library.parent / "source.flac", None, "Aurora", "LP").read_bytes()
    with open(lp / "00.wv", "ab") as growing:
        for n, part in enumerate(_parts(library), 1):
            growing.write(part)
            growing.flush()
            (lp / f"0{n}.flac").write_bytes(source)
            assert _settled(main_module, lambda: str(lp / f"0{n}.flac") in watching)
            assert _list(cur) == {} and _notice() is None
    assert str(lp / "00.wv") not in watching
    assert _settled(main_module, lambda: _list(cur) != {})
    assert _list(cur) == {f"LP/0{n}.flac": "no_title" for n in (1, 2, 3)}
    assert list(_notice()["data"]["news"].values()) == [{"no_title": 3}]
    cur.execute("SELECT raw_track_name FROM media_files")
    assert cur.fetchall() == [("Solo",)]


def test_a_format_not_taken_is_said_as_it_lands_and_leaves_when_it_goes(cur, library, watching, main_module):
    for n in (1, 2):
        (library / f"{n}.opus").write_bytes(b"OggS")
    assert _settled(main_module, lambda: _list(cur) == {"1.opus": "format", "2.opus": "format"})
    (library / "1.opus").unlink()
    assert _settled(main_module, lambda: _list(cur) == {"2.opus": "format"})


def _watched_round(main_module):
    import library_root
    return _round(main_module, {library_root.env_folder(): True}, explicit=False)


@pytest.mark.parametrize("by_person", [True, False], ids=["a person's scan", "the start's"])
def test_a_scan_asked_for_waits_for_no_file_left_open(cur, library, template, main_module, monkeypatch, by_person):
    """A torrent holds a file for hours: the files beside it come in and are
    said at once, those a watcher's round had kept for the burst's end too."""
    _flac(template, library / "LP" / "1.flac", None, "Aurora", "LP")
    _flac(template, library / "LP" / "2.flac", "Two", "Aurora", "LP")
    torrent = _flac(template, library / "Torrent" / "1.flac", None, "Aurora", "LP")
    monkeypatch.setattr(library_watch, "being_written", lambda: {str(torrent)})
    _watched_round(main_module)
    cur.execute("SELECT count(*) FROM media_files")
    assert (cur.fetchone()[0], _list(cur)) == (1, {})
    main_module.request_scan(by_person=by_person)
    main_module._scan_thread.join()
    assert _list(cur) == {"LP/1.flac": "no_title"}


def test_a_burst_waits_for_a_file_a_writer_holds_and_for_the_music(
        cur, library, template, main_module, monkeypatch):
    """Windows, where no close is told apart: the round that met the file
    held it back (file_stat.writer_holds)."""
    from desktop.p2p import load_meter
    monkeypatch.setattr(load_meter, "listening", type(load_meter.listening)())
    one = _flac(template, library / "LP" / "1.flac", None, "Aurora", "LP")
    two = _flac(template, library / "LP" / "2.flac", None, "Aurora", "LP")
    monkeypatch.setattr(scanner.file_stat, "writer_holds", lambda path: path == str(two))
    result, progress = _watched_round(main_module)
    assert (result["held"], result["left_out"], progress, _list(cur)) == (1, {}, "Scan complete", {})
    monkeypatch.setattr(scanner.file_stat, "writer_holds", lambda path: False)

    # its close asks the round that reads it, and HQPlayer here plays: both wait
    import library_root
    load_meter.listening.set(True)
    main_module.request_scan({library_root.env_folder(): True}, explicit=False)
    assert _list(cur) == {}
    load_meter.listening.set(False)
    main_module.resume_scans()
    main_module._scan_thread.join()
    assert _list(cur) == {"LP/1.flac": "no_title", "LP/2.flac": "no_title"}
    assert list(_notice()["data"]["news"].values()) == [{"no_title": 2}]
    assert one.exists()


def test_what_left_or_came_in_before_the_bursts_end_is_not_said(
        cur, library, template, main_module, monkeypatch):
    files = [_flac(template, library / "LP" / f"{n}.flac", None, "Aurora", "LP") for n in (1, 2, 3, 4)]
    monkeypatch.setattr(library_watch, "being_written", lambda: {"/elsewhere"})
    _watched_round(main_module)
    files[0].unlink()
    _tag(files[1], title="Two")
    os.utime(files[2])
    monkeypatch.setattr(library_watch, "being_written", lambda: set())
    left_out.landed.say()
    assert _list(cur) == {"LP/4.flac": "no_title"}


def test_the_last_round_is_the_bursts_word_on_what_it_walked(cur, library, template, main_module, monkeypatch):
    """A file deleted and a sheet that opened again before the burst's end:
    neither is said, by a watcher's round or by a scan asked for."""
    import library_root
    _flac(template, library / "New" / "tape.flac", "A tape", "Aurora", "New")
    (library / "New" / "tape.cue").write_text(_SHEET.replace("image.flac", "tape.flac"))
    real = cue_sheet.read_cue_text

    def shut(path):
        raise PermissionError(13, "in use", str(path))
    for asked_for in (False, True):
        (library / "New" / "temp.opus").write_bytes(b"OggS")
        _flac(template, library / "Other" / "1.flac", None, "Aurora", "Other")
        monkeypatch.setattr(cue_sheet, "read_cue_text", shut)
        monkeypatch.setattr(library_watch, "being_written", lambda: {"/elsewhere"})
        _watched_round(main_module)
        assert (_list(cur), len(left_out.landed._met)) == ({}, 3)
        (library / "New" / "temp.opus").unlink()
        monkeypatch.setattr(cue_sheet, "read_cue_text", real)
        main_module.request_scan({f"{library_root.env_folder()}/New": True}, explicit=asked_for)
        main_module._scan_thread.join()
        monkeypatch.setattr(library_watch, "being_written", lambda: set())
        left_out.landed.say()
        # a round that walked one folder is no word on another
        assert _list(cur) == {"Other/1.flac": "no_title"}
        (library / "Other" / "1.flac").unlink()
        _round(main_module)
        cur.execute("DELETE FROM media_files")


def test_what_could_not_be_put_on_the_list_is_kept_for_the_next_burst(cur, library, template, main_module, monkeypatch):
    _flac(template, library / "LP" / "1.flac", None, "Aurora", "LP")
    monkeypatch.setattr(library_watch, "being_written", lambda: {"/elsewhere"})
    _watched_round(main_module)
    monkeypatch.setattr(library_watch, "being_written", lambda: set())
    real = left_out._add
    monkeypatch.setattr(left_out, "_add", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        left_out.landed.say()
    monkeypatch.setattr(left_out, "_add", real)
    left_out.landed.say()
    assert _list(cur) == {"LP/1.flac": "no_title"}


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
@pytest.mark.parametrize("goes", ["renamed", "deleted"])
def test_a_folder_that_goes_with_a_file_open_in_it_silences_nobody(
        cur, library, template, watching, main_module, goes):
    """The close comes under another path, or under none: the file was then
    "being written" until the node's next start, and no burst ended."""
    folder = library / "Incoming"
    _made_and_watched(folder)
    data = _flac(template, library.parent / "source.flac", None, "Aurora", "LP").read_bytes()
    with open(folder / "1.flac", "wb") as f:
        f.write(data[:100])
        f.flush()
        assert _settled(main_module, library_watch.being_written)
        if goes == "renamed":
            folder.rename(library / "LP")
        else:
            (folder / "1.flac").unlink()
            f.write(data[100:200])
            f.flush()
            folder.rmdir()
        assert _settled(main_module, lambda: not library_watch.being_written())
        f.write(data[200:])
    (library / "Next").mkdir()
    (library / "Next" / "2.flac").write_bytes(data)
    assert _settled(main_module, lambda: "Next/2.flac" in _list(cur))


def test_a_path_longer_than_an_index_entry_is_said(cur, library, template, main_module):
    import secrets
    _flac(template, library / "LP" / "1.flac", "One", "Aurora", "LP")
    fd = os.open(library, os.O_RDONLY)
    for _ in range(14):
        name = secrets.token_hex(115)
        os.mkdir(name, dir_fd=fd)
        fd, above = os.open(name, os.O_RDONLY, dir_fd=fd), fd
        os.close(above)
    os.close(os.open("x.opus", os.O_CREAT | os.O_WRONLY, dir_fd=fd))
    os.close(fd)
    result, progress = _round(main_module)
    assert (result["added"], result["left_out"]) == (1, {"format": 1}) and progress.startswith("Scan complete")
    result, _ = _round(main_module)
    assert result["left_out"] == {"format": 1}


def test_a_library_of_files_with_no_tags_is_named_a_part_at_a_time(cur, library, main_module):
    """40 000 files in the statements themselves took 200 MB of the server's
    memory (MEM-BOUND-1)."""
    from database import SessionLocal
    from sqlalchemy import text
    root = str(library)
    met = {f"{root}/Artist {i % 900}/{i:05d} - A track with a title of its own.wav": "no_title" for i in range(20000)}

    def peak(db):
        said = db.execute(text("SELECT pg_read_file('/proc/self/status')")).scalar()
        return int(re.search(r"VmHWM:\s+(\d+)", said).group(1)) // 1024
    db = SessionLocal()
    try:
        db.execute(text("SELECT count(*) FROM media_files JOIN tracks t ON t.id = track_id"))
        before = peak(db)
        for _ in range(2):
            counts = left_out.record(db, met, scopes=[(root, True)], unread=[], held=[], library=[root],
                                     says=True, arriving=lambda host: False)
            db.commit()
        assert counts == {"no_title": 20000}
        assert peak(db) - before < 60
    finally:
        db.close()


def test_a_round_that_finds_them_again_is_no_news(cur, library, template, main_module):
    """One toast for what a burst left out, whatever the files, and one for
    a later one's."""
    for n in (1, 2, 3):
        _flac(template, library / "LP" / f"{n}.flac", None, "Aurora", "LP")
    _watched_round(main_module)
    first = _notice()
    assert first["data"] == {"files": {"no_title": 3}, "news": {first["since"]: {"no_title": 3}}}

    for explicit in (True, False):
        (_round if explicit else _watched_round)(main_module)
        assert _notice()["since"] == first["since"]
    _tag(library / "LP" / "1.flac", title="One")
    _watched_round(main_module)
    assert (_notice()["since"], _notice()["data"]["files"]) == (first["since"], {"no_title": 2})

    _flac(template, library / "LP" / "4.flac", "Four", None, "LP")
    _watched_round(main_module)
    second = _notice()
    assert second["since"] > first["since"]
    assert second["data"] == {"files": {"no_title": 2, "no_artist": 1},
                              "news": {first["since"]: {"no_title": 2}, second["since"]: {"no_artist": 1}}}
    # and once it is taken, the older ones are not told a second time
    _tag(library / "LP" / "4.flac", artist="Aurora")
    _round(main_module)
    assert (_notice()["since"], _notice()["data"]) == (second["since"], {
        "files": {"no_title": 2}, "news": {first["since"]: {"no_title": 2}}})


def test_a_scan_asked_for_says_no_file_that_moves_or_that_a_writer_holds(
        cur, library, template, main_module, monkeypatch):
    moving = _flac(template, library / "LP" / "moving.flac", None, "Aurora", "LP")
    open_one = _flac(template, library / "LP" / "open.flac", None, "Aurora", "LP")
    real = scanner.LibraryScanner.extract_metadata

    def grows(path):
        out = real(path)
        if path == moving:
            with open(path, "ab") as f:
                f.write(b"more")
        return out
    monkeypatch.setattr(scanner.LibraryScanner, "extract_metadata", staticmethod(grows))
    monkeypatch.setattr(library_watch, "being_written", lambda: {str(open_one)})
    result, _ = _round(main_module)
    assert (_list(cur), result["left_out"]) == ({}, {})
    monkeypatch.setattr(scanner.LibraryScanner, "extract_metadata", staticmethod(real))
    monkeypatch.setattr(library_watch, "being_written", lambda: set())
    _round(main_module)
    assert set(_list(cur)) == {"LP/moving.flac", "LP/open.flac"}
    # Windows: held by a writer, the round does not even read it — and the
    # row an earlier scan put there stays
    monkeypatch.setattr(scanner.file_stat, "writer_holds", lambda path: path == str(open_one))
    result, _ = _round(main_module)
    assert result["held"] == 1 and set(_list(cur)) == {"LP/moving.flac", "LP/open.flac"}


# ── a cue sheet that says nothing (PRECHECK-1 E4) ────────────────────────────

_SHEET = ('PERFORMER "Aurora"\nTITLE "Live"\nFILE "image.flac" WAVE\n'
          '  TRACK 01 AUDIO\n    TITLE "Open"\n    INDEX 01 00:00:00\n'
          '  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 00:01:00\n'
          '  TRACK 03 AUDIO\n    TITLE "Three"\n    INDEX 01 00:02:00\n')


@pytest.fixture
def live(cur, library, template, main_module):  # noqa: F811
    """An album of one file cut by its sheet, analysed and listened to."""
    image = _flac(template, library / "Live" / "image.flac", "The whole tape", "Aurora", "Live")
    sheet = image.with_suffix(".cue")
    sheet.write_text(_SHEET)
    _round(main_module)
    cur.execute("""INSERT INTO analysis_sources (track_id, media_file_id, chromaprint, is_lossless)
                   SELECT track_id, id, 'AQAA' || id, true FROM media_files""")
    return sheet


def _slices(cur):
    """(file id, title, analysed) of every row, in the tape's order."""
    cur.execute("""SELECT mf.id, t.title, EXISTS (SELECT 1 FROM analysis_sources s WHERE s.media_file_id = mf.id)
                     FROM media_files mf JOIN tracks t ON t.id = mf.track_id
                    ORDER BY mf.cue_start_seconds NULLS FIRST, mf.id""")
    return cur.fetchall()


def test_a_sheet_that_does_not_open_leaves_the_albums_tracks_as_they_are(
        cur, library, template, main_module, live, monkeypatch):
    before = _slices(cur)
    assert [r[1:] for r in before] == [("Open", True), ("Two", True), ("Three", True)]
    _flac(template, library / "New" / "tape.flac", "A tape", "Aurora", "New")
    (library / "New" / "tape.cue").write_text(_SHEET.replace("image.flac", "tape.flac"))
    # a rip of two files, and a sheet no name ties to either
    for n in (1, 2):
        _flac(template, library / "Split" / f"0{n}.flac", f"S{n}", "Aurora", "Split")
    (library / "Split" / "album.cue").write_text(_SHEET)
    import cue_sheet
    real = cue_sheet.read_cue_text

    def shut(path):
        raise PermissionError(13, "The process cannot access the file", str(path))
    monkeypatch.setattr(cue_sheet, "read_cue_text", shut)
    import library_root
    for kw in ({"scopes": {library_root.env_folder(): True}, "explicit": False}, {}, {"reread": True},
               {"prune": True}):
        result, _ = _round(main_module, **kw)
        assert result["superseded"] == 0 and _slices(cur)[-3:] == before
        assert main_module._scan_state["prune_plan"] is None          # a Rescan has nothing to ask
    assert {r[1] for r in _slices(cur)} == {"S1", "S2", "Open", "Two", "Three"}
    assert _list(cur) == {f"{f}.cue": "sheet" for f in ("Live/image", "New/tape", "Split/album")}
    assert [(g["reason"], g["files"], g["empty"]) for g in left_out.listed()] == [("sheet", 3, False)]

    monkeypatch.setattr(cue_sheet, "read_cue_text", real)
    result, _ = _round(main_module)
    assert result["added"] == 3 and _list(cur) == {}
    assert [r for r in _slices(cur) if r[2]] == before


@pytest.mark.parametrize("said", ["", "FILE ", _SHEET.partition("  TRACK 01")[0], _SHEET.replace("image.flac", "other.wav")
                                  .replace("WAVE", "WAVE\n  TRACK 09 AUDIO\nFILE x WAVE", 1)])
def test_a_sheet_that_names_no_track_is_settled_by_the_rescans_question_alone(
        cur, library, template, main_module, live, said):
    import library_root
    before = _slices(cur)
    live.write_text(said)
    for kw in ({"scopes": {library_root.env_folder(): True}, "explicit": False}, {}, {"reread": True}):
        result, _ = _round(main_module, **kw)
        assert result["superseded"] == 0 and _slices(cur) == before
    assert _list(cur) == {"Live/image.cue": "sheet_empty"}
    assert _notice()["data"]["files"] == {"sheet": 1}
    assert [(g["reason"], g["files"], g["empty"]) for g in left_out.listed()] == [("sheet", 1, True)]

    def rescan():
        _round(main_module, prune=True)
        plan = main_module._scan_state["prune_plan"]
        asked = main_module._prune_plan_counts(plan)
        assert (asked["files"], asked["copies"], asked["away"], asked["uncut"]) == (0, 0, 0, 1)
        assert _slices(cur) == before
        cur.execute("SELECT count(*) FROM album_variants WHERE absent_since IS NOT NULL")
        assert cur.fetchone()[0] == 0
        return plan

    def answer(plan, remove):
        asyncio.run(main_module.scan_prune(plan["id"], remove))
        main_module._scan_thread.join()
        assert _job_ended(main_module)
        main_module._scan_thread.join()

    answer(rescan(), False)
    assert _slices(cur) == before
    # a good copy of the sheet before the yes: nothing goes
    plan = rescan()
    live.write_text(_SHEET)
    answer(plan, True)
    assert _slices(cur) == before
    live.write_text(said)
    answer(rescan(), True)
    assert [r[1] for r in _slices(cur)] == ["The whole tape"]
    assert _list(cur) == {}


def test_a_sheet_really_gone_makes_its_image_one_track_as_before(cur, library, main_module, live):
    import library_root
    live.unlink()
    result, _ = _round(main_module, {library_root.env_folder(): True}, explicit=False)
    assert (result["superseded"], result["added"]) == (3, 1)
    assert [r[1:] for r in _slices(cur)] == [("The whole tape", False)]
    assert _list(cur) == {}


def test_a_sheet_that_grows_over_three_rounds_takes_no_track(cur, library, main_module, live):
    """Copied again over itself in parts, each closed: a word of its head,
    two of its tracks, then all three."""
    import library_root
    before = _slices(cur)
    for text in (_SHEET[:30], _SHEET[:_SHEET.index("  TRACK 03")], _SHEET):
        live.write_text(text)
        result, _ = _round(main_module, {library_root.env_folder(): True}, explicit=False)
        assert (result["superseded"], _slices(cur)) == (0, before)
    assert _list(cur) == {}
    # two tracks and at rest: the sheet's word, for a scan asked for
    live.write_text(_SHEET[:_SHEET.index("  TRACK 03")])
    result, _ = _round(main_module)
    # (the second runs to the tape's end now, so its analysis is another sound's)
    assert result["superseded"] == 1 and _slices(cur) == [before[0], (*before[1][:2], False)]


def test_a_sheet_being_written_is_not_read_for_its_half(cur, library, main_module, live, monkeypatch):
    """A scan a person asked for, while an editor holds the sheet or has
    changed it since the walk."""
    before = _slices(cur)
    half = _SHEET[:_SHEET.index("  TRACK 02")]
    live.write_text(half)
    monkeypatch.setattr(scanner.file_stat, "writer_holds", lambda path: path == str(live))
    result, _ = _round(main_module)
    assert (result["held"], result["superseded"], _slices(cur)) == (1, 0, before)
    monkeypatch.setattr(scanner.file_stat, "writer_holds", lambda path: False)
    import cue_sheet
    real = cue_sheet.read_cue_text

    def then_the_rest(path):
        out = real(path)
        live.write_text(_SHEET)
        return out
    monkeypatch.setattr(cue_sheet, "read_cue_text", then_the_rest)
    result, _ = _round(main_module)
    assert (result["held"], result["superseded"], _slices(cur)) == (1, 0, before)
    monkeypatch.setattr(cue_sheet, "read_cue_text", real)
    result, _ = _round(main_module)
    assert (result["held"], result["superseded"], _slices(cur)) == (0, 0, before)


# ── where it is read ─────────────────────────────────────────────────────────

def test_a_yes_takes_only_the_slices_its_question_named(cur, library, template, main_module, live):
    """Asked of the albums away; the folder came back before the yes, and its
    sheet names no track: a file that came back keeps its rows."""
    _flac(template, library / "LP" / "1.flac", "One", "Aurora", "LP")
    _round(main_module)
    before = _slices(cur)
    out = library.parent / "out"
    (library / "Live").rename(out)
    _round(main_module)
    main_module._scan_state["running"] = True
    main_module._away_worker(None, False)
    plan = main_module._scan_state["prune_plan"]
    assert (plan["counts"]["files"], plan["counts"]["uncut"], plan["uncut_ids"]) == (3, 0, [])
    out.rename(library / "Live")
    live.write_text("")
    asyncio.run(main_module.scan_prune(plan["id"], True))
    _job_ended(main_module)
    assert _slices(cur) == before


@pytest.mark.parametrize("since", ["a sheet that does not open", "the sheet is being written"])
def test_a_yes_takes_no_slice_while_a_sheet_has_no_word(cur, library, main_module, live, monkeypatch, since):
    before = _slices(cur)
    live.write_text("")
    _round(main_module, prune=True)
    plan = main_module._scan_state["prune_plan"]
    assert plan["counts"]["uncut"] == 1 and sorted(plan["uncut_ids"]) == [r[0] for r in before]
    if since == "the sheet is being written":
        monkeypatch.setattr(library_watch, "being_written", lambda: {str(live)})
    else:
        other, real = live.with_name("other.cue"), cue_sheet.read_cue_text
        other.write_text(_SHEET)

        def read(path):
            if path == other:
                raise PermissionError(13, "in use", str(path))
            return real(path)
        monkeypatch.setattr(cue_sheet, "read_cue_text", read)
    asyncio.run(main_module.scan_prune(plan["id"], True))
    _job_ended(main_module)
    assert _slices(cur) == before


@pytest.fixture
def watcher_speaks(main_module, library, monkeypatch):
    """The watcher's word in the middle of a removal: the round it asks waits
    behind it."""
    import scanner
    relink = scanner.relink_returned_files

    def meanwhile(*a, **kw):
        assert main_module.request_scan({str(library / "Live"): False}, explicit=False)
        return relink(*a, **kw)
    monkeypatch.setattr(scanner, "relink_returned_files", meanwhile)


@pytest.mark.parametrize("watcher", [False, True], ids=["alone", "the watcher speaks during it"])
def test_a_removals_figures_stay_in_the_outcome_of_the_round_it_asks(cur, library, main_module, live, watcher, request):
    if watcher:
        request.getfixturevalue("watcher_speaks")
    live.write_text("")
    _round(main_module, prune=True)
    plan = main_module._scan_state["prune_plan"]
    # an image cut no more is no copy that went, though its album is held by another
    assert (plan["counts"]["files"], plan["counts"]["copies"], plan["counts"]["uncut"]) == (0, 0, 1)
    asyncio.run(main_module.scan_prune(plan["id"], True))
    _job_ended(main_module)
    main_module._scan_thread.join()
    state = main_module._scan_state
    assert (state["result"]["added"], state["result"]["prune"]["pruned"], state["result"]["plan_id"]) == (1, 3, plan["id"])
    assert state["progress"].startswith("Removal complete — 3 file(s) removed. Scan complete")


@pytest.mark.parametrize("ends", ["done", "refused", "failed"])
def test_a_removal_that_asks_for_no_round_keeps_its_outcome_beside_the_watchers(
        cur, library, template, main_module, monkeypatch, ends):
    """The watcher's round took the screen a moment after it (until 2026-12-25)."""
    import scanner
    one, two = (_flac(template, library / "Live" / f"{t}.flac", t, "Aurora", "Live") for t in ("One", "Two"))
    _round(main_module)
    two.unlink()
    _round(main_module, prune=True)
    plan = main_module._scan_state["prune_plan"]
    remove = scanner.prune_missing_files

    def meanwhile(*a, **kw):
        assert main_module.request_scan({str(library / "Live"): False}, explicit=False)
        if ends == "refused":
            return {"refused": scanner.REMOVAL_UNREACHABLE}
        if ends == "failed":
            raise OSError("the disk")
        return remove(*a, **kw)
    monkeypatch.setattr(scanner, "prune_missing_files", meanwhile)
    asyncio.run(main_module.scan_prune(plan["id"], True))
    _job_ended(main_module)
    state = main_module._scan_state
    assert state["result"]["plan_id"] == plan["id"] and state["result"]["added"] == 0
    said, held = {
        "done": ("Removal complete — 1 file(s) removed", lambda r: r["prune"]["pruned"] == 1),
        "refused": ("Nothing removed: no folder of these files is connected. Reconnect it, then Rescan",
                    lambda r: r["prune"]["refused"] == scanner.REMOVAL_UNREACHABLE),
        "failed": ("Removal failed: the disk", lambda r: r["prune_error"] == "the disk")}[ends]
    assert state["progress"].startswith(f"{said}. ") and held(state["result"])


@pytest.mark.parametrize("ends", ["refused", "grew"])
def test_a_rescan_that_waits_behind_a_removal_says_its_own_question(
        cur, library, template, main_module, monkeypatch, ends):
    """Asked for by another page: it has figures of its own (`prune`), beside
    which the removal's refusal stays; and a question the removal asked again
    is the Rescan's to ask."""
    import scanner
    two, three = (_flac(template, library / "Live" / f"{t}.flac", t, "Aurora", "Live") for t in ("Two", "Three"))
    _round(main_module)
    held = two.read_bytes()
    two.unlink()
    _round(main_module, prune=True)
    plan = main_module._scan_state["prune_plan"]
    remove = scanner.prune_missing_files

    def meanwhile(ids, counts, *a, **kw):
        out = ({"refused": scanner.REMOVAL_UNREACHABLE} if ends == "refused" else
               remove(ids, dict.fromkeys(counts, 0), *a, **kw))       # more than the question named
        assert bool(out.get("grew")) is (ends == "grew")
        two.write_bytes(held)                       # back before the Rescan looks
        assert main_module.request_scan(prune=True, by_person=True)
        return out
    monkeypatch.setattr(scanner, "prune_missing_files", meanwhile)
    asyncio.run(main_module.scan_prune(plan["id"], True))
    _job_ended(main_module)
    state = main_module._scan_state
    assert state["prune_plan"] is None and "prune_plan" not in state["result"]
    assert "wait for your answer" not in state["progress"] and "Scan complete" in state["progress"]
    if ends == "refused":
        assert (state["result"]["plan_id"], state["result"]["prune"]["refused"]) == (
            plan["id"], scanner.REMOVAL_UNREACHABLE)


def test_a_damaged_copy_of_two_is_an_uncut_image_not_a_copy_that_went(cur, library, main_module, live):
    shutil.copytree(library / "Live", library / "Live copy")
    _round(main_module)
    live.write_text("")
    _round(main_module, prune=True)
    counts = main_module._scan_state["prune_plan"]["counts"]
    assert (counts["files"], counts["copies"], counts["uncut"], counts["albums"]) == (0, 0, 1, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="inotify")
def test_a_scan_asked_for_takes_no_track_on_a_sheet_being_written(cur, library, template, watching, main_module):
    image = _flac(template, library.parent / "image.flac", "The whole tape", "Aurora", "Live")
    (library / "Live").mkdir()
    sheet = library / "Live" / "image.cue"
    sheet.write_text(_SHEET)
    shutil.copy(image, library / "Live" / "image.flac")
    assert _settled(main_module, lambda: len(_slices(cur)) == 3)
    before = _slices(cur)
    half = _SHEET.index("  TRACK 02")
    with open(sheet, "w") as f:
        f.write(_SHEET[:half])
        f.flush()
        assert _settled(main_module, library_watch.being_written)
        result, _ = _round(main_module, by_person=True)
        assert (result["held"], _slices(cur)) == (1, before)
        f.write(_SHEET[half:])
    _job_ended(main_module)
    assert _slices(cur) == before


def test_a_new_image_waits_for_its_own_sheet_and_for_the_only_one_beside_it(cur, library, template, main_module, monkeypatch):
    for name in ("One/a.flac", "Two/b.flac", "Two/c.flac"):
        _flac(template, library / name, name, "Aurora", name[:3])
    for name in ("One/other.cue", "Two/b.cue"):
        (library / name).write_text(_SHEET)
    real = cue_sheet.read_cue_text

    def shut(path):
        raise PermissionError(13, "in use", str(path))
    monkeypatch.setattr(cue_sheet, "read_cue_text", shut)
    result, _ = _round(main_module)
    cur.execute("SELECT file_path FROM media_files")
    assert [r[0].rpartition("/")[2] for r in cur.fetchall()] == ["c.flac"]
    assert _list(cur) == {"One/other.cue": "sheet", "Two/b.cue": "sheet"}
    monkeypatch.setattr(cue_sheet, "read_cue_text", real)


def test_a_round_cut_short_still_lets_go_of_what_came_in(cur, library, template, main_module, monkeypatch):
    one = _flac(template, library / "LP" / "1.flac", None, "Aurora", "LP")
    _round(main_module)
    assert set(_list(cur)) == {"LP/1.flac"}
    _tag(one, title="One")
    real = scanner.LibraryScanner.scan_and_import

    def cancelled(self, *a, **kw):
        out = real(self, *a, **kw)
        main_module._scan_state["cancel_requested"] = True
        return out
    monkeypatch.setattr(scanner.LibraryScanner, "scan_and_import", cancelled)
    _round(main_module)
    assert _list(cur) == {}


def test_the_logs_lines_say_no_name_of_the_owners_in_a_bundle(cur, library, template, main_module, monkeypatch, caplog):
    """A support bundle's log cuts a path of the library, never a bare name."""
    from desktop.p2p.diag_protocol import scrub_personal
    caplog.set_level("INFO")
    album = library / "Some Artist" / "My Album (1999)"
    _flac(template, album / "Some Artist - My Album.flac", "A tape", "Some Artist", "My Album")
    for name in ("Some Artist - My Album.cue", "Some Artist, again.cue"):
        (album / name).write_text(_SHEET.replace("image.flac", "Some Artist - My Album.flac"))
    _round(main_module)
    real = cue_sheet.read_cue_text

    def shut(path):
        raise PermissionError(13, "in use", str(path))
    monkeypatch.setattr(cue_sheet, "read_cue_text", shut)
    _round(main_module)
    monkeypatch.setattr(cue_sheet, "read_cue_text", real)
    said = [r.getMessage() for r in caplog.records if ".cue" in r.getMessage()]
    assert any("governs" in line for line in said) and any("waits for its cue sheet" in line for line in said)
    leaked = [(line, scrub_personal(line)) for line in said if re.search("Some Artist|My Album|again", scrub_personal(line))]
    assert not leaked, leaked


def test_the_page_gets_the_files_by_reason_and_folder_and_a_bundle_only_counts(
        cur, library, template, main_module, monkeypatch):
    for folder, n in (("Box/CD 1", 3), ("Box/CD 2", 2), (".", 1)):
        for i in range(n):
            _flac(template, library / folder / f"t{i}.flac", None, "Aurora")
    (library / "a.tak").write_bytes(b"tBaK")
    _round(main_module)
    page = settings_router.get_library_left_out()["reasons"]
    assert [(g["reason"], g["files"], [(f["folder"], f["files"], f["names"]) for f in g["folders"]]) for g in page] == [
        ("no_title", 6, [("", 1, ["t0.flac"]), ("Box/CD 1", 3, ["t0.flac", "t1.flac", "t2.flac"]),
                         ("Box/CD 2", 2, ["t0.flac", "t1.flac"])]),
        ("format", 1, [("", 1, ["a.tak"])])]
    assert all(f["place"] for g in page for f in g["folders"])
    monkeypatch.setattr(left_out, "FOLDERS_MAX", 1)
    monkeypatch.setattr(left_out, "NAMES_MAX", 1)
    cut, _format = settings_router.get_library_left_out()["reasons"]
    assert (cut["files"], cut["more_folders"], len(cut["folders"])) == (6, 2, 1)

    # what a support bundle reads (desktop/diag_bundle._library_state)
    for said in (str(settings_router._library_state()), str(asyncio.run(main_module.scan_status()))):
        assert "'no_title': 6" in said and "t0.flac" not in said and "Box" not in said


def test_the_list_is_not_in_the_owners_backup_and_its_delta_runs_twice(cur, scratch_dsn):
    import psycopg2
    from desktop import node_backup
    with psycopg2.connect(scratch_dsn) as conn:
        assert "library_left_out" in node_backup.excluded_tables(conn)
        assert "library_left_out" not in node_backup.own_tables(conn)
    cur.execute("INSERT INTO library_left_out VALUES ('/f', 'a.flac', 'sheet_empty', now())")
    cur.execute((node_backup.MIGRATIONS_DIR / "137_library_left_out.sql").read_text(encoding="utf-8"))
    cur.execute("SELECT count(*) FROM library_left_out")
    assert cur.fetchone()[0] == 1


def test_the_short_aif_is_an_aiff(cur, library, template, main_module):
    import subprocess
    path = library / "LP" / "01.aif"
    path.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(template), "-f", "aiff", "-write_id3v2", "1",
                    "-metadata", "title=One", "-metadata", "artist=Aurora", str(path)], check=True)
    assert _round(main_module)[0]["added"] == 1
    cur.execute("SELECT file_format::text, is_lossless, sample_rate FROM media_files")
    assert cur.fetchall() == [("AIFF", True, 44100)]
    from audio_analysis import EXACT_LENGTH_FORMATS
    assert ".aif" in EXACT_LENGTH_FORMATS


def test_a_fla_is_taken_by_what_it_holds(cur, library, template, main_module):
    """The suffix FLAC's first tools wrote is a Flash project's too: a FLAC under it comes in as any other, plays
    whole and is cut by its sheet; anything else stays on the list of what the scan does not read (SCAN-MORE-1)."""
    from mutagen.id3 import ID3, TIT2
    _flac(template, library / "LP" / "01.fla", "One", "Aurora", "LP", track=1)
    _flac(template, library / "LP" / "02.FLA", "Two", "Aurora", "LP", track=2)
    old = ID3()
    old.add(TIT2(encoding=3, text=["Not the title"]))
    old.save(library / "LP" / "02.FLA")                                                 # an ID3v2 before the FLAC
    _flac(template, library / "Image" / "whole.fla", "Whole", "Aurora", "Image")
    (library / "Image" / "whole.cue").write_text(
        'PERFORMER "Aurora"\nTITLE "Image"\nFILE "whole.fla" WAVE\n'
        '  TRACK 01 AUDIO\n    TITLE "First"\n    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n    TITLE "Second"\n    INDEX 01 00:01:00\n')
    (library / "LP" / "intro.fla").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(500))    # a Flash project
    (library / "LP" / "cut.fla").write_bytes(b"fL")
    result, _progress = _round(main_module)
    assert result["added"] == 4 and result["left_out"] == {"format": 1, "unreadable": 1}
    assert _list(cur) == {"LP/intro.fla": "format", "LP/cut.fla": "unreadable"}
    cur.execute("SELECT t.title, mf.file_format::text, mf.is_lossless, mf.sample_rate, mf.track_number, "
                "       mf.cue_start_seconds::float8 "
                "FROM media_files mf JOIN tracks t ON t.id = mf.track_id ORDER BY mf.file_path, mf.track_number")
    assert cur.fetchall() == [("First", "FLAC", True, 44100, 1, 0.0), ("Second", "FLAC", True, 44100, 2, 1.0),
                              ("One", "FLAC", True, 44100, 1, None), ("Two", "FLAC", True, 44100, 2, None)]
    from audio_analysis import check_whole, load_full_track_48k, ShortDecode
    whole = load_full_track_48k(str(library / "LP" / "02.FLA"))
    assert abs(len(whole) / 48000 - 3) < 0.05
    with pytest.raises(ShortDecode):
        check_whole(1.0, "x.fla", 3.0)
    assert _round(main_module)[0]["reread"] == 0
    assert not scanner.not_flac(str(library / "LP" / "gone.fla"))


def test_a_flash_project_beside_an_image_is_not_what_its_sheet_cuts(cur, library, template, main_module):
    """The sheet names the .wav the image was made of: by its stem, then as the folder's only audio, the image is the
    FLAC — never the project of the same name, which sorts before it."""
    flash = b"\xd0\xcf\x11\xe0" + bytes(500)
    for folder, named in (("Same", "whole.wav"), ("Only", "cd.wav")):
        _flac(template, library / folder / "whole.flac", "Whole", "Aurora", folder)
        (library / folder / "whole.fla").write_bytes(flash)
        (library / folder / "whole.cue").write_text(
            f'PERFORMER "Aurora"\nTITLE "{folder}"\nFILE "{named}" WAVE\n'
            '  TRACK 01 AUDIO\n    TITLE "First"\n    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n    TITLE "Second"\n    INDEX 01 00:01:00\n')
    result, _progress = _round(main_module)
    assert (result["added"], result["errors"]) == (4, 0)
    cur.execute("SELECT DISTINCT split_part(file_path, 'Music/', 2) FROM media_files ORDER BY 1")
    assert cur.fetchall() == [("Only/whole.flac",), ("Same/whole.flac",)]


def test_a_fla_still_being_copied_is_not_said(cur, library, main_module, monkeypatch):
    """A copier that lays the file out first gives a head of zeros: no FLAC, and no word on what it will be."""
    (library / "LP").mkdir()
    (library / "LP" / "a.fla").write_bytes(bytes(500))
    with monkeypatch.context() as busy:
        busy.setattr(left_out.file_stat, "writer_holds", lambda path: path.endswith("a.fla"))
        assert _round(main_module)[0]["left_out"] == {} and _list(cur) == {}
    _round(main_module)
    assert _list(cur) == {"LP/a.fla": "format"}             # nobody writes it now


def test_the_cover_in_a_fla_is_found_behind_an_id3_too(library, template):
    from covers import extract_embedded_cover
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import ID3, TIT2
    path = _flac(template, library / "LP" / "a.fla", "One", "Aurora")
    f, picture = FLAC(path), Picture()
    picture.type, picture.data = 3, b"the sleeve"
    f.add_picture(picture)
    f.save()
    assert extract_embedded_cover(path) == b"the sleeve"
    old = ID3()
    old.add(TIT2(encoding=3, text=["x"]))
    old.save(path)
    assert extract_embedded_cover(path) == b"the sleeve"


def test_a_link_out_of_the_library_is_not_opened_to_see_what_it_holds(cur, library, main_module, monkeypatch):
    (library / "LP").mkdir()
    (library / "LP" / "x.fla").symlink_to("/etc/hostname")
    monkeypatch.setattr(scanner, "link_admitted", lambda path: False)
    monkeypatch.setattr(scanner, "not_flac", lambda path: pytest.fail("opened"))
    assert _round(main_module)[0]["added"] == 0 and _list(cur) == {}


def test_the_formats_named_are_audio_alone_and_none_the_scan_takes():
    assert not left_out.OTHER_AUDIO & scanner.AUDIO_EXTENSIONS
    assert not left_out.OTHER_AUDIO & {".mp4", ".mkv", ".webm", ".avi", ".iso", ".jpg", ".png", ".pdf", ".log",
                                       ".txt", ".nfo", ".m3u", ".m3u8", ".cue", ".sfv", ".md5"}
    assert all(s.startswith(".") and s == s.lower() for s in left_out.OTHER_AUDIO)
