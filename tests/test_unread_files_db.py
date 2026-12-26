"""The files of the library that cannot be analysed as they are (UNREAD-FILES-1,
B-673): a file a walk does not find is away by itself, beside its copy's other
files; a renamed file keeps its row; and the Library's figures count what this
node can still do. Until 2026-12-26 five files a tagger had renamed kept the
analysis of five tracks to rows whose files were gone: each run tried them,
"could not be read" stood for ever, and done never reached the total.

Real FLAC files and the scan queue as the Library drives it, on the module's
scratch database (test_scan_unreachable's fixtures). What the passes mark is
test_decode_gate_db's."""

import ast
import asyncio
import errno
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("mutagen")

import library_root  # noqa: E402
import not_analysed  # noqa: E402
import scanner  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from tests.test_scan_unreachable import (_also_on_a_compilation, _analyse, _away, _elected, _flac,  # noqa: E402,F401
                                         _move, _owned_file, _queued, _remove_away, _rescan, _scan, cur, library, main_module)

pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg", "fpcalc"], capture_output=True).returncode, reason="no ffmpeg or no fpcalc")

TITLES = ("Carrier", "Relay", "Ballast", "Tideline", "Undertow")
DONE = {"embeddings": False, "features": False, "instruments": False}
TO_DO = {"embeddings": True, "features": True, "instruments": True}


@pytest.fixture(scope="module")
def masters(tmp_path_factory):
    """Five tracks of one album, made once: each its own noise."""
    folder = tmp_path_factory.mktemp("masters") / "Pulse Archive"
    for n, title in enumerate(TITLES, 1):
        _flac(folder / f"0{n}.flac", n, title, track=n)
    return folder


@pytest.fixture
def album(cur, library, masters, main_module, monkeypatch):
    """That album in the library, scanned."""
    for table in ("analysis_sources", "embeddings", "audio_features", "track_instruments", "artists"):
        cur.execute(f"DELETE FROM {table}")
    folder = library / "Ostrava Unit" / "Pulse Archive"
    shutil.copytree(masters, folder)
    _scan(main_module, monkeypatch, False)
    return folder


def _tag(path: Path, **tags):
    from mutagen.flac import FLAC
    f = FLAC(path)
    for k, v in tags.items():
        f[k] = v
    f.save()


def _rows(cur) -> dict:
    """{file name: (row id, title, away by itself, the reason it carries)}"""
    cur.execute("SELECT regexp_replace(mf.file_path, '^.*/', ''), mf.id, t.title, mf.absent_since IS NOT NULL, "
                "mf.unread::text FROM media_files mf JOIN tracks t ON t.id = mf.track_id ORDER BY mf.file_path")
    return {name: tuple(rest) for name, *rest in cur.fetchall()}


def _ids(cur) -> dict:
    return {title: i for i, title, _away, _why in _rows(cur).values()}


def _gone(cur) -> list:
    return [name for name, (_i, _t, away, _w) in _rows(cur).items() if away]


def _listen(cur, title, times) -> None:
    cur.execute("INSERT INTO listening_history (track_id, media_file_id, started_at, completed) "
                "SELECT t.id, mf.id, now(), true FROM generate_series(1, %s), tracks t "
                "JOIN media_files mf ON mf.track_id = t.id WHERE t.title = %s", (times, title))


def _listens(cur) -> dict:
    cur.execute("SELECT t.title, count(*) FROM listening_history lh JOIN tracks t ON t.id = lh.track_id GROUP BY 1")
    return dict(cur.fetchall())


def _figures(main_module) -> tuple:
    stats = main_module.library_figures()
    return (stats["analysable_tracks"], stats["tracks_with_embeddings"], stats["tracks_with_features"],
            stats["tracks_with_instruments"], stats["not_analysed"])


def _as_before(monkeypatch):
    """The scan of the release before: a new name is a new file, and a file
    gone beside others keeps its state."""
    monkeypatch.setattr(scanner, "_follow_renames", lambda *a: ([], set()))
    monkeypatch.setattr(scanner, "set_aside_missing", lambda *a, **kw: (0, 0))


# -- the laptop's case, end to end ---------------------------------------------

