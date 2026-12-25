"""A path longer than Windows opens (backend/file_stat.openable, 2026-12-26).

Windows takes a path past 259 characters in its extended form alone, unless
an administrator switched long paths on. Box sets of classical music have
such paths, and the walk took a file it could list and not open for one gone
since: it was in no library, and nobody said so. Every road of a library's
file goes by one form now, which the walk and
`settings.translate_to_local_path` both give, and the catalogue keeps the
path as a person writes it.

Windows is a stand-in here: past its limits a plain path opens nothing, and
the extended form is the same path by `/proc/self/root`."""

import builtins
import io
import os
import sys
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

import covers  # noqa: E402
import cue_sheet  # noqa: E402
import file_stat  # noqa: E402
import library_watch  # noqa: E402
import scanner  # noqa: E402
from config import settings  # noqa: E402
from tests.test_library_reread_db import _flac, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401

WINDOWS = types.SimpleNamespace(platform="win32")
EXTENDED = "/proc/self/root"


@pytest.mark.parametrize("path, opened", [
    ("E:/Music/a.flac", "E:/Music/a.flac"),
    ("E:/Music/" + "x" * 300, "\\\\?\\E:\\Music\\" + "x" * 300),
    ("E:\\Music\\" + "x" * 300, "\\\\?\\E:\\Music\\" + "x" * 300),
    ("//nas/music/" + "x" * 300, "\\\\?\\UNC\\nas\\music\\" + "x" * 300),
    ("\\\\nas\\music\\" + "x" * 300, "\\\\?\\UNC\\nas\\music\\" + "x" * 300),
])
def test_the_form_windows_opens(monkeypatch, path, opened):
    monkeypatch.setattr(file_stat, "sys", WINDOWS)
    assert file_stat.openable(path) == opened
    assert file_stat.openable(opened) == opened
    assert file_stat.openable("\\\\?\\E:\\Music\\a.flac") == "E:\\Music\\a.flac"     # a long name's folder
    assert file_stat.spelled(opened).replace("\\", "/") == path.replace("\\", "/")
    monkeypatch.setattr(settings, "music_host_path", None)
    assert settings.translate_to_local_path(path) == opened
    assert settings.translate_to_host_path(opened) == path.replace("\\", "/")


def test_elsewhere_a_path_is_itself():
    assert file_stat.openable("/music/" + "x" * 300) == "/music/" + "x" * 300


@pytest.fixture
def short_sighted(library, monkeypatch):  # noqa: F811
    """The library on a launcher, whose stored path is the one it opens, on a
    machine that opens no path past Windows' limits but in the extended form."""
    monkeypatch.setattr(settings, "music_host_path", None)

    def openable(path):
        path = path.removeprefix(EXTENDED)
        return path if len(path) < file_stat._LONG else EXTENDED + path

    def limited(call, limit):
        def limited_call(path, *args, **kwargs):
            name = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
            if len(name) >= limit and not name.startswith(EXTENDED):
                raise FileNotFoundError(2, "The system cannot find the path specified", name)
            return call(path, *args, **kwargs)
        return limited_call

    monkeypatch.setattr(file_stat, "openable", openable)
    monkeypatch.setattr(file_stat, "spelled", lambda path: path.removeprefix(EXTENDED))
    monkeypatch.setattr(os, "scandir", limited(os.scandir, 248))
    monkeypatch.setattr(os, "listdir", limited(os.listdir, 248))
    for call in ("stat", "lstat", "open"):
        monkeypatch.setattr(os, call, limited(getattr(os, call), 260))
    for module in (builtins, io):           # Path.open takes io's
        monkeypatch.setattr(module, "open", limited(open, 260))
    return library


def _make_folder(library, length: int, letter: str) -> Path:
    """A folder of `library` whose own path is `length` characters."""
    folder = library
    while len(str(folder)) < length - 1:
        folder /= letter * min(60, length - 1 - len(str(folder)))
    return Path(EXTENDED + str(folder))


@pytest.fixture
def long_library(short_sighted, template):  # noqa: F811
    """A name that crosses the limit in a folder under it, a folder past it
    with its sleeve, an image past it whose sheet is under it, and a sheet
    past it whose image is under it."""
    crossing = _make_folder(short_sighted, 230, "a")
    past = _make_folder(short_sighted, 300, "b")
    image, sheet = _make_folder(short_sighted, 236, "c"), _make_folder(short_sighted, 236, "d")
    _flac(template, crossing / ("One " + "x" * 40 + ".flac"), "One", "Aurora", "Crossing")
    _flac(template, crossing / "2.flac", "Two", "Aurora", "Crossing")
    _picture(crossing / ("cover " + "s" * 40 + ".jpg"))
    _flac(template, past / "1.flac", "Three", "Boreas", "Past")
    _picture(past / "folder.jpg")
    _flac(template, image / ("Live " + "z" * 40 + ".flac"), None, None)
    (image / "L.cue").write_text(_sheet("Live " + "z" * 40 + ".flac", "Live"))
    _flac(template, sheet / "i.flac", None, None)
    (sheet / LONG_SHEET).write_text(_sheet("i.flac", "Studio"))
    return short_sighted