def test_two_names_of_a_track_in_one_copy_end_with_the_one_that_is_here(
        cur, main_module, album, monkeypatch):
    """The laptop's case: an album analysed, its files renamed, scanned by the
    release before — each track has two rows in one copy, the one that is gone
    holding the analysis. The next "Scan for new" alone puts it right."""
    for title in TITLES:
        _analyse(cur, title)
    with monkeypatch.context() as m:
        _as_before(m)
        for f in sorted(album.iterdir()):
            f.rename(album / f"{f.stem} - renamed.flac")
        _scan(main_module, m, False)
    assert len(_rows(cur)) == 10
    assert all(" - renamed" not in _elected(cur, t) for t in TITLES)       # what was found on the laptop

    state = _scan(main_module, monkeypatch, False)

    assert (state["result"]["added"], state["result"]["files_away"]) == (0, 5)
    assert state["progress"].endswith(" — 5 files were not found: see Away")
    assert _gone(cur) == [f"0{n}.flac" for n in range(1, 6)] and _away(cur) == []
    for title in TITLES:
        assert " - renamed" in _elected(cur, title)
        assert _queued(cur, title) == DONE                                  # nothing is computed again
    assert _figures(main_module) == (5, 5, 5, 5, {"gone": 5})
    away = settings_router._library_state()["away"]
    assert away == {"albums": 0, "copies": 0, "files": 5}
    assert _away_words(away) == "5 files away"

    _remove_away(main_module)

    assert list(_rows(cur)) == [f"0{n} - renamed.flac" for n in range(1, 6)]
    assert _figures(main_module) == (5, 5, 5, 5, {})
    assert settings_router._library_state()["away"] == {"albums": 0, "copies": 0, "files": 0}


def _away_words(away: dict) -> str:
    import json
    from tests import test_library_screen_js as screen
    if screen.NODE is None:
        pytest.skip("node not installed")
    out = subprocess.run([screen.NODE, "-e", screen.AWAY % {"away": screen.AWAY_WORDS, "cases": json.dumps([away])}],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)[0]


# -- a file that is away -------------------------------------------------------

def test_a_file_that_is_gone_is_away_until_a_walk_meets_it(cur, main_module, album, monkeypatch, tmp_path):
    _analyse(cur, "Carrier")
    ids = _ids(cur)
    _move(album / "02.flac", tmp_path / "02.flac")
    state = _scan(main_module, monkeypatch, False)

    assert state["progress"].endswith(" — 1 file was not found: see Away") and state["prune_plan"] is None
    assert _gone(cur) == ["02.flac"] and _away(cur) == []
    assert _queued(cur, "Relay") == {k: False for k in DONE}                # not tried for ever
    assert _figures(main_module)[0] == 4
    assert not_analysed.counts() == {"gone": 1}
    (group,) = not_analysed.listed()
    assert (group["reason"], group["files"]) == ("gone", 1)
    assert group["folders"][0]["names"] == ["02.flac"]

    _move(tmp_path / "02.flac", album / "02.flac")
    state = _scan(main_module, monkeypatch, False)

    assert (state["result"]["added"], _gone(cur), _ids(cur)) == (0, [], ids)
    assert _queued(cur, "Relay") == TO_DO and _figures(main_module)[0] == 5
    assert not_analysed.counts() == {}


def _the_folder_is_refused(m, main_module, library, album):
    real = os.scandir

    def scandir(path="."):
        if os.fspath(path) == str(album):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path)
    m.setattr(scanner.os, "scandir", scandir)
    return {}


def _after_the_walk(m, then):
    real = scanner.LibraryScanner.find_audio_files

    def walk(self, *a, **kw):
        out = real(self, *a, **kw)
        then()
        return out
    m.setattr(scanner.LibraryScanner, "find_audio_files", walk)


def _the_share_goes_mid_scan(m, main_module, library, album):
    _after_the_walk(m, lambda: library.rename(library.with_name("unmounted")))
    return {}


def _the_share_does_not_answer(m, main_module, library, album):
    library.rename(library.with_name("unmounted"))
    return {}


def _cancelled(m, main_module, library, album):
    _after_the_walk(m, lambda: main_module._scan_state.update(cancel_requested=True))
    return {}


def _cancelled_as_the_walk_ended(m, main_module, library, album):
    """Every file was met; the owner stopped what follows it."""
    real = scanner.LibraryScanner.keep_left_out

    def stopped(self, **kw):
        main_module._scan_state.update(cancel_requested=True)
        return real(self, **kw)
    m.setattr(scanner.LibraryScanner, "keep_left_out", stopped)
    return {}


def _another_folder_alone(m, main_module, library, album):
    from config import settings
    return {"scopes": {f"{settings.music_host_path}/Ostrava Unit/Second": True}}


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("unseen", [_the_folder_is_refused, _the_share_goes_mid_scan, _the_share_does_not_answer,
                                    _cancelled, _cancelled_as_the_walk_ended, _another_folder_alone])
def test_a_walk_that_did_not_see_a_folder_marks_no_file_gone(
        cur, library, main_module, album, monkeypatch, unseen, prune):
    """The folder refused, the share away before the scan or gone under it, a
    scan cancelled, another folder walked alone: none of them looked, so
    02.flac — it is gone — keeps its state, until a scan that did look. By
    the walk's own word: the look before the mark, which may keep it too, is
    left out here."""
    _flac(library / "Ostrava Unit" / "Second" / "01.flac", 9, "Offcut", album="Second")
    _scan(main_module, monkeypatch, False)
    (album / "02.flac").unlink()
    from canon import post_import
    with monkeypatch.context() as m:
        m.setattr(post_import, "run", lambda *a, **kw: None)
        m.setattr(scanner, "_looked_again", lambda missing_ids: missing_ids)
        main_module.request_scan(prune=prune, **unseen(m, main_module, library, album))
        main_module._scan_thread.join()
        assert _gone(cur) == [] and _away(cur) == []
        assert main_module._scan_state["prune_plan"] is None

    if library.with_name("unmounted").exists():
        library.with_name("unmounted").rename(library)
    main_module._scan_state["cancel_requested"] = False
    assert scanner.folder_unreachable(library_root.given()[0]["path"]) is False
    _scan(main_module, monkeypatch, False)
    assert _gone(cur) == ["02.flac"]


def test_a_scan_cut_at_a_number_of_files_says_nothing_of_the_rest(cur, main_module, album, monkeypatch):
    """`limit` meets so many files: what it did not meet is neither gone nor
    renamed, though a new name has the tags of one it did not reach."""
    before = _rows(cur)
    shutil.copy(album / "05.flac", album / "00.flac")
    walk = scanner.LibraryScanner()
    whole = walk.find_audio_files

    def the_new_name_first(limit, **asked):     # a directory has no order of its own
        found, cues, unread = whole(**asked)
        return sorted(found)[:limit], cues, unread
    monkeypatch.setattr(walk, "find_audio_files", the_new_name_first)
    walk.scan_and_import(limit=1)
    assert walk.last_disk_paths is None
    after = _rows(cur)
    assert {n: after[n] for n in before} == before and "00.flac" in after


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("missed", ["a file", "a copy"])
def test_a_file_that_is_there_again_when_the_walk_ends_is_not_marked(
        cur, library, main_module, album, monkeypatch, tmp_path, missed, prune):
    """A tagger writes a file anew, a copy ends, while the walk goes on: the
    disk is asked again right before the mark. The file keeps its state, and
    its copy too, though none of its files was met."""
    _flac(library / "Ostrava Unit" / "Second" / "one.flac", 9, "Offcut", album="Second")
    _scan(main_module, monkeypatch, False)
    missing = ("02.flac",) if missed == "a file" else tuple(f"0{n}.flac" for n in range(1, 6))
    for name in missing:
        (album / name).rename(tmp_path / name)
    with monkeypatch.context() as m:
        _after_the_walk(m, lambda: (tmp_path / "02.flac").exists() and (tmp_path / "02.flac").rename(album / "02.flac"))
        state = _scan(main_module, m, prune)
    assert _away(cur) == [] and _gone(cur) == [n for n in missing if n != "02.flac"]
    if prune:
        plan = state.get("prune_plan")
        assert (plan["counts"]["files"] if plan else 0) == len(missing) - 1


def test_a_folder_that_cannot_be_asked_again_marks_nothing(cur, main_module, album, monkeypatch):
    (album / "02.flac").unlink()
    with monkeypatch.context() as m:
        m.setattr(scanner._DiskNow, "listing", lambda self, parts: None)
        _scan(main_module, m, False)
        assert _gone(cur) == []
    _scan(main_module, monkeypatch, False)
    assert _gone(cur) == ["02.flac"]


def test_marking_and_clearing_a_file_wakes_no_work_beyond_its_track(
        cur, library, main_module, album, monkeypatch, tmp_path):
    """One track elected again, the one the file is of, and only where it has
    another file; no content of the library moved, so no artist is due to the
    canon (canon.content.canonicalize_pending reads owned_files.content_at)."""
    from canon import identity
    _also_on_a_compilation(library, album / "02.flac")
    _scan(main_module, monkeypatch, False)
    cur.execute("SELECT id::text FROM tracks WHERE title = 'Relay'")
    (relay,) = cur.fetchone()
    cur.execute("SELECT id, content_at, content_at FROM media_files ORDER BY id")
    content = cur.fetchall()
    cur.execute("UPDATE artists SET last_mb_sync = now()")

    def due():
        cur.execute("SELECT count(*) FROM artists a JOIN track_artists ta ON ta.artist_id = a.id "
                    "JOIN owned_files f ON f.track_id = ta.track_id WHERE f.content_at > a.last_mb_sync")
        return cur.fetchone()[0]
    assert due() == 0

    elected = []
    for module in (scanner, identity):
        real = module.elect_analysis_source
        monkeypatch.setattr(module, "elect_analysis_source",
                            lambda db, track, _real=real: (elected.append(str(track)), _real(db, track))[1])
    for name in ("02.flac", "03.flac"):         # Ballast has no other file to choose
        _move(album / name, tmp_path / name)
    _scan(main_module, monkeypatch, False)
    assert _gone(cur) == ["02.flac", "03.flac"]
    assert set(elected) == {relay} and "Compilation" in _elected(cur, "Relay")

    elected.clear()
    for name in ("02.flac", "03.flac"):
        _move(tmp_path / name, album / name)
    _scan(main_module, monkeypatch, False)
    assert _gone(cur) == [] and set(elected) <= {relay} and "Pulse Archive" in _elected(cur, "Relay")
    cur.execute("SELECT id, content_at, content_at FROM media_files ORDER BY id")
    assert cur.fetchall() == content and due() == 0