def _picture(path: Path) -> None:
    from PIL import Image
    with open(path, "wb") as f:
        Image.effect_noise((400, 400), 90).convert("RGB").save(f, "JPEG")


LONG_SHEET = "Studio " + "s" * 40 + ".cue"


def _sheet(image: str, album: str) -> str:
    return (f'PERFORMER "Aurora"\nTITLE "{album}"\nFILE "{image}" WAVE\n'
            f'  TRACK 01 AUDIO\n    TITLE "First {album}"\n    INDEX 01 00:00:00\n'
            f'  TRACK 02 AUDIO\n    TITLE "Second {album}"\n    INDEX 01 00:01:00\n')


def _scan():
    walk = scanner.LibraryScanner()
    return walk, walk.scan_and_import()


def test_a_file_of_a_long_path_is_in_the_library_by_every_road(cur, long_library):  # noqa: F811
    walk, result = _scan()
    assert (result["added"], result["errors"], result["unread"]) == (7, 0, 0)
    cur.execute("SELECT id, file_path, cue_start_seconds FROM media_files ORDER BY file_path")
    rows = cur.fetchall()
    assert all(path.startswith(str(long_library) + "/") for _, path, _ in rows)     # as a person writes it
    assert sum(len(path) > 260 for _, path, _ in rows) == 4
    assert sorted(start for *_, start in rows if start is not None) == [0.0, 0.0, 1.0, 1.0]
    for _, path, _ in rows:
        with open(settings.translate_to_local_path(path), "rb") as f:
            assert f.read(4) == b"fLaC"

    past = next(id_ for id_, path, _ in rows if "/bbb" in path)
    import database
    for id_ in (past, next(id_ for id_, path, _ in rows if path.endswith("/2.flac"))):
        covers.look_on_disk(database.get_db_context, id_)
        cur.execute("SELECT source_path FROM covers c JOIN media_files mf ON mf.cover_id = c.id WHERE mf.id = %s",
                    (id_,))
        assert cur.fetchone()[0].startswith(str(long_library) + "/")

    again, result = _scan()
    assert result["added"] == 0
    plan = scanner.plan_prune(scopes=again.last_scopes, disk_paths=again.last_disk_paths,
                              unread=again.last_unread, uncut=again.last_uncut)
    assert plan["file_ids"] == [] and plan["away"] == 0

    # the yes to a plan looks for itself, and finds them there; the slices' sheet too
    ids = [id_ for id_, *_ in rows]
    slices = {id_ for id_, _, start in rows if start is not None}
    missing, uncut = scanner._still_missing(ids, slices, {"kept_unread": 0})
    assert (missing, uncut) == ([], {})

    os.unlink(settings.translate_to_local_path(next(path for id_, path, _ in rows if id_ == past)))
    missing, _ = scanner._still_missing(ids, slices, {"kept_unread": 0})
    assert missing == [past]

    # a sheet that gives no track any more is read, not unread
    (_make_folder(long_library, 236, "d") / LONG_SHEET).write_text('FILE "i.flac" WAVE\n')
    _, uncut = scanner._still_missing(ids, slices, {"kept_unread": 0})
    assert uncut.keys() == {id_ for id_, path, _ in rows if path.endswith("/i.flac")}


def test_an_unread_sheet_is_beside_its_image_under_either_form(long_library):
    folder = _make_folder(long_library, 236, "c")
    image = Path(file_stat.openable(str(folder).removeprefix(EXTENDED) + "/Live " + "z" * 40 + ".flac"))
    sheet = Path(str(folder).removeprefix(EXTENDED) + "/L.cue")
    assert str(image).startswith(EXTENDED) and not str(sheet).startswith(EXTENDED)
    assert scanner._sheet_waits([image], [sheet], [])(image, False) == [sheet]
    assert scanner._sheet_waits([image], [], [sheet])(image, True) == [sheet]
    assert cue_sheet.build_cue_map([sheet], lambda p: p.suffix == ".flac").images.keys() == {str(image)}


def test_a_long_folder_that_arrives_is_seen(long_library):
    """A folder Windows' watch names is known for one, whatever its length."""
    said = []
    watch = object.__new__(library_watch._ReadDirectoryChanges)
    watch.on_dirty = lambda path, whole: said.append((path, whole))
    folder = str(_make_folder(long_library, 300, "b")).removeprefix(EXTENDED)
    watch._event(1, folder)              # FILE_ACTION_ADDED
    assert said == [(folder, True)]