def test_a_copy_that_returns_without_a_file_leaves_that_file_away(
        cur, library, main_module, album, monkeypatch, tmp_path):
    """The copy's mark goes with the first of its files a walk meets; the ones
    it did not meet are away by their own, and another copy is the source."""
    _also_on_a_compilation(library, album / "02.flac")
    _scan(main_module, monkeypatch, False)
    ids = _ids(cur)
    _move(album, tmp_path / "card" / "Pulse Archive")
    _scan(main_module, monkeypatch, False)
    assert _away(cur) == ["Pulse Archive"] and _gone(cur) == []
    assert _figures(main_module)[4] == {}       # a copy away whole is the Away row's

    def away_alone():
        cur.execute("SELECT file_path FROM media_files WHERE absent_since IS NOT NULL ORDER BY 1")
        return [p.rsplit("/", 2)[-2:] for (p,) in cur.fetchall()]
    cur.execute("SELECT file_path FROM media_files WHERE file_path LIKE '%/Pulse Archive/01.flac'")
    assert scanner._mark_present({cur.fetchone()[0]}) == 1          # a walk cut at one file met it alone
    assert _away(cur) == [] and away_alone() == [["Pulse Archive", f"0{n}.flac"] for n in (2, 3, 4, 5)]

    _move(tmp_path / "card" / "Pulse Archive", album)
    (album / "02.flac").unlink()
    (album / "03.flac").rename(album / "03 - Ballast.flac")
    _scan(main_module, monkeypatch, False)

    assert _away(cur) == [] and away_alone() == [["Pulse Archive", "02.flac"]]
    assert "Compilation" in _elected(cur, "Relay")
    assert _rows(cur)["03 - Ballast.flac"][0] == ids["Ballast"]


def test_the_away_question_takes_a_file_only_while_it_is_still_missing(
        cur, main_module, album, monkeypatch, tmp_path):
    """Remove, a yes: the file's row goes, its copy and the others stay; one
    that came back between the scan and the yes stays."""
    for name in ("02.flac", "03.flac"):
        _move(album / name, tmp_path / name)
    _scan(main_module, monkeypatch, False)
    _move(tmp_path / "03.flac", album / "03.flac")

    plan = _remove_away(main_module)

    assert (plan["counts"]["copies"], plan["counts"]["files_away"]) == (0, 2)
    assert list(_rows(cur)) == ["01.flac", "03.flac", "04.flac", "05.flac"]
    cur.execute("SELECT count(*) FROM album_variants")
    assert cur.fetchone() == (1,)


def test_a_rescan_asks_about_a_file_that_is_gone_and_marks_it(cur, main_module, album, monkeypatch):
    """The Rescan's question is as it was; a Keep leaves the file away, not
    counted as work and not tried."""
    (album / "02.flac").unlink()
    state = _rescan(main_module, monkeypatch)
    plan = state["prune_plan"]
    assert (plan["counts"]["files"], plan["counts"]["copies"], plan["counts"]["away"]) == (1, 0, 0)
    asyncio.run(main_module.scan_prune(plan_id=plan["id"], remove=False))
    assert _gone(cur) == ["02.flac"] and _queued(cur, "Relay") == {k: False for k in DONE}


# -- a file renamed where it lies ----------------------------------------------

def test_a_renamed_file_keeps_its_row_and_all_that_names_it(cur, main_module, album, monkeypatch, scratch_dsn):
    from playback.queue import QueueItem, rebind_origins
    for title in TITLES:
        _analyse(cur, title)
    ids = _ids(cur)
    cur.execute("SELECT file_path, track_id::text FROM media_files WHERE id = %s", (ids["Relay"],))
    path, track = cur.fetchone()
    slot = QueueItem(track_id=track, media_file_id=ids["Relay"], title="",
                     source={"kind": "file", "path": path, "format": "FLAC"})
    listener = psycopg2.connect(scratch_dsn)
    listener.autocommit = True
    listener.cursor().execute("LISTEN sautium_files_removed")
    for f in sorted(album.iterdir()):
        f.rename(album / f"{f.stem} - renamed.flac")

    state = _scan(main_module, monkeypatch, False)

    assert (state["result"]["added"], state["result"]["files_away"]) == (0, 0)
    assert _ids(cur) == ids and all(" - renamed" in name for name in _rows(cur))
    assert all(_queued(cur, t) == DONE for t in TITLES)
    assert _figures(main_module) == (5, 5, 5, 5, {})
    # a round trip: every notice committed before it is here, which a bare poll() may miss
    listener.cursor().execute("SELECT 1")
    assert [n.channel for n in listener.notifies] == ["sautium_files_removed"]
    listener.close()
    (moved,) = rebind_origins([slot])
    assert moved["source"]["path"].endswith("/02 - renamed.flac")


@pytest.mark.parametrize("away", [False, True], ids=["just gone", "away already"])
def test_a_file_renamed_and_retitled_is_told_by_its_place_and_its_print(cur, main_module, album, monkeypatch, tmp_path,
                                                                        away):
    """A tagger writes the title and the name together: the number says which
    file it was, the print of that file's analysis that it is it."""
    _analyse(cur, "Relay")
    _listen(cur, "Relay", 3)
    ids = _ids(cur)
    _move(album / "02.flac", tmp_path / "02.flac")
    if away:
        _scan(main_module, monkeypatch, False)
        assert _gone(cur) == ["02.flac"]
    _move(tmp_path / "02.flac", album / "02 - Handover.flac")
    _tag(album / "02 - Handover.flac", title="Handover")
    _scan(main_module, monkeypatch, False)
    assert _rows(cur)["02 - Handover.flac"][:3] == (ids["Relay"], "Handover", False)
    assert len(_rows(cur)) == 5 and _listens(cur) == {"Handover": 3} and _queued(cur, "Handover") == DONE


@pytest.mark.parametrize("state", ["just gone", "away already", "never analysed", "no print"])
def test_a_song_put_in_a_gone_files_place_takes_nothing_of_it(cur, main_module, album, monkeypatch, state):
    """The same folder, number, format and length: another song all the same.
    The one that is gone keeps its row, its title and its listens in Away."""
    import provenance
    if state != "never analysed":
        _analyse(cur, "Relay")
    _listen(cur, "Relay", 7)
    ids = _ids(cur)
    (album / "02.flac").unlink()
    if state == "away already":
        _scan(main_module, monkeypatch, False)
    _flac(album / "Night Bus.flac", 77, "Night Bus", artist="Somebody Else", track=2)
    if state == "no print":
        monkeypatch.setattr(provenance, "chromaprint_file", lambda *a: None)
    outcome = _scan(main_module, monkeypatch, False)["result"]
    assert (outcome["added"], outcome["files_away"]) == (1, 0 if state == "away already" else 1)
    rows = _rows(cur)
    assert rows["02.flac"][:3] == (ids["Relay"], "Relay", True) and rows["Night Bus.flac"][1:3] == ("Night Bus", False)
    assert _listens(cur) == {"Relay": 7}


def _printed_for_renames(m) -> list:
    """The names a print is made of to follow a rename; the re-link makes its own."""
    import provenance
    made, real, follow = [], provenance.chromaprint_file, scanner._follow_renames

    def within(*a):
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(provenance, "chromaprint_file",
                          lambda path, *cue: (made.append(os.path.basename(path)), real(path, *cue))[1])
            return follow(*a)
    m.setattr(scanner, "_follow_renames", within)
    return made


def test_a_print_is_made_only_of_a_file_its_place_alone_speaks_for(cur, main_module, album, monkeypatch):
    for title in ("Relay", "Ballast"):
        _analyse(cur, title)
    made = _printed_for_renames(monkeypatch)
    (album / "02.flac").rename(album / "Relay.flac")                 # told by its title and artist
    (album / "03.flac").rename(album / "Third.flac")                 # by its place, and analysed
    _tag(album / "Third.flac", title="Third")
    (album / "04.flac").rename(album / "Fourth.flac")                # by its place, with nothing to compare
    _tag(album / "Fourth.flac", title="Fourth")
    _flac(album / "09.flac", 9, "Offcut", track=9)                   # new
    outcome = _scan(main_module, monkeypatch, False)["result"]
    assert made == ["Third.flac"]
    assert (outcome["added"], outcome["files_away"]) == (2, 1) and _gone(cur) == ["04.flac"]


def _cancelled_between_the_prints(m, main_module):
    import provenance
    real, made = provenance.chromaprint_file, []

    def cancelled_under_it(path, *cue):
        made.append(path)
        main_module._scan_state.update(cancel_requested=True)
        return real(path, *cue)
    m.setattr(provenance, "chromaprint_file", cancelled_under_it)
    return made


def _cancelled_while_the_tags_are_read(m, main_module):
    """After the second file's; what was read is imported all the same."""
    real, read = scanner.tqdm, []

    def tags(files, **kw):
        for f in files:
            if len(read) == 2:
                main_module._scan_state.update(cancel_requested=True)
            read.append(f)
            yield f
    m.setattr(scanner, "tqdm", lambda files=None, **kw: (tags if kw.get("desc") == "Extracting metadata" else real)(
        files, **kw))
    return [1]


@pytest.mark.parametrize("cancelled", [_cancelled_between_the_prints, _cancelled_while_the_tags_are_read])
def test_a_cancelled_scan_leaves_the_names_it_did_not_compare_for_the_next(cur, main_module, album, monkeypatch,
                                                                           cancelled):
    """One imported as new could take no row after: its listens would stay on
    a file that is gone."""
    for title in TITLES[:3]:
        _analyse(cur, title)
        _listen(cur, title, 2)
    before = _rows(cur)
    for n in (1, 2, 3):
        (album / f"0{n}.flac").rename(album / f"N{n}.flac")
        _tag(album / f"N{n}.flac", title=f"New {n}")
    monkeypatch.setattr(scanner, "usable_cores", lambda: 1)
    with monkeypatch.context() as m:
        made = cancelled(m, main_module)
        _scan(main_module, m, False)
    main_module._scan_state["cancel_requested"] = False
    assert len(made) == 1 and _rows(cur) == before
    _scan(main_module, monkeypatch, False)
    after = _rows(cur)
    assert {after[f"N{n}.flac"][0] for n in (1, 2, 3)} == {before[f"0{n}.flac"][0] for n in (1, 2, 3)}
    assert _listens(cur) == {f"New {n}": 2 for n in (1, 2, 3)} and _gone(cur) == []


def test_a_row_that_waits_in_away_does_not_stand_in_a_later_renames_way(cur, main_module, album, monkeypatch):
    """The laptop's library: the old name's row is away, and the file is
    renamed once more. The row the walk was the first to miss is its."""
    _analyse(cur, "Relay")
    with monkeypatch.context() as m:
        _as_before(m)
        (album / "02.flac").rename(album / "02 - Relay.flac")
        _scan(main_module, m, False)
    _scan(main_module, monkeypatch, False)
    before = _rows(cur)
    assert _gone(cur) == ["02.flac"]
    for name in ("02. Relay.flac", "Relay.flac"):
        next(album.glob("02*Relay.flac")).rename(album / name)
        outcome = _scan(main_module, monkeypatch, False)["result"]
        assert (outcome["added"], outcome["files_away"]) == (0, 0)
        assert _rows(cur)[name][0] == before["02 - Relay.flac"][0] and _gone(cur) == ["02.flac"]
    assert _queued(cur, "Relay") == DONE


def test_a_flat_folder_renamed_whole_is_not_compared_each_with_each(cur, album, monkeypatch):
    """Of 300 files of one length each new name is held against its own row
    alone, and a Cancel is heard before the first."""
    cur.execute("SELECT mf.track_id, mf.album_variant_id, av.directory_path, mf.file_format::text FROM media_files mf "
                "JOIN album_variants av ON av.id = mf.album_variant_id LIMIT 1")
    track, variant, folder, fmt = cur.fetchone()
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, is_lossless, sample_rate, "
                "bit_depth, channels, duration_seconds, raw_track_name, raw_artist, disc_number, track_number) "
                "SELECT %s, %s, %s || '/old ' || i || '.flac', 'FLAC', true, 44100, 16, 2, 100, 'Song ' || i, "
                "'Somebody', 1, 100 + i FROM generate_series(1, 300) i", (track, variant, folder))
    new = [(folder, {"file_path": f"{folder}/new {i}.flac", "file_format": fmt, "sample_rate": 44100, "bit_depth": 16,
                     "channels": 2, "duration_seconds": 100.2, "title": f"Song {i}", "artist": "Somebody",
                     "disc_number": 1, "track_number": 100 + i}) for i in range(1, 301)]
    names = {md["file_path"] for _folder, md in new}
    compared, real = [], scanner._one_length
    monkeypatch.setattr(scanner, "_one_length", lambda md, row: (compared.append(1), real(md, row))[1])
    assert scanner._follow_renames(new, set(), None, lambda: True) == ([], names) and compared == []
    assert scanner._follow_renames(new, set()) == (sorted(names), set())
    assert len(compared) == 300


def test_two_that_could_be_it_are_neither(cur, main_module, album, monkeypatch):
    """Two files gone that are alike by every word, one new name: which of them
    it was nobody can say, so it is a new file and both are away. And two new
    names for one that is gone."""
    shutil.copy(album / "01.flac", album / "01 (copy).flac")
    _scan(main_module, monkeypatch, False)
    before = _rows(cur)
    shutil.move(album / "01.flac", album / "Carrier.flac")
    (album / "01 (copy).flac").unlink()
    shutil.move(album / "02.flac", album / "Relay.flac")
    shutil.copy(album / "Relay.flac", album / "Relay 2.flac")
    state = _scan(main_module, monkeypatch, False)
    assert (state["result"]["added"], state["result"]["files_away"]) == (3, 3)
    after = _rows(cur)
    assert {after[n][0] for n in ("Carrier.flac", "Relay.flac", "Relay 2.flac")}.isdisjoint(
        {row[0] for row in before.values()})


@pytest.mark.parametrize("other", ["length", "place and title", "folder"])
def test_another_file_is_not_a_renamed_one(cur, library, main_module, album, monkeypatch, other):
    _analyse(cur, "Relay")
    ids = _ids(cur)
    (album / "02.flac").rename(album / "new.flac")
    if other == "length":
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(album / "new.flac"), "-t", "12", "-map_metadata",
                        "0", str(album / "shorter.flac")], check=True)
        (album / "new.flac").unlink()
    elif other == "place and title":
        _tag(album / "new.flac", title="Coda", tracknumber="9")
    else:
        _move(album / "new.flac", library / "Ostrava Unit" / "Elsewhere" / "new.flac")
    state = _scan(main_module, monkeypatch, False)
    assert (state["result"]["added"], state["result"]["files_away"]) == (1, 1)
    assert _rows(cur)["02.flac"][0] == ids["Relay"] and _gone(cur) == ["02.flac"]


def test_a_slice_of_an_image_is_no_renamed_file(cur, main_module, album):
    """A slice is its sheet's: it takes no file's row, whatever it says."""
    (album / "02.flac").unlink()
    cur.execute("SELECT av.directory_path, mf.raw_track_name, mf.raw_artist, mf.track_number, mf.duration_seconds, "
                "mf.sample_rate, mf.bit_depth, mf.channels, mf.file_format::text FROM media_files mf "
                "JOIN album_variants av ON av.id = mf.album_variant_id WHERE mf.file_path LIKE '%%/02.flac'")
    folder, title, artist, number, seconds, rate, depth, channels, fmt = cur.fetchone()
    said = {"file_path": f"{folder}/image.flac", "title": title, "artist": artist, "track_number": number,
            "duration_seconds": seconds, "sample_rate": rate, "bit_depth": depth, "channels": channels,
            "file_format": fmt}
    met = {f"{folder}/0{n}.flac" for n in (1, 3, 4, 5)}
    before = _rows(cur)
    assert scanner._follow_renames([(folder, {**said, "cue_start_seconds": 0.0})], met) == ([], set())
    assert _rows(cur) == before
    assert scanner._follow_renames([(folder, said)], met) == ([f"{folder}/image.flac"], set())


# -- the counts, and the reader's own number -----------------------------------

def test_every_file_that_gets_no_analysis_is_counted_once_by_its_reason(cur, main_module, album):
    cur.execute("UPDATE media_files SET unread = 'no_decode', unread_rev = %s WHERE file_path LIKE '%%/01.flac'",
                (not_analysed.READER_REV,))
    cur.execute("UPDATE media_files SET unread = 'short', unread_rev = %s, absent_since = now() "
                "WHERE file_path LIKE '%%/02.flac'", (not_analysed.READER_REV,))
    cur.execute("UPDATE media_files SET duration_seconds = 4 WHERE file_path LIKE '%%/03.flac'")
    assert not_analysed.counts() == {"gone": 1, "no_decode": 1, "too_short": 1}
    assert _figures(main_module)[0] == 2                        # each left out of the total by the same rule
    listed = settings_router.get_library_not_analysed()["reasons"]
    assert [(g["reason"], g["folders"][0]["names"]) for g in listed] == [
        ("gone", ["02.flac"]), ("no_decode", ["01.flac"]), ("too_short", ["03.flac"])]
    assert settings_router._library_state()["not_analysed"] == {"gone": 1, "no_decode": 1, "too_short": 1}


def test_a_newer_reader_asks_again_about_what_an_older_one_marked(cur, main_module, album):
    cur.execute("UPDATE media_files SET unread = 'no_decode', unread_rev = %s", (not_analysed.READER_REV,))
    assert _figures(main_module)[0] == 0 and _queued(cur, "Relay") == {k: False for k in DONE}
    cur.execute("UPDATE media_files SET unread_rev = %s WHERE file_path LIKE '%%/02.flac'",
                (not_analysed.READER_REV - 1,))
    assert _figures(main_module)[0] == 1 and _queued(cur, "Relay") == TO_DO
    assert not_analysed.counts() == {"no_decode": 4}


def test_a_mark_is_a_reason_and_the_reader_that_gave_it(cur, album):
    with pytest.raises(psycopg2.errors.CheckViolation):
        cur.execute("UPDATE media_files SET unread = 'short'")


def _table(cur) -> tuple:
    cur.execute("SELECT column_name, udt_name, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_name = 'media_files' ORDER BY 1")
    columns = cur.fetchall()
    cur.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'media_files'::regclass "
                "ORDER BY 1")
    constraints = cur.fetchall()
    cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'media_files' ORDER BY 1")
    indexes = cur.fetchall()
    cur.execute("SELECT array_agg(enumlabel::text ORDER BY enumsortorder) FROM pg_enum "
                "WHERE enumtypid = 'unread_reason'::regtype")
    return columns, constraints, indexes, cur.fetchone()


def test_a_node_of_the_release_before_gets_the_same_table_and_no_mark_is_carried(cur, library):
    """147 on the table as 0.3.22 has it, twice: 001's own, and a file marked
    `decode_refused` is asked once more, with no reason made up for it."""
    _owned_file(cur)
    folded = _table(cur)
    cur.execute("ALTER TABLE media_files DROP COLUMN unread, DROP COLUMN unread_rev, DROP COLUMN absent_since, "
                "ADD COLUMN decode_refused BOOLEAN NOT NULL DEFAULT FALSE; DROP TYPE unread_reason; "
                "UPDATE media_files SET decode_refused = true")
    delta = (BACKEND.parent / "desktop" / "migrations" / "147_unread_files.sql").read_text(encoding="utf-8")
    for _ in range(2):
        cur.execute(delta)
        assert _table(cur) == folded
    cur.execute("SELECT unread, unread_rev, absent_since FROM media_files")
    assert cur.fetchall() == [(None, None, None)]


# What decides which files are read here, and how far: a change of one of these
# may read a file the reader before could not
READER = {
    "audio_analysis.py": ("load_full_track_48k", "check_whole",
                          "EXACT_LENGTH_FORMATS", "DECLARED_LENGTH_TOLERANCE_S"),
    "provenance.py": ("chromaprint_file", "_piped_print", "_run_piped", "_fpcalc", "_run_fpcalc",
                      "_PCM", "DECODE_MARGIN_SECONDS"),
}
READER_DIGEST = {1: "f46586f35e9e6531"}


def _shape(node) -> str:
    """The code alone: no comment, docstring, log line or layout, and the same
    on every Python (a field a version adds is empty)."""
    if isinstance(node, ast.AST):
        fields = []
        for name, value in ast.iter_fields(node):
            if name == "body" and isinstance(value, list):
                value = [s for s in value if not _says_only(s)]
            if value is not None and value != []:
                fields.append(f"{name}={_shape(value)}")
        return f"{type(node).__name__}({', '.join(fields)})"
    if isinstance(node, list):
        return "[" + ", ".join(map(_shape, node)) + "]"
    return repr(node)


def _says_only(statement) -> bool:
    if not isinstance(statement, ast.Expr):
        return False
    said = statement.value
    return isinstance(said, ast.Constant) or (
        isinstance(said, ast.Call) and isinstance(said.func, ast.Attribute)
        and isinstance(said.func.value, ast.Name) and said.func.value.id == "logger")


def _reader_digest(sources=None) -> str:
    said = []
    for file, names in READER.items():
        tree = ast.parse((sources or {}).get(file) or (BACKEND / file).read_text(encoding="utf-8"))
        held = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                held[node.name] = node
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                held[node.targets[0].id] = node
        said += [f"{file}:{name}:{_shape(held[name])}" for name in names]
    return hashlib.blake2b("\n".join(said).encode(), digest_size=8).hexdigest()


def test_a_reader_that_reads_otherwise_has_a_number_of_its_own():
    """Red? One of READER's functions changed. If it may read a file it could
    not before, raise not_analysed.READER_REV and add its digest here: each
    file marked by an older reader is then asked again. If it reads the same
    files, set the current number's digest anew."""
    assert READER_DIGEST == {**READER_DIGEST, not_analysed.READER_REV: _reader_digest()}


def test_the_readers_digest_follows_its_code_and_nothing_said_of_it():
    source = (BACKEND / "audio_analysis.py").read_text(encoding="utf-8")
    words = source.replace("passed its deadline", "had no more time").replace('"""Decode the whole file', '"""Read it')
    longer = source.replace('"-ac", "1", "-ar", "48000"', '"-ac", "2", "-ar", "48000"')
    assert source not in (words, longer)
    assert _reader_digest({"audio_analysis.py": words}) == _reader_digest()
    assert _reader_digest({"audio_analysis.py": longer}) != _reader_digest()
