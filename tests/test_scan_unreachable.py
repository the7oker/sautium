"""A scan never reports a walk over an unreachable music folder as a scan
(scanner.folder_unreachable — the rule a folder's library.folder_out notice
and the prune read, one folder at a time since LIBRARY-FOLDERS-1): every
entry point refuses it and wakes the notices, a walk
that found nothing records nothing, and a prune deletes nothing from a
partial tree — the folder gone, or a subfolder the walk could not read. On
2026-10-09 a Docker bind that came up on an empty directory turned "Scan for
new" into "Scan complete" and a fresh "Last scan" while the new album sat on
the drive nothing had mounted.

On a real PostgreSQL — the module's scratch database (conftest.scratch_dsn),
the connection pool AND the SQLAlchemy sessions pointed at it, so not even a
regressed prune can reach a catalog. Skipped where there is no cluster.
"""

import asyncio
import errno
import os
import select
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
settings_router = pytest.importorskip("routers.settings")

import scanner  # noqa: E402


@pytest.fixture
def library(tmp_path, monkeypatch):
    """The music folder the node walks — an empty directory, as the
    2026-10-09 bind was — and the host's own name for it, the one the catalog
    stores and the owner knows (a Docker node walks its bind)."""
    from config import settings
    root = tmp_path / "music"
    root.mkdir()
    monkeypatch.setattr(settings, "music_library_path", str(root))
    monkeypatch.setattr(settings, "music_host_path", (tmp_path / "host" / "Music").as_posix())
    return root


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import database
    import db_pool
    import psycopg2.pool
    from sqlalchemy.orm import sessionmaker
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    # The notice's onset and each folder's state are process state: each test
    # starts with none armed and every folder answering, once the look
    # workers are idle — a look still running would land in this test.
    assert _wait_until(_worker_idle)
    monkeypatch.setattr(settings_router, "_derived_since", {})
    monkeypatch.setattr(scanner, "_looks", {})
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        for table in ("user_settings", "media_files", "album_variants", "albums", "tracks",
                      "library_folders"):
            c.execute(f"DELETE FROM {table}")
        import library_root
        library_root.invalidate()
        yield c
    assert _wait_until(_worker_idle)
    conn.close()
    engine.dispose()
    pool.closeall()


def _worker_idle():
    return all(not look.looking and not look.wanted for look in list(scanner._looks.values()))


def _look():
    """The one folder's state (the module's library: the folder its .env names)."""
    from config import settings
    return scanner._look_of(settings.music_host_path)


@pytest.fixture
def heard(scratch_dsn):
    """What the notices channel hears from the backend."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("LISTEN sautium_notices")

    def wakes(timeout=2.0):
        got = []
        while select.select([conn], [], [], timeout)[0]:
            conn.poll()
            got += [n.channel for n in conn.notifies]
            conn.notifies.clear()
            timeout = 0.2                         # drain what follows closely
        return got

    yield wakes
    conn.close()


@pytest.fixture
def main_module(monkeypatch):
    monkeypatch.chdir(BACKEND)   # main mounts static/ relative to the server's directory
    import main
    saved = dict(main._scan_state)
    yield main
    main._scan_state.clear()
    main._scan_state.update(saved)


def test_a_folder_that_is_gone_is_refused_as_unreachable_not_reported_as_a_failed_scan(
        cur, library, main_module, heard, caplog):
    """A plugged disk pulled: its automount removes the mount point itself,
    so the chosen folder is not empty — it is not there. The scan the wake
    queued is refused like any walk over an unreachable library: one warning,
    no traceback, nothing recorded (PI-NODE-2B item 8, S2)."""
    import logging
    _owned_file(cur)
    library.rmdir()
    with caplog.at_level(logging.WARNING, logger="main"):
        main_module.request_scan(explicit=False)
        main_module._scan_thread.join()

    assert main_module._scan_state["running"] is False
    assert main_module._scan_state["progress"] == f"Scan failed: {scanner.unreachable_words()}"
    said = [r for r in caplog.records if r.name == "main"]
    assert [r.levelname for r in said] == ["WARNING"] and said[0].exc_info is None
    assert _last_scan(cur) is None


@pytest.fixture
def forbidden(library, monkeypatch):
    """The folder is there and the system does not let the node read it (a
    test run as root reads a folder of mode 0: the refusal is the call's)."""
    real, state = os.scandir, {"refuses": True}

    def scandir(path):
        if state["refuses"] and str(path) == str(library):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path)
    monkeypatch.setattr(scanner.os, "scandir", scandir)
    return state


def test_a_folder_the_system_refuses_is_told_from_one_that_is_gone(
        cur, library, main_module, heard, caplog, forbidden):
    """FIRST-HOUR-1, J14: reconnecting never helped, and the reason was said
    nowhere. It is said beside each refusal and in the log, once; nothing is
    removed; allowed again, the folder answers."""
    import logging
    from fastapi import HTTPException
    from routers.settings import _folders_state, _notice_items
    _owned_file(cur)
    with caplog.at_level(logging.WARNING, logger="scanner"):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(main_module.scan_start())
        assert scanner.folder_unreachable(_look().path) is True
    assert refused.value.detail == scanner.NOT_ALLOWED.format(reason="Permission denied")
    assert "sautium_notices" in heard()
    said = [r.getMessage() for r in caplog.records if r.name == "scanner"]
    assert len(said) == 1 and "Permission denied" in said[0] and _look().path in said[0]

    with pytest.raises(HTTPException) as kept:
        asyncio.run(main_module._refuse_if_unreachable(None, scanner.removal_words))
    assert kept.value.detail == scanner.REMOVAL_NOT_ALLOWED.format(reason="Permission denied")
    [row] = _folders_state()["folders"]
    assert (row["connected"], row["refused"]) == (False, "Permission denied")
    [notice] = [n for n in _notice_items() if n["key"].startswith("library.folder_out.")]
    assert notice["data"]["refused"] == "Permission denied"
    assert len(_files(cur)) == 1

    # the album's own page, an open one of it asked again where the word alone changes (B-615 a)
    import library_root
    from playback.manager import reach_key
    from routers.albums import get_album
    cur.execute("SELECT album_id::text FROM album_variants")
    [(album,)] = cur.fetchall()
    page, key = get_album(album, None), reach_key()
    assert page["away"]["refused"] == {"name": library_root.folder_name(library_root.given()[0]),
                                       "reason": "Permission denied"}
    assert page["away"]["why"] == "refused" and [v["refused"] for v in page["variants"]] == [True]
    forbidden["refuses"] = False
    library.rename(library.with_name("pulled"))
    assert scanner.folder_unreachable(_look().path) is True
    page = get_album(album, None)
    assert (page["away"]["why"], page["away"]["refused"]) == ("disk", None) and [v["refused"] for v in page["variants"]] == [False]
    assert reach_key() not in ("", key)
    library.with_name("pulled").rename(library)
    forbidden["refuses"] = True
    assert scanner.folder_unreachable(_look().path) is True and reach_key() == key

    forbidden["refuses"] = False
    (library / "a.flac").touch()
    assert scanner.folder_unreachable(_look().path) is False and _look().refused == ""


def test_a_disk_pulled_after_a_refusal_changes_the_words(cur, library, heard, forbidden):
    _owned_file(cur)
    assert scanner.folder_unreachable(_look().path) is True
    assert "sautium_notices" in heard()
    forbidden["refuses"] = False                  # it answers, and holds nothing: its disk is out
    assert scanner.folder_unreachable(_look().path) is True and _look().refused == ""
    assert "sautium_notices" in heard()


def test_a_folder_that_is_not_there_is_not_connected_whatever_it_held(cur, library):
    """A folder of the library whose path is not there — its disk pulled
    before any file was read, a folder named and never made — is not
    connected: refused like a folder that lost its music, never walked as
    an empty tree (LIBRARY-FOLDERS-1: a folder is something the person
    gave, never a setting to get wrong)."""
    library.rmdir()                      # nothing catalogued
    with pytest.raises(scanner.LibraryUnreachable):
        scanner.LibraryScanner().scan_and_import()


def test_a_scanner_with_no_folder_refuses_rather_than_walk_where_it_stands(cur, library, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "music_library_path", "")
    with pytest.raises(ValueError, match="No music folder is chosen"):
        scanner.LibraryScanner()


def _owned_file(cur, album="Solar Fields/Shaped By Time", name="01.flac"):
    """A catalogued file with a track of its own; a second name in the same
    folder joins that folder's copy (one album, one variant)."""
    from config import settings
    album_dir = f"{settings.music_host_path}/{album}"
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Silent Walking')", (track,))
    cur.execute("SELECT id FROM album_variants WHERE directory_path = %s", (album_dir,))
    row = cur.fetchone()
    if row is None:
        album_id = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Shaped By Time')", (album_id,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) "
                    "RETURNING id", (album_id, album_dir))
        row = cur.fetchone()
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) "
                "VALUES (%s, %s, %s)", (track, row[0], f"{album_dir}/{name}"))
    return album_dir


def _last_scan(cur):
    cur.execute("SELECT value FROM user_settings WHERE key = 'library.last_scan_at'")
    return cur.fetchone()


def test_an_empty_folder_is_unreachable_only_while_the_catalog_knows_files(
        cur, library, monkeypatch):
    from config import settings
    folder = settings.music_host_path
    assert not scanner.folder_unreachable(folder)      # a fresh node's empty folder

    _owned_file(cur)
    assert scanner.folder_unreachable(folder)

    (library / "Electronic").mkdir()
    assert not scanner.folder_unreachable(folder)

    library.joinpath("Electronic").rmdir()
    library.rmdir()                                    # the drive itself gone
    assert scanner.folder_unreachable(folder)

    monkeypatch.setattr(settings, "music_library_path", "")
    assert scanner.look_all() == {}                    # no folder yet: nothing to be "unmounted"


def test_the_notice_names_the_folder_the_owner_knows(cur, library):
    _owned_file(cur)

    notice = {n["key"]: n for n in settings_router._notices_state()["items"]}

    # the host's name for the folder, never the path the node walks; a
    # warning, its standing state the folder's row (LIBRARY-FOLDERS-1 Q9)
    out = notice["library.folder_out.env"]
    assert out["kind"] == "warning"
    assert out["data"]["name"] == (library.parent / "host" / "Music").as_posix()
    assert out["data"]["albums"] == 1


def _keys():
    return {n["key"] for n in settings_router._notices_state()["items"]}


def test_the_notices_look_and_never_wake_the_channel(cur, library, heard):
    _owned_file(cur)                              # the folder is empty

    assert "library.folder_out.env" in _keys()    # the derivation looked
    assert heard(timeout=0.5) == []               # and woke nobody: on a flapping share it
                                                  # would wake itself without end


def _hang_the_folder(monkeypatch, library):
    """scandir of the library root blocks, as on a dead network mount, until
    the returned event is set; `blocked` says a look is stuck in it."""
    real, release, blocked = os.scandir, threading.Event(), threading.Event()

    def scandir(path="."):
        if os.fspath(path) == str(library):
            blocked.set()
            release.wait(10)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return release, blocked


def test_a_look_a_dead_mount_holds_reads_as_unreachable_and_holds_no_reader(
        cur, library, monkeypatch, heard):
    _owned_file(cur)
    (library / "Electronic").mkdir()              # the folder is there...
    monkeypatch.setattr(scanner, "LOOK_PATIENCE_S", 0.3)
    release, blocked = _hang_the_folder(monkeypatch, library)   # ...and stops answering
    try:
        t = time.monotonic()
        assert "library.folder_out.env" in _keys()  # a look stuck past patience: a dead mount
        assert "library.folder_out.env" in _keys()  # the next reader does not wait again
        assert time.monotonic() - t < 2
        assert blocked.is_set()
    finally:
        release.set()
    # the look answers after all — a disk spinning up, not a dead mount: the
    # tabs that read "unreachable" on its behalf are woken
    assert heard() == ["sautium_notices"]
    assert "library.folder_out.env" not in _keys()


def _wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_an_older_look_that_lands_late_records_nothing(cur, library, monkeypatch):
    _owned_file(cur)                              # the folder is empty: a look says gone
    release, blocked = _hang_the_folder(monkeypatch, library)
    from config import settings
    old = threading.Thread(target=scanner.folder_unreachable, args=(settings.music_host_path,),
                           kwargs={"wake": False})
    old.start()
    assert blocked.wait(5)

    scanner.folder_seen(settings.music_host_path, False)   # a newer word: a library file served
    release.set()
    old.join(5)

    assert _look().unreachable is False           # the stale "gone" landed last and lost


class _NoRange:
    headers: dict = {}


def test_only_the_librarys_own_files_speak_for_the_folder(cur, library, tmp_path, heard):
    from fastapi import HTTPException
    from routers import media
    _owned_file(cur)                              # the folder is empty: gone
    owned = str(library / "A" / "01.flac")

    with pytest.raises(HTTPException):
        media._serve_disk(str(tmp_path / "transcode_cache" / "x.opus"), "audio/ogg", _NoRange())
    assert heard(timeout=0.5) == []               # a cache miss says nothing of the folder

    with pytest.raises(HTTPException):
        media._serve_disk(owned, "audio/flac", _NoRange(), library=True)
    assert heard() == ["sautium_notices"]         # the library's own file: the folder is gone
    with pytest.raises(HTTPException):
        media._serve_disk(owned, "audio/flac", _NoRange(), library=True)
    assert heard(timeout=0.5) == []               # a retry wakes nobody again

    (library / "A").mkdir()
    Path(owned).write_bytes(b"x" * 16)
    media._serve_disk(owned, "audio/flac", _NoRange(), library=True)
    assert heard() == ["sautium_notices"]         # served: the folder answers again
    media._serve_disk(owned, "audio/flac", _NoRange(), library=True)
    assert heard(timeout=0.5) == []               # never once per request

    # A row under no folder of the library (one forgotten since): served,
    # it does not say any folder answers
    for f in (library / "A").iterdir():
        f.unlink()
    (library / "A").rmdir()
    from config import settings
    assert scanner.folder_unreachable(settings.music_host_path) and heard() == ["sautium_notices"]
    elsewhere = tmp_path / "old-library" / "01.flac"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"x" * 16)
    media._serve_disk(str(elsewhere), "audio/flac", _NoRange(), library=True)
    assert heard(timeout=0.5) == [] and _look().unreachable is True


def test_opening_the_library_looks_and_wakes_the_notices_on_a_change(
        cur, library, main_module, heard):
    _owned_file(cur)

    settings_router._library_state()
    assert heard() == ["sautium_notices"]         # the folder gone: news

    settings_router._library_state()
    assert heard(timeout=0.5) == []               # still gone: no wake per read

    (library / "Electronic").mkdir()              # the folder is back
    settings_router._library_state()
    assert heard() == ["sautium_notices"]


def test_the_library_says_sharing_and_re_analysis_for_its_enrichment_row(cur, library, main_module):
    """MORE-BUILD-1: "Re-analyze synced audio" moved from Sync & P2P to the
    Library's Enrichment, drawn where sharing is on: the Library's own answer
    carries both, read from the settings the sync screen writes."""
    settings_router._write("sync.p2p_enabled", False)
    said = settings_router._library_state()
    assert (said["sharing"], said["reanalyze_imported"]) == (False, False)
    settings_router._write("sync.p2p_enabled", True)
    settings_router._write("enrichment.reanalyze_imported", True)
    said = settings_router._library_state()
    assert (said["sharing"], said["reanalyze_imported"]) == (True, True)


def test_scan_start_refuses_an_unreachable_folder_and_wakes_the_notices(
        cur, library, main_module, heard):
    from fastapi import HTTPException
    _owned_file(cur)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(main_module.scan_start())

    assert refused.value.status_code == 409
    assert refused.value.detail == scanner.unreachable_words()
    assert main_module._scan_state["running"] is False
    assert heard() == ["sautium_notices"]         # every open tab learns the onset

    with pytest.raises(HTTPException):
        asyncio.run(main_module.scan_start())
    assert heard(timeout=0.5) == []               # a second tap wakes nobody again


@pytest.fixture
def backend_here(main_module, monkeypatch):
    """cli.py's requests to the running backend, answered by this process's
    endpoints: the CLI scans through the one queue, never beside it."""
    import click
    import cli
    from fastapi import HTTPException
    from urllib.parse import parse_qs, urlsplit

    def answer(method, path_and_query):
        u = urlsplit(path_and_query)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/scan/start":
                return asyncio.run(main_module.scan_start(
                    skip_existing=q.get("skip_existing", "true") == "true",
                    scope=q.get("scope"), prune=q.get("prune") == "true"))
            if u.path == "/scan/status":
                return asyncio.run(main_module.scan_status())
            if u.path == "/scan/prune":
                return asyncio.run(main_module.scan_prune(plan_id=q["plan_id"],
                                                          remove=q["remove"] == "true"))
        except HTTPException as e:
            raise click.ClickException(e.detail)
        raise AssertionError(path_and_query)
    monkeypatch.setattr(cli, "_backend", answer)
    return cli


def test_the_cli_is_refused_as_the_queue_is(cur, library, backend_here, heard):
    from click.testing import CliRunner
    _owned_file(cur)
    refused = CliRunner().invoke(backend_here.cli, ["scan"])
    assert refused.exit_code == 1 and scanner.unreachable_words() in refused.output, refused.output
    assert heard() == ["sautium_notices"]         # the look's news


def _empty_the_folder_during_the_walk(monkeypatch, library):
    (library / "Electronic").mkdir()

    def walk(self, **kw):
        library.joinpath("Electronic").rmdir()
        return [], [], []

    monkeypatch.setattr(scanner.LibraryScanner, "find_audio_files", walk)


@pytest.mark.parametrize("case, progress, wakes", [
    ("gone before the walk", f"Scan failed: {scanner.unreachable_words()}", ["sautium_notices"]),
    ("gone during the walk", f"Scan failed: {scanner.unreachable_words()}", ["sautium_notices"]),
    ("a fresh node's empty folder", "No audio files found", []),
], ids=["gone-before", "gone-during", "fresh-node"])
def test_an_empty_walk_records_no_scan(cur, library, main_module, heard, monkeypatch,
                                       case, progress, wakes):
    from canon import post_import
    if case != "a fresh node's empty folder":
        _owned_file(cur)
    if case == "gone during the walk":
        _empty_the_folder_during_the_walk(monkeypatch, library)
    ran = []
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: ran.append("post_import"))
    monkeypatch.setattr(scanner, "plan_prune", lambda **kw: ran.append("prune"))

    main_module.request_scan(prune=True)
    main_module._scan_thread.join()

    assert main_module._scan_state["running"] is False
    assert main_module._scan_state["progress"] == progress
    assert ran == []                              # no post-import pass, no prune
    assert main_module._scan_state["prune_plan"] is None
    assert _last_scan(cur) is None
    assert heard(timeout=0.5) == wakes


def test_a_prune_handed_a_partial_tree_deletes_nothing_once_the_folder_is_gone(cur, library):
    album_dir = _owned_file(cur)

    # a walk that saw one file before the drive left
    plan = scanner.plan_prune(disk_paths={f"{album_dir}/02.flac"})

    assert (plan["pruned"], plan["file_ids"]) == (0, [])
    cur.execute("SELECT count(*) FROM media_files")
    assert cur.fetchone()[0] == 1


def _albums_one_unreadable_one_gone(cur, library, monkeypatch):
    """A/ readable, B/ a folder the node may not list, C/ in the catalog but
    deleted from the disk. The suite runs as root, which reads through any
    mode bits, so the refusal comes from scandir itself."""
    for album in ("A", "B", "C"):
        if album != "C":
            (library / album).mkdir()
            (library / album / "01.flac").touch()
        _owned_file(cur, album)
    denied, real = str(library / "B"), os.scandir

    def scandir(path="."):
        if os.fspath(path) == denied:
            raise PermissionError(errno.EACCES, "Permission denied", denied)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return denied


def _catalog(cur):
    """The album folders the catalog still has files in."""
    cur.execute("SELECT file_path FROM media_files ORDER BY file_path")
    return [Path(p).parent.name for (p,) in cur.fetchall()]


def _files(cur):
    """The catalogued files, as <folder>/<name>."""
    cur.execute("SELECT file_path FROM media_files ORDER BY file_path")
    return ["/".join(Path(p).parts[-2:]) for (p,) in cur.fetchall()]


def _away(cur):
    """The folders of the copies that are away."""
    cur.execute("SELECT directory_path FROM album_variants WHERE absent_since IS NOT NULL")
    return sorted(Path(p).name for (p,) in cur.fetchall())


def _a_file_missing_beside(cur, library, folder="A"):
    """A folder on disk whose copy lacks one of its files: 01 there, 02 gone
    — a file to remove at a yes, not a copy away."""
    (library / folder).mkdir(parents=True, exist_ok=True)
    (library / folder / "01.flac").touch()
    _owned_file(cur, folder)
    _owned_file(cur, folder, "02.flac")


def test_the_walk_names_what_it_could_not_read_and_takes_regular_files_only(
        cur, library, monkeypatch):
    denied = _albums_one_unreadable_one_gone(cur, library, monkeypatch)
    os.mkfifo(library / "A" / "a pipe.flac")      # opening it would block a reader for good
    os.symlink(library / "moved away.flac", library / "A" / "dangling.flac")

    audio, _cues, unread = scanner.LibraryScanner().find_audio_files()

    assert audio == [library / "A" / "01.flac"]
    assert unread == [denied]


def test_a_folder_with_an_entry_it_cannot_type_is_left_out_whole(library, monkeypatch):
    album = library / "CUE"
    album.mkdir()
    (album / "image.flac").touch()
    (album / "image.cue").touch()
    real = os.scandir

    class Untypable:
        """The cue as a stale mount lists it: a name whose type is EIO."""
        def __init__(self, entry):
            self._entry = entry

        def __getattr__(self, attr):
            return getattr(self._entry, attr)

        def is_dir(self, follow_symlinks=True):
            raise OSError(errno.EIO, "Input/output error", self._entry.path)

        is_file = is_dir

    class Listing:
        def __init__(self, path):
            self._it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

        def __iter__(self):
            return (Untypable(e) if e.name == "image.cue" else e for e in self._it)

    monkeypatch.setattr(os, "scandir",
                        lambda path=".": Listing(path) if os.fspath(path) == str(album) else real(path))

    audio, cues, unread = scanner.LibraryScanner(str(library)).find_audio_files()

    # never the image without its cue: imported whole, it would supersede its slices
    assert (audio, cues, unread) == ([], [], [str(album)])


def _post_import(state, result, since, **kw):
    """The post-import pass as far as these tests need it, in its order:
    pass-1 artist normalization (the canon that re-keys a returned file's
    raw-tag track), then the re-link. The MB tiers, the AI job, the notary
    and the scrobble placer are not this module's."""
    from canon import post_import
    from canon.migrations import normalize_artists
    from database import get_db_context
    with get_db_context() as db:
        normalize_artists(db, pass1=True)
    post_import.relink(state, result)


def _scan(main_module, monkeypatch, prune, post=_post_import):
    from canon import post_import
    monkeypatch.setattr(post_import, "run", post)
    main_module.request_scan(prune=prune)
    main_module._scan_thread.join()
    return main_module._scan_state


def _rescan(main_module, monkeypatch):
    """The Library's Rescan up to its question: the scan, then the plan."""
    return _scan(main_module, monkeypatch, True)


def _job_ended(main_module):
    """The scan queue's jobs waited for to their end, never to `running`: a
    job says its end (NOTIFY sautium_scan_done) after it clears `running`, and
    a teardown that closed the pool under that word left the next test a
    PoolError from the job's thread. A job that hands the queue on
    (resume_scans) names the next before it exits, so each is joined — read
    under the queue's lock: between its name and its start it is not alive."""
    while True:
        with main_module._scan_lock:
            job = main_module._scan_thread
        if job is None or not job.is_alive():
            return True
        job.join(60)
        if job.is_alive():
            return False


def _answer(main_module, plan_id, remove):
    """The owner's answer, as the Library screen sends it; a yes runs the
    removal in a worker of its own, waited for here."""
    out = asyncio.run(main_module.scan_prune(plan_id=plan_id, remove=remove))
    if remove:
        assert _job_ended(main_module)
    return out


def test_a_rescan_keeps_what_it_could_not_read_and_sets_aside_what_is_away(
        cur, library, main_module, monkeypatch):
    """C's files are all gone: its copy is away, kept with its album, and
    nothing is asked; a file missing beside present ones is asked about."""
    _albums_one_unreadable_one_gone(cur, library, monkeypatch)
    _owned_file(cur, "A", "02.flac")

    state = _rescan(main_module, monkeypatch)

    prune = state["result"]["prune"]
    assert (prune["pruned"], prune["kept_unread"], prune["away"]) == (1, 1, 1)
    assert state["progress"] == (
        "Scan complete — 1 folder was not scanned: 1 is closed to Sautium; the prune keeps 1 file(s) there"
        " — 1 album cop(ies) set aside as away, their files not found"
        " — 1 missing file(s) wait for your answer")
    assert _away(cur) == ["C"]

    _answer(main_module, state["prune_plan"]["id"], True)

    assert state["progress"] == "Removal complete — 1 file(s) removed"
    assert _files(cur) == ["A/01.flac", "B/01.flac", "C/01.flac"]


def test_a_prune_of_its_own_keeps_what_it_could_not_read(cur, library, monkeypatch):
    _albums_one_unreadable_one_gone(cur, library, monkeypatch)

    plan = scanner.plan_prune()                   # its own walk

    assert (plan["pruned"], plan["kept_unread"], plan["away"], plan["file_ids"]) == (0, 1, 1, [])
    assert _catalog(cur) == ["A", "B", "C"]
    assert _away(cur) == ["C"]


# ── ROOT-1: a part of the library that goes missing loses nothing ──────────
# The demonstration on a Raspberry Pi 5 node: a Rescan with a folder moved out
# deleted, unasked, every album whose files were all there and the tracks
# nobody had played or analysed, and when the folder came back its analysis
# stayed unlinked, so the next pass recomputed it in full.

def test_the_away_count_says_the_copies_and_the_albums_no_other_copy_holds(cur, library):
    """"Away 27 albums" counted every album with a copy away, those with a
    copy here too; the row says both, an album with no other copy by
    sql_queries.album_away's rule — a copy that holds no file is none
    (PI-NODE-2E H3)."""
    solo = _owned_file(cur, "Solo/LP")
    kept = _owned_file(cur, "Kept/LP (CD)")
    for folder in (solo, kept):
        cur.execute("UPDATE album_variants SET absent_since = now() WHERE directory_path = %s",
                    (folder,))
    cur.execute("SELECT album_id FROM album_variants WHERE directory_path = %s", (solo,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s)",
                (cur.fetchone()[0], solo + " (empty)"))
    cur.execute("SELECT album_id FROM album_variants WHERE directory_path = %s", (kept,))
    album = cur.fetchone()[0]
    track = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Silent Walking')", (track,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (album, kept.replace("(CD)", "(Vinyl)")))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                (track, cur.fetchone()[0], kept.replace("(CD)", "(Vinyl)") + "/01.flac"))
    (library / "Kept").mkdir()                    # the folder answers

    assert settings_router._library_state()["away"] == {"copies": 2, "albums": 1, "files": 0}
    # its disk pulled: the copies away wait for it — their removal could not see them still missing
    (library / "Kept").rmdir()
    from config import settings
    scanner.check_folder(settings.music_host_path, wait=True)      # the look the pull wakes
    lib = settings_router._library_state()
    assert lib["away"] == {"copies": 2, "albums": 1, "files": 0}
    assert [(f["connected"], f["away_copies"]) for f in lib["folders"]] == [(False, 2)]


def test_the_plan_names_what_the_removal_would_delete_and_deletes_nothing(
        cur, library, main_module, monkeypatch):
    _owned_file(cur)                              # a whole copy gone: away
    _a_file_missing_beside(cur, library, "Other")
    cur.execute("SELECT count(*) FROM tracks")
    tracks = cur.fetchone()[0]

    state = _rescan(main_module, monkeypatch)

    plan = state["prune_plan"]
    assert plan["kind"] == "rescan"
    assert plan["counts"] == {"files": 1, "copies": 0, "uncut": 0, "tracks": 1, "albums": 0,
                              "artists": 0, "away": 1}
    # the Library screen and /scan/status show it without the file ids
    lib = settings_router._library_state()
    assert lib["scan"]["prune_plan"] == {"id": plan["id"], "kind": "rescan", **plan["counts"], "waits": False}
    assert asyncio.run(main_module.scan_status())["prune_plan"] == lib["scan"]["prune_plan"]
    # the file it asks about is away too while the question waits (UNREAD-FILES-1)
    assert lib["away"] == {"albums": 1, "copies": 1, "files": 1}
    cur.execute("SELECT count(*) FROM tracks")
    assert cur.fetchone()[0] == tracks
    assert _files(cur) == ["Other/01.flac", "Other/02.flac", "Shaped By Time/01.flac"]


def test_a_no_keeps_everything_and_an_answer_is_taken_once(
        cur, library, main_module, monkeypatch):
    from fastapi import HTTPException
    _a_file_missing_beside(cur, library)
    state = _rescan(main_module, monkeypatch)
    plan_id = state["prune_plan"]["id"]

    assert _answer(main_module, plan_id, False) == {"success": True, "removed": False}

    assert state["prune_plan"] is None
    assert state["progress"] == "Kept — 1 missing file(s) stay in the library"
    assert _files(cur) == ["A/01.flac", "A/02.flac"]
    with pytest.raises(HTTPException) as again:   # a second device's yes
        asyncio.run(main_module.scan_prune(plan_id=plan_id, remove=True))
    assert again.value.status_code == 410
    assert _files(cur) == ["A/01.flac", "A/02.flac"]


def test_a_rescan_with_nothing_missing_asks_nothing(cur, library, main_module, monkeypatch):
    (library / "A").mkdir()
    (library / "A" / "01.flac").touch()
    _owned_file(cur, "A")

    state = _rescan(main_module, monkeypatch)

    assert state["prune_plan"] is None
    assert "prune_plan" not in state["result"]
    assert state["progress"] == "Scan complete"


def test_a_file_back_before_the_yes_keeps_its_rows(cur, library, main_module, monkeypatch):
    _a_file_missing_beside(cur, library)
    _owned_file(cur, "A", "03.flac")
    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["counts"]["files"] == 2
    (library / "A" / "02.flac").touch()           # put back while the dialog was open

    _answer(main_module, state["prune_plan"]["id"], True)

    assert state["result"]["prune"]["pruned"] == 1
    assert _files(cur) == ["A/01.flac", "A/02.flac"]


def _the_drive_leaves(library):
    (library / "A" / "01.flac").unlink()
    (library / "A").rmdir()


def test_a_yes_with_the_folder_gone_is_refused_and_the_question_waits(
        cur, library, main_module, monkeypatch):
    """Refused where the scan is, before the plan is taken, in a removal's own
    words: the question is still true once the disk is back (PI-NODE-2E F23,
    Q6; FOLDER-AWAY-1 Q5)."""
    from fastapi import HTTPException
    _a_file_missing_beside(cur, library)
    state = _rescan(main_module, monkeypatch)
    plan_id = state["prune_plan"]["id"]
    _the_drive_leaves(library)                    # with the dialog open

    with pytest.raises(HTTPException) as refused:
        asyncio.run(main_module.scan_prune(plan_id=plan_id, remove=True))

    assert refused.value.status_code == 409
    assert refused.value.detail == scanner.REMOVAL_UNREACHABLE
    assert state["running"] is False
    assert state["prune_plan"]["id"] == plan_id
    assert _files(cur) == ["A/01.flac", "A/02.flac"]


def test_a_drive_that_leaves_after_the_yes_removes_nothing_and_says_so(
        cur, library, main_module, monkeypatch, caplog):
    """The race the route cannot see: the folder answers at the yes and is
    gone when the removal looks. An expected state, said at WARNING, and the
    result carries the refusal for the page to say (PI-NODE-2E F23)."""
    import logging
    _a_file_missing_beside(cur, library)
    state = _rescan(main_module, monkeypatch)
    plan_id = state["prune_plan"]["id"]
    real = scanner.prune_missing_files

    def gone_then(*a, **kw):
        _the_drive_leaves(library)
        return real(*a, **kw)
    monkeypatch.setattr(scanner, "prune_missing_files", gone_then)
    caplog.clear()                                # what the Rescan said is not the yes's

    with caplog.at_level(logging.WARNING, logger="scanner"):
        _answer(main_module, plan_id, True)

    assert state["result"]["prune"]["pruned"] == 0
    assert state["result"]["prune"]["refused"] == scanner.REMOVAL_UNREACHABLE
    assert state["result"]["plan_id"] == plan_id
    assert state["progress"] == ("Nothing removed: no folder of these files is connected. "
                                 "Reconnect it, then Rescan")
    said = [r for r in caplog.records if r.name == "scanner"]
    assert [(r.levelname, r.getMessage()) for r in said] == [
        ("WARNING", f"Music folder {_look().path} does not answer: it is empty, and the library holds files under it"),
        ("WARNING", "Prune aborted at the yes: no folder of its files answers")]
    assert _files(cur) == ["A/01.flac", "A/02.flac"]
    # the Library's snapshot carries it: the page says it once
    lib = settings_router._library_state()
    assert lib["scan"]["result"] == state["result"]


def test_a_folder_refused_after_the_yes_is_said_in_the_refusals_own_words(
        cur, library, main_module, monkeypatch, forbidden):
    """B-615 a: the progress line said "no folder of these files is connected"."""
    forbidden["refuses"] = False
    _a_file_missing_beside(cur, library)
    state = _rescan(main_module, monkeypatch)
    real = scanner.prune_missing_files

    def refused_then(*a, **kw):
        forbidden["refuses"] = True
        return real(*a, **kw)
    monkeypatch.setattr(scanner, "prune_missing_files", refused_then)
    _answer(main_module, state["prune_plan"]["id"], True)
    assert state["progress"] == state["result"]["prune"]["refused"] == scanner.REMOVAL_NOT_ALLOWED.format(
        reason="Permission denied")
    assert _files(cur) == ["A/01.flac", "A/02.flac"]


def test_removing_the_albums_away_is_refused_while_the_folder_is_gone(
        cur, library, main_module, heard):
    """The Away row's Remove, refused where a scan is: the same 409, a
    removal's own sentence (FOLDER-AWAY-1 Q5), and no plan made (PI-NODE-2E
    F23)."""
    from fastapi import HTTPException
    _owned_file(cur)
    cur.execute("UPDATE album_variants SET absent_since = now()")

    with pytest.raises(HTTPException) as refused:
        asyncio.run(settings_router.remove_away())

    assert refused.value.status_code == 409
    assert refused.value.detail == scanner.REMOVAL_UNREACHABLE
    assert main_module._scan_state["running"] is False
    assert main_module._scan_state["prune_plan"] is None
    assert heard() == ["sautium_notices"]         # the look's news


def test_a_rescan_judges_its_folders_alone_and_a_row_under_none_is_elsewhere(
        cur, library, main_module, monkeypatch, tmp_path):
    """The plan's walk covers the library's folders, by exact name. A row
    under the folder the library was copied away from (the old copy kept on
    its old drive) lies under no folder: no Rescan judges it — before
    LIBRARY-FOLDERS-1 it read as missing, though the file still opened. It
    is listed as "Elsewhere", and goes at the owner's yes to its Forget."""
    (library / "A").mkdir()
    (library / "A" / "01.flac").touch()
    _owned_file(cur, "A")
    old = tmp_path / "old drive" / "A" / "01.flac"
    old.parent.mkdir(parents=True)
    old.touch()
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'Old copy')", (str(uuid.uuid4()),))
    cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) "
                "SELECT t.id, (SELECT min(id) FROM album_variants), %s FROM tracks t "
                "WHERE t.title = 'Old copy'", (old.as_posix(),))
    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"] is None
    assert settings_router._library_state()["elsewhere"] == {"albums": 1, "tracks": 1, "away_copies": 0, "away_files": 0}

    asyncio.run(main_module.scan_forget(None))
    assert _job_ended(main_module)
    asked = main_module._prune_plan_counts(state["prune_plan"])
    assert (asked["kind"], asked["elsewhere"], asked["files"], asked["tracks"], asked["albums"]) == (
        "folder", True, 1, 1, 0)
    _answer(main_module, asked["id"], True)

    assert state["result"]["prune"]["pruned"] == 1
    cur.execute("SELECT count(*) FROM media_files WHERE file_path = %s", (old.as_posix(),))
    assert cur.fetchone()[0] == 0
    assert _files(cur) == ["A/01.flac"]
    assert settings_router._library_state()["elsewhere"] is None


def test_a_scan_that_asks_nothing_keeps_the_question_and_a_rescan_replaces_it(
        cur, library, main_module, monkeypatch):
    """A watcher's scan or "Scan for new" leaves the Rescan's question as it
    is — its yes judges the files again — and only a new Rescan asks anew."""
    from fastapi import HTTPException
    from canon import post_import
    _a_file_missing_beside(cur, library)
    state = _rescan(main_module, monkeypatch)
    first = state["prune_plan"]["id"]
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: None)

    asyncio.run(main_module.scan_start())         # "Scan for new"
    assert _job_ended(main_module)
    assert state["prune_plan"]["id"] == first

    _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["id"] != first
    with pytest.raises(HTTPException) as refused:
        asyncio.run(main_module.scan_prune(plan_id=first, remove=True))
    assert refused.value.status_code == 410
    assert _files(cur) == ["A/01.flac", "A/02.flac"]


def test_a_yes_that_would_now_remove_more_removes_nothing_and_asks_again(
        cur, library, main_module, monkeypatch):
    """The question named what the removal took when it was asked; the yes
    covers no more. A listen kept the track out of the count, and it is gone
    by the time of the yes."""
    _a_file_missing_beside(cur, library)
    cur.execute("INSERT INTO listening_history (track_id, started_at, completed) "
                "SELECT mf.track_id, now(), true FROM media_files mf WHERE mf.file_path LIKE '%/A/02.flac'")
    state = _rescan(main_module, monkeypatch)
    asked = state["prune_plan"]
    assert asked["counts"] == {"files": 1, "copies": 0, "uncut": 0, "tracks": 0, "albums": 0,
                               "artists": 0, "away": 0}
    cur.execute("DELETE FROM listening_history")

    _answer(main_module, asked["id"], True)

    assert _files(cur) == ["A/01.flac", "A/02.flac"]
    again = state["prune_plan"]
    assert again["id"] != asked["id"] and again["kind"] == "rescan"
    assert again["counts"]["tracks"] == 1
    assert state["progress"] == ("The library changed since the question — "
                                 "1 missing file(s) wait for your answer")
    _answer(main_module, again["id"], True)
    assert _files(cur) == ["A/01.flac"]


def test_a_plan_for_a_subfolder_judges_only_that_subfolder(cur, library):
    """`cli.py scan --prune --path <folder>/Jazz` walks <folder>/Jazz alone; a
    missing file under another folder whose name merely contains it is not
    its."""
    from config import settings
    _a_file_missing_beside(cur, library, "Jazz/Kept")
    _owned_file(cur, "Jazz/Gone")
    _owned_file(cur, "Acid Jazz Collection/Gone too")

    plan = scanner.plan_prune(scopes=[(f"{settings.music_host_path}/Jazz", True)])

    assert (plan["checked"], plan["pruned"], plan["away"]) == (3, 1, 1)
    assert _away(cur) == ["Gone"]


def test_the_cli_asks_before_it_removes(cur, library, backend_here, monkeypatch):
    from click.testing import CliRunner
    from canon import post_import
    cli = backend_here
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: None)
    _a_file_missing_beside(cur, library)

    no = CliRunner().invoke(cli.cli, ["scan", "--prune"], input="n\n")
    assert "Nothing removed" in no.output, no.output
    assert _files(cur) == ["A/01.flac", "A/02.flac"]

    yes = CliRunner().invoke(cli.cli, ["scan", "--prune"], input="y\n")
    assert "Pruned: 1 missing files" in yes.output, yes.output
    assert _files(cur) == ["A/01.flac"]


def _flac(path: Path, seed: int, title: str, artist: str = "Ostrava Unit",
          album: str = "Pulse Archive", track: int = 1):
    """A real FLAC: 15 s of noise from `seed` — one master per seed, so the
    fingerprint tells two seeds apart and one seed's copies alike."""
    import subprocess
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", f"anoisesrc=d=15:c=pink:r=44100:a=0.3:s={seed}",
                    "-sample_fmt", "s16",
                    "-metadata", f"title={title}", "-metadata", f"artist={artist}",
                    "-metadata", f"album={album}", "-metadata", f"tracknumber={track}",
                    str(path)], check=True)


def _analyse(cur, title):
    """The analysis passes' record of a track, as they write it: the source
    registered by its fingerprint (provenance.get_or_create_local), then an
    embedding with its segment, the features and the instruments linked to
    it."""
    import provenance
    from database import get_db_context
    cur.execute("""
        SELECT mf.id, mf.track_id, mf.file_path, mf.sample_rate, mf.bit_depth,
               mf.is_lossless, mf.duration_seconds
        FROM media_files mf JOIN tracks t ON t.id = mf.track_id
        WHERE t.title = %s AND mf.is_analysis_source""", (title,))
    mf_id, track_id, path, sr, bd, ll, dur = cur.fetchone()
    with get_db_context() as db:
        sid = provenance.get_or_create_local(db, track_id, mf_id, path, sr, bd, ll, dur)
    assert sid is not None
    cur.execute("INSERT INTO embedding_models (id, name, dimension) "
                "VALUES (%s, 'root-1 test model', 512) ON CONFLICT (name) DO NOTHING",
                (str(uuid.uuid4()),))
    vector = "[" + ",".join(["0.1"] * 512) + "]"
    cur.execute("INSERT INTO embeddings (vector, model_id, track_id, analysis_source_id) "
                "SELECT %s::vector, id, %s, %s FROM embedding_models "
                "WHERE name = 'root-1 test model' RETURNING id",
                (vector, track_id, sid))
    cur.execute("INSERT INTO embedding_segments (embedding_id, segment_index, vector) "
                "VALUES (%s, 0, %s::vector)", (cur.fetchone()[0], vector))
    cur.execute("INSERT INTO audio_features (track_id, analysis_source_id) VALUES (%s, %s)",
                (track_id, sid))
    cur.execute("INSERT INTO track_instruments (track_id, instruments, analysis_source_id, "
                "analysis_version) VALUES (%s, '{}', %s, 2)", (track_id, sid))
    return str(track_id), sid


def _queued(cur, title):
    """Is the track in the queue of either analysis pass — their own SQL."""
    from database import get_db_context
    import analysis_pace
    import embeddings
    params = {"min_seconds": 10, "reanalyze": False}
    out = {}
    with get_db_context() as db:
        for name, sql in (("embeddings", embeddings.PENDING_SQL + " AND q.embedding_pending"),
                          ("features", embeddings.PENDING_SQL + " AND q.features_pending"),
                          ("instruments", analysis_pace.INSTRUMENTS_PENDING_SQL)):
            rows = db.execute(text(f"SELECT 1 FROM ({sql}) q JOIN tracks tt "
                                   f"ON tt.id = q.track_id WHERE tt.title = :title"),
                              {**params, "title": title}).fetchall()
            out[name] = bool(rows)
    return out


def _sources(cur, track_id):
    cur.execute("SELECT s.media_file_id, mf.file_path FROM analysis_sources s "
                "LEFT JOIN media_files mf ON mf.id = s.media_file_id WHERE s.track_id = %s",
                (track_id,))
    return cur.fetchall()


@pytest.fixture
def scanned_library(cur, library, main_module, monkeypatch):
    """That demonstration's set-up on a real scan: an analysed album (Pulse
    Archive, two tracks) and a probe EP nobody analysed or played."""
    _flac(library / "Ostrava Unit" / "Pulse Archive" / "01.flac", 1, "Carrier", track=1)
    _flac(library / "Ostrava Unit" / "Pulse Archive" / "02.flac", 2, "Relay", track=2)
    _flac(library / "Q2 Probe" / "Probe EP" / "01.flac", 3, "Probe B",
          artist="Q2 Probe", album="Probe EP")
    _scan(main_module, monkeypatch, False)
    analysed = {t: _analyse(cur, t) for t in ("Carrier", "Relay")}
    for t in ("Carrier", "Relay"):
        assert _queued(cur, t) == {"embeddings": False, "features": False, "instruments": False}
    assert _queued(cur, "Probe B") == {"embeddings": True, "features": True, "instruments": True}
    return analysed


def _move(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)


def _remove_away(main_module):
    """The Library's Away row: Remove, then the question's yes."""
    asyncio.run(main_module.scan_away())
    assert _job_ended(main_module)
    plan = main_module._scan_state["prune_plan"]
    assert plan["kind"] == "away"
    _answer(main_module, plan["id"], True)
    return plan


def test_a_folder_that_goes_and_comes_back_loses_nothing(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """That demonstration's last steps: two folders moved out, Rescan; the folders
    back, "Scan for new". Before ROOT-1 the Rescan deleted, unasked, both
    albums with their own rows and the probe nobody had played or analysed,
    and the return re-analysed the album."""
    cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE title = 'Pulse Archive'",
                (str(uuid.uuid4()),))
    cur.execute("SELECT id, musicbrainz_id FROM albums ORDER BY title")
    albums = cur.fetchall()
    files = _files(cur)
    away = tmp_path / "away"
    _move(library / "Ostrava Unit", away / "Ostrava Unit")
    _move(library / "Q2 Probe", away / "Q2 Probe")
    (library / "Keep").mkdir()                    # the root itself stays reachable
    _flac(library / "Keep" / "01.flac", 9, "Anchor", artist="Keeper", album="Keep")

    state = _rescan(main_module, monkeypatch)

    assert state["prune_plan"] is None            # nothing to remove, nothing asked
    assert state["result"]["prune"]["away"] == 2
    assert _away(cur) == ["Probe EP", "Pulse Archive"]
    assert sorted(_files(cur)) == sorted(files + ["Keep/01.flac"])
    cur.execute("SELECT id, musicbrainz_id FROM albums WHERE title <> 'Keep' ORDER BY title")
    assert cur.fetchall() == albums               # the albums, their MusicBrainz match
    assert settings_router._library_state()["away"] == {"albums": 2, "copies": 2, "files": 0}
    for title in ("Carrier", "Relay", "Probe B"):  # nothing reads a copy that is away
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}

    _move(away / "Ostrava Unit", library / "Ostrava Unit")
    _move(away / "Q2 Probe", library / "Q2 Probe")
    _scan(main_module, monkeypatch, False)                   # "Scan for new"

    assert (state["result"]["back"], state["result"]["added"]) == (2, 0)
    assert _away(cur) == []
    for title, (track_id, sid) in scanned_library.items():
        [(mf_id, path)] = _sources(cur, track_id)
        assert path.endswith(f"Pulse Archive/0{1 if title == 'Carrier' else 2}.flac")
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}
    assert _queued(cur, "Probe B") == {"embeddings": True, "features": True, "instruments": True}


def test_a_copy_found_again_elsewhere_is_asked_about_apart_and_its_analysis_follows(
        cur, library, main_module, monkeypatch, scanned_library):
    """A folder moved within the library: the same Rescan adds the new path
    as a copy of its own, and the old copy — every track held by the new one
    — is a copy to remove, named apart from missing music."""
    _move(library / "Ostrava Unit" / "Pulse Archive",
          library / "Ostrava Unit" / "Pulse Archive (2019)")

    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["counts"] == {"files": 0, "copies": 1, "uncut": 0, "tracks": 0,
                                             "albums": 0, "artists": 0, "away": 0}
    assert _away(cur) == ["Pulse Archive"]        # not read while the question waits
    _answer(main_module, state["prune_plan"]["id"], True)

    for title, (track_id, _sid) in scanned_library.items():
        [(mf_id, path)] = _sources(cur, track_id)
        assert "Pulse Archive (2019)/" in path
        cur.execute("SELECT is_analysis_source FROM media_files WHERE id = %s", (mf_id,))
        assert cur.fetchone()[0] is True
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}
    cur.execute("SELECT count(*) FROM album_variants av JOIN albums a ON a.id = av.album_id "
                "WHERE a.title = 'Pulse Archive'")
    assert cur.fetchone()[0] == 1


def _scoped(main_module, monkeypatch, folder, prune):
    """A walk of one folder: a scoped Rescan (prune), or the watcher's or
    "Scan for new"'s walk of it (no question)."""
    from canon import post_import
    from config import settings
    monkeypatch.setattr(post_import, "run", _post_import)
    main_module.request_scan({f"{settings.music_host_path}/{folder}": True}, prune=prune)
    main_module._scan_thread.join()
    return main_module._scan_state


def _copies(cur, album="Pulse Archive"):
    cur.execute("""SELECT av.directory_path, av.absent_since IS NOT NULL FROM album_variants av
                     JOIN albums a ON a.id = av.album_id WHERE a.title = %s ORDER BY 1""", (album,))
    return [("/".join(Path(p).parts[-3:]), away) for p, away in cur.fetchall()]


def _a_box_copied_then_its_old_folder_removed(cur, library, main_module, monkeypatch):
    """B-128's history: the album copied to a folder outside the one it was
    in and scanned (its files join the same tracks), the old folder removed
    later, a walk of the folder that held it — the old copy away."""
    import shutil
    _flac(library / "Ostrava Unit" / "Second Signal" / "01.flac", 7, "Beacon",
          album="Second Signal")                  # the folder still walks something
    _scan(main_module, monkeypatch, False)
    shutil.copytree(library / "Ostrava Unit" / "Pulse Archive",
                    library / "Classical" / "Ostrava Unit" / "Pulse Archive")
    _scan(main_module, monkeypatch, False)
    cur.execute("SELECT count(*) FROM tracks WHERE title IN ('Carrier', 'Relay')")
    assert cur.fetchone()[0] == 2                 # one track each, two copies
    shutil.rmtree(library / "Ostrava Unit" / "Pulse Archive")
    state = _scoped(main_module, monkeypatch, "Ostrava Unit", False)
    assert state["result"]["away"] == 1          # said, found elsewhere or not (review round 1, L4)
    assert _copies(cur) == [("Classical/Ostrava Unit/Pulse Archive", False),
                            ("Music/Ostrava Unit/Pulse Archive", True)]


def test_a_copy_moved_out_of_the_rescans_folder_long_ago_is_found_again_elsewhere(
        cur, library, main_module, monkeypatch, scanned_library):
    """B-128 (LIBRARY-FIXES-1 §2): a Rescan of the folder that held the old
    copy walks nothing of the new one, yet the database holds the new copy
    present — so the old copy is offered as found again elsewhere, not kept
    as away. Red before: found elsewhere wanted the new copy's files in the
    Rescan's own walk."""
    _a_box_copied_then_its_old_folder_removed(cur, library, main_module, monkeypatch)

    state = _scoped(main_module, monkeypatch, "Ostrava Unit", True)
    assert state["prune_plan"]["counts"] == {"files": 0, "copies": 1, "uncut": 0, "tracks": 0,
                                             "albums": 0, "artists": 0, "away": 0}
    _answer(main_module, state["prune_plan"]["id"], True)

    assert _copies(cur) == [("Classical/Ostrava Unit/Pulse Archive", False)]
    for title, (track_id, _sid) in scanned_library.items():
        [(_mf_id, path)] = _sources(cur, track_id)
        assert "Classical/Ostrava Unit/Pulse Archive/" in path
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}


def test_a_copy_found_through_the_databases_word_loses_nothing_when_that_word_was_stale(
        cur, library, main_module, monkeypatch, scanned_library):
    """The threat of §2.2: the other copy is gone too, outside the Rescan's
    folder, and nothing has judged it yet. The yes removes only the old
    copy's rows; the tracks, their analysis and the other copy's rows stay,
    and the next walk that judges the other copy sets it away."""
    import shutil
    _a_box_copied_then_its_old_folder_removed(cur, library, main_module, monkeypatch)
    shutil.rmtree(library / "Classical")

    state = _scoped(main_module, monkeypatch, "Ostrava Unit", True)
    assert state["prune_plan"]["counts"]["copies"] == 1
    _answer(main_module, state["prune_plan"]["id"], True)

    assert _copies(cur) == [("Classical/Ostrava Unit/Pulse Archive", False)]
    for title, (track_id, _sid) in scanned_library.items():
        cur.execute("SELECT count(*) FROM tracks WHERE id = %s", (track_id,))
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM embeddings WHERE track_id = %s", (track_id,))
        assert cur.fetchone()[0] == 1
    _scan(main_module, monkeypatch, False)        # "Scan for new" over the whole library
    assert _copies(cur) == [("Classical/Ostrava Unit/Pulse Archive", True)]


def test_a_copy_away_while_another_is_found_keeps_one_analysis(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The card's copy away while the disk holds the album: plays take the
    copy found at once; the analysis stays where it was made (nothing is
    pending, nothing re-analysed) until the copy away is removed, when it
    follows the copy found by its fingerprint."""
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    _rescan(main_module, monkeypatch)
    assert _away(cur) == ["Pulse Archive"]
    for name in ("01.flac", "02.flac"):
        target = library / "Disk" / "Pulse Archive" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((tmp_path / "card" / "Ostrava Unit" / "Pulse Archive" / name).read_bytes())

    _scan(main_module, monkeypatch, False)

    for title, (track_id, _sid) in scanned_library.items():
        [(mf_id, path)] = _sources(cur, track_id)
        assert "Ostrava Unit/Pulse Archive/" in path
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}
    # a play of the album takes the copy found, not the one away
    from routers import player
    cur.execute("SELECT id FROM albums WHERE title = 'Pulse Archive'")
    picked = [r["id"] for r in player._album_rows(str(cur.fetchone()[0]))]
    cur.execute("SELECT file_path FROM media_files WHERE id = ANY(%s)", (picked,))
    assert len(picked) == 2 and all("Disk/" in p for (p,) in cur.fetchall())

    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["counts"]["copies"] == 1
    _answer(main_module, state["prune_plan"]["id"], True)

    assert _away(cur) == []
    assert state["result"]["prune"]["relinked"] == 2
    for title, (track_id, _sid) in scanned_library.items():
        [(mf_id, path)] = _sources(cur, track_id)
        assert "Disk/Pulse Archive/" in path
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}


def test_an_equal_copy_back_leaves_the_analysis_where_it_is(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The card goes, a copy of the album comes to the disk, the card comes
    back: no step re-analyses the same audio."""
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    _rescan(main_module, monkeypatch)
    for name in ("01.flac", "02.flac"):
        target = library / "Disk" / "Pulse Archive" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((tmp_path / "card" / "Ostrava Unit" / "Pulse Archive" / name).read_bytes())
    _scan(main_module, monkeypatch, False)
    _move(tmp_path / "card" / "Ostrava Unit", library / "Ostrava Unit")

    state = _scan(main_module, monkeypatch, False)

    assert state["result"]["back"] == 1
    for title in ("Carrier", "Relay"):
        assert _queued(cur, title) == {"embeddings": False, "features": False, "instruments": False}


def test_a_track_away_streams_and_a_present_copy_plays_first(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The queue's way in: a present copy outranks one that is away, and a
    track only away streams — a copy that does not open here now is never a
    way in (before 2026-11-24 it opened its missing file, a 404)."""
    from playback import substitute
    from playback.queue import QueueItem
    carrier, _ = scanned_library["Carrier"]
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    _rescan(main_module, monkeypatch)
    item = QueueItem(track_id=carrier, media_file_id=None, source={"kind": "track"},
                     title="Carrier")

    assert substitute.native_plays([item], None, None) == [{"kind": "pending"}]

    target = library / "Disk" / "Pulse Archive" / "01.flac"
    target.parent.mkdir(parents=True)
    target.write_bytes((tmp_path / "card" / "Ostrava Unit" / "Pulse Archive" / "01.flac").read_bytes())
    _scan(main_module, monkeypatch, False)

    [present] = substitute.native_plays([item], None, None)
    assert present["path"].endswith("Disk/Pulse Archive/01.flac")


def test_the_albums_away_are_removed_only_from_their_row_and_as_today(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The explicit removal deletes what the prune deleted before copies
    could be away: the files, the tracks only they held, the copy, the album
    with its own rows. Asked first; a no keeps them."""
    _move(library / "Q2 Probe", tmp_path / "away" / "Q2 Probe")
    _rescan(main_module, monkeypatch)
    asyncio.run(main_module.scan_away())
    assert _job_ended(main_module)
    plan = main_module._scan_state["prune_plan"]
    assert plan["counts"] == {"files": 1, "copies": 0, "uncut": 0, "tracks": 1, "albums": 1,
                              "artists": 1, "away": 0, "files_away": 0}
    _answer(main_module, plan["id"], False)
    assert _away(cur) == ["Probe EP"]

    _remove_away(main_module)

    assert _away(cur) == []
    cur.execute("SELECT count(*) FROM albums WHERE title = 'Probe EP'")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM tracks WHERE title = 'Probe B'")
    assert cur.fetchone()[0] == 0


def test_another_master_at_the_old_place_is_analysed_as_new(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """A file that returns with other audio under the same tags is another
    master: its fingerprint matches nothing kept, so it is analysed."""
    back = _away_and_removed(main_module, monkeypatch, library, tmp_path)
    _flac(library / "Ostrava Unit" / "Pulse Archive" / "01.flac", 41, "Carrier", track=1)
    _move(back / "Pulse Archive" / "02.flac",
          library / "Ostrava Unit" / "Pulse Archive" / "02.flac")

    state = _scan(main_module, monkeypatch, False)

    assert state["result"]["relinked"] == 1
    assert _queued(cur, "Carrier") == {"embeddings": True, "features": True, "instruments": True}
    assert _queued(cur, "Relay") == {"embeddings": False, "features": False, "instruments": False}


def _away_and_removed(main_module, monkeypatch, library, tmp_path, folder="Ostrava Unit"):
    """A folder moved out, a Rescan that sets its copies aside, and their
    removal from the Away row: the analysis stays, unlinked."""
    away = tmp_path / "away"
    _move(library / folder, away / folder)
    _rescan(main_module, monkeypatch)
    _remove_away(main_module)
    return away / folder


def test_a_returned_file_the_canon_re_keys_gets_its_analysis_back(
        cur, library, main_module, monkeypatch, tmp_path, request):
    """The returned file is minted under the track its identity names — the
    artist layer reads "Bjork" as MusicBrainz's "Björk" (the unaccent fold,
    CANON-SYNC-1) at the import — and is linked to the track that kept the
    analysis."""
    from canon import post_import
    from tests.mb_fakes import Slice, mbid
    Slice(cur).artist(mbid(), "Björk")
    request.addfinalizer(lambda: cur.execute(
        "TRUNCATE mb_artist, mb_artist_alias, artist_loose_candidates CASCADE"))

    def canon_then_relink(state, result, since, **kw):
        post_import.relink(state, result)

    _flac(library / "Bjork" / "Vespertine" / "01.flac", 7, "Hidden Place",
          artist="Bjork", album="Vespertine")
    _flac(library / "Keep" / "01.flac", 9, "Anchor", artist="Keeper", album="Keep")
    _scan(main_module, monkeypatch, False, canon_then_relink)   # the reading names the artist
    cur.execute("SELECT ar.name FROM track_artists ta JOIN artists ar ON ar.id = ta.artist_id "
                "JOIN tracks t ON t.id = ta.track_id WHERE t.title = 'Hidden Place'")
    assert cur.fetchall() == [("Björk",)]
    track_id, _sid = _analyse(cur, "Hidden Place")
    away = tmp_path / "away"
    _move(library / "Bjork", away / "Bjork")
    _scan(main_module, monkeypatch, True, canon_then_relink)
    _remove_away(main_module)
    assert _sources(cur, track_id) == [(None, None)]
    _move(away / "Bjork", library / "Bjork")

    state = _scan(main_module, monkeypatch, False, canon_then_relink)  # minted as "Björk", re-linked

    assert state["result"]["relinked"] == 1
    [(mf_id, path)] = _sources(cur, track_id)
    assert path.endswith("Vespertine/01.flac")
    assert _queued(cur, "Hidden Place") == {"embeddings": False, "features": False, "instruments": False}


def test_what_a_scan_left_unlinked_the_next_scan_links(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The look is the state's, not one run's files: a return scanned while
    the files could not be compared (no fpcalc; a cancel or a restart leaves
    the same state) is linked by the next scan, which finds nothing new."""
    import provenance
    back = _away_and_removed(main_module, monkeypatch, library, tmp_path)
    _move(back, library / "Ostrava Unit")
    real_which = provenance.shutil.which
    monkeypatch.setattr(provenance.shutil, "which",
                        lambda name: None if name == "fpcalc" else real_which(name))

    state = _scan(main_module, monkeypatch, False)
    assert "relinked" not in state["result"]
    assert _queued(cur, "Carrier") == {"embeddings": True, "features": True, "instruments": True}

    monkeypatch.setattr(provenance.shutil, "which", real_which)
    state = _scan(main_module, monkeypatch, False)

    assert state["result"]["added"] == 0
    assert state["result"]["relinked"] == 2
    assert _queued(cur, "Carrier") == {"embeddings": False, "features": False, "instruments": False}


def test_another_length_under_the_same_fingerprint_is_not_linked(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The fingerprint covers fpcalc's first 120 s; the duration is the
    other half of what a seal binds. A cut of another length is another
    material, analysed as new."""
    track_id, sid = scanned_library["Carrier"]
    cur.execute("UPDATE analysis_sources SET duration_seconds = duration_seconds + 95 "
                "WHERE id = %s", (sid,))
    back = _away_and_removed(main_module, monkeypatch, library, tmp_path)
    _move(back, library / "Ostrava Unit")

    state = _scan(main_module, monkeypatch, False)

    assert state["result"]["relinked"] == 1       # Relay; Carrier's length differs
    assert _queued(cur, "Carrier") == {"embeddings": True, "features": True, "instruments": True}
    assert _queued(cur, "Relay") == {"embeddings": False, "features": False, "instruments": False}


def test_the_import_links_after_its_canon_and_before_the_notary(monkeypatch):
    """post_import.run's order: the canon may move a returned file onto the
    track that kept the analysis, so the re-link comes after it; the notary
    is woken last, over what both left."""
    import notary
    from canon import migrations, post_import, scrobbles
    from routers import settings as settings_router_mod
    import provenance
    done = []
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: done.append("canon") or {})
    monkeypatch.setattr(settings_router_mod, "mb_load_active", lambda: True)   # the MB tier defers
    monkeypatch.setattr(provenance, "relink_returned_files",
                        lambda **kw: done.append("relink") or 0)
    monkeypatch.setattr(notary, "wake", lambda *a, **kw: done.append("notary"))
    monkeypatch.setattr(scrobbles, "wake", lambda: done.append("scrobbles"))
    monkeypatch.setattr(settings_router_mod, "notify_library_subscribers", lambda: None)

    post_import.run({"cancel_requested": False, "progress": ""}, {}, None)

    assert done == ["canon", "relink", "notary", "scrobbles"]


class _QueueRead(Exception):
    pass


@pytest.mark.parametrize("module, cls, method", [
    ("embeddings", "AudioEmbeddingGenerator", "sonic_pass"),
    ("audio_analysis", "AudioAnalyzer", "instrument_pass"),
])
def test_each_analysis_pass_links_returned_files_before_it_reads_its_queue(
        monkeypatch, module, cls, method):
    """A canon pass that re-keys later than the import (the AI tier, a
    MusicBrainz answer) leaves its returned file to the next pass, which
    links it — within the pass's own scope — before it reads what is
    pending; a failed look does not stop the pass."""
    import importlib
    import provenance
    mod = importlib.import_module(module)
    monkeypatch.setattr(provenance, "require_fingerprinter", lambda: None)
    order = []

    def relink(track_ids, **kw):
        order.append(("relink", track_ids))
        raise RuntimeError("a deadlock, say")

    def queue():
        order.append(("queue", None))
        raise _QueueRead

    monkeypatch.setattr(provenance, "relink_returned_files", relink)
    monkeypatch.setattr(mod, "get_db_context", queue)
    instance = object.__new__(getattr(mod, cls))

    with pytest.raises(_QueueRead):
        getattr(instance, method)(track_ids=["t-1"])

    assert order == [("relink", ["t-1"]), ("queue", None)]


def test_a_folder_swapped_for_a_link_is_missing_at_the_yes_as_in_the_walk(
        cur, library, main_module, monkeypatch, tmp_path):
    """The walk never enters a link to a folder, so its copy is away; the
    yes to removing it, which could open its files through the link, judges
    as the walk did and removes them as asked."""
    (library / "A").mkdir()
    (library / "A" / "01.flac").touch()
    _owned_file(cur, "A")
    _owned_file(cur, "Linked")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "01.flac").touch()
    os.symlink(elsewhere, library / "Linked")
    _rescan(main_module, monkeypatch)
    assert _away(cur) == ["Linked"]

    _remove_away(main_module)

    assert main_module._scan_state["result"]["prune"]["pruned"] == 1
    assert _catalog(cur) == ["A"]


def test_a_file_that_matched_nothing_is_not_fingerprinted_again(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """Another master returned: compared once, it matches nothing, and the
    next imports and passes do not decode it again while nothing changed."""
    import provenance
    back = _away_and_removed(main_module, monkeypatch, library, tmp_path)
    (back / "Pulse Archive" / "01.flac").unlink()
    _flac(back / "Pulse Archive" / "01.flac", 41, "Carrier", track=1)
    _move(back, library / "Ostrava Unit")
    decoded = []
    real = provenance.chromaprint_file
    monkeypatch.setattr(provenance, "chromaprint_file",
                        lambda path, *a: decoded.append(path) or real(path, *a))

    _scan(main_module, monkeypatch, False)
    assert sorted(Path(p).name for p in decoded) == ["01.flac", "02.flac"]
    decoded.clear()

    _scan(main_module, monkeypatch, False)
    assert provenance.relink_returned_files() == 0

    assert decoded == []
    assert _queued(cur, "Carrier") == {"embeddings": True, "features": True, "instruments": True}


def test_a_new_file_in_a_folder_away_brings_its_copy_back(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """A file read into a copy that is away makes it present; the files
    still missing are then a copy's missing files, asked about at a Rescan."""
    _move(library / "Ostrava Unit", tmp_path / "away" / "Ostrava Unit")
    _rescan(main_module, monkeypatch)
    assert _away(cur) == ["Pulse Archive"]
    _flac(library / "Ostrava Unit" / "Pulse Archive" / "03.flac", 5, "Bonus", track=3)

    _scan(main_module, monkeypatch, False)

    assert _away(cur) == []
    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["counts"]["files"] == 2


def test_a_copy_at_the_hqplayer_is_a_copy_found_elsewhere(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The disk moved to the HQPlayer's box and its library synced: the
    local copy is a copy to remove, asked about apart, not a copy away."""
    cur.execute("INSERT INTO hqp_endpoints (name, host, port) VALUES ('Box', 'box.lan', 4321) "
                "RETURNING id")
    endpoint = cur.fetchone()[0]
    cur.execute("""INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id)
                   SELECT album_id, '/mnt/disk/Pulse Archive', 'hqplayer', %s
                   FROM album_variants WHERE directory_path LIKE '%%/Pulse Archive' RETURNING id""",
                (endpoint,))
    hv = cur.fetchone()[0]
    cur.execute("""INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path)
                   SELECT track_id, %s, '/mnt/disk/' || track_id FROM media_files
                   WHERE file_path LIKE '%%/Pulse Archive/%%'""", (hv,))
    _move(library / "Ostrava Unit", tmp_path / "gone" / "Ostrava Unit")

    state = _rescan(main_module, monkeypatch)

    assert state["prune_plan"]["counts"]["copies"] == 1
    assert state["prune_plan"]["counts"]["away"] == 0   # asked about, not kept away


def test_one_copy_must_hold_every_track_to_count_as_found(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """Two copies each holding part of the album are not a copy of it: the
    copy whose files are gone is away, not asked to be removed."""
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    for i, name in enumerate(("01.flac", "02.flac")):
        target = library / f"Part {i}" / "Pulse Archive" / name
        target.parent.mkdir(parents=True)
        target.write_bytes((tmp_path / "card" / "Ostrava Unit" / "Pulse Archive" / name).read_bytes())
    _scan(main_module, monkeypatch, False)

    state = _rescan(main_module, monkeypatch)

    assert _away(cur) == ["Pulse Archive"]
    assert state["prune_plan"] is None


def _also_on_a_compilation(library, src: Path, album="Best Of"):
    import mutagen
    target = library / "Compilation" / album / src.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(src.read_bytes())
    tags = mutagen.File(target)
    tags["album"] = album
    tags.save()
    return target


def _elected(cur, title):
    cur.execute("SELECT mf.file_path FROM media_files mf JOIN tracks t ON t.id = mf.track_id "
                "WHERE t.title = %s AND mf.is_analysis_source", (title,))
    return cur.fetchone()[0]


def test_a_track_another_album_holds_is_analysed_there_only_while_it_lacks_analysis(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """While its copy is away, a track another album also holds is analysed
    from that album's file if it has no analysis yet; a track analysed
    already keeps its source (unplugging a card re-analyses nothing). Back,
    the rule elects again: the first rip."""
    _also_on_a_compilation(library, library / "Q2 Probe" / "Probe EP" / "01.flac", "Probes")
    _also_on_a_compilation(library, library / "Ostrava Unit" / "Pulse Archive" / "01.flac")
    _scan(main_module, monkeypatch, False)
    _move(library / "Q2 Probe", tmp_path / "card" / "Q2 Probe")
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")

    _rescan(main_module, monkeypatch)

    assert "Compilation/Probes/01.flac" in _elected(cur, "Probe B")
    assert _queued(cur, "Probe B") == {"embeddings": True, "features": True, "instruments": True}
    assert "Pulse Archive/01.flac" in _elected(cur, "Carrier")
    assert _queued(cur, "Carrier") == {"embeddings": False, "features": False, "instruments": False}

    _move(tmp_path / "card" / "Q2 Probe", library / "Q2 Probe")
    _scan(main_module, monkeypatch, False)

    assert "Probe EP/01.flac" in _elected(cur, "Probe B")


def test_a_queued_file_of_a_copy_set_aside_moves_to_a_present_copy(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library, scratch_dsn):
    """A slot queued on the card's file moves to the disk's copy of the
    track when the card's copy is set aside, as when files go; a track with
    no other copy keeps its file."""
    from playback.queue import QueueItem, rebind_origins
    _also_on_a_compilation(library, library / "Ostrava Unit" / "Pulse Archive" / "01.flac")
    _scan(main_module, monkeypatch, False)
    cur.execute("SELECT mf.id, mf.track_id::text, mf.file_path FROM media_files mf JOIN tracks t ON t.id = mf.track_id "
                "WHERE mf.file_path LIKE '%%/Pulse Archive/%%' ORDER BY t.title")
    (carrier_mf, carrier, carrier_path), (relay_mf, relay, relay_path) = cur.fetchall()
    slots = [QueueItem(track_id=tid, media_file_id=mid, title="",
                       source={"kind": "file", "path": path, "format": "FLAC"})
             for mid, tid, path in ((carrier_mf, carrier, carrier_path), (relay_mf, relay, relay_path))]
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    listener = psycopg2.connect(scratch_dsn)
    listener.autocommit = True
    listener.cursor().execute("LISTEN sautium_files_removed")

    _rescan(main_module, monkeypatch)

    # a round trip: every notice committed before it is here, which a bare poll() may miss
    listener.cursor().execute("SELECT 1")
    assert [n.channel for n in listener.notifies] == ["sautium_files_removed"]
    listener.close()
    moved, kept = rebind_origins(slots)
    assert "Compilation/Best Of/01.flac" in moved["source"]["path"]
    assert kept is None


def test_a_copy_found_elsewhere_and_kept_is_away(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """The question about a copy found again elsewhere answered Keep: the
    copy stays, away — nothing reads it, a play takes the copy found."""
    from routers import player
    _move(library / "Ostrava Unit" / "Pulse Archive",
          library / "Ostrava Unit" / "Pulse Archive (2019)")
    state = _rescan(main_module, monkeypatch)
    assert state["prune_plan"]["counts"]["copies"] == 1
    assert _away(cur) == ["Pulse Archive"]

    _answer(main_module, state["prune_plan"]["id"], False)

    assert _away(cur) == ["Pulse Archive"]
    cur.execute("SELECT id FROM albums WHERE title = 'Pulse Archive'")
    picked = [r["id"] for r in player._album_rows(str(cur.fetchone()[0]))]
    cur.execute("SELECT file_path FROM media_files WHERE id = ANY(%s)", (picked,))
    assert all("(2019)/" in p for (p,) in cur.fetchall())


def test_coverage_and_the_trail_count_what_the_passes_read(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """An unanalysed album away leaves the Library's "left" figures and the
    analysis trail, as it leaves the queues."""
    import analysis_pace
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    _move(library / "Q2 Probe", tmp_path / "card" / "Q2 Probe")
    assert settings_router._analysis_pending() is True   # Probe B, unanalysed, here

    _rescan(main_module, monkeypatch)

    assert settings_router._analysis_pending() is False
    stats = main_module.get_stats()
    assert stats["analysable_tracks"] == stats["tracks_with_embeddings"] == 2


def test_a_bursts_canon_leaves_the_scans_outcome_on_the_screen(cur, library, main_module, monkeypatch):
    """PI-NODE-2B §8.17: the Library read "Canonicalizing (MusicBrainz)…" with
    `running: false` — the canon after a burst's last round wrote its own
    lines over the round's outcome, and nothing wrote after it."""
    _flac(library / "Ostrava Unit" / "Pulse Archive" / "01.flac", 1, "Carrier", track=1)
    during = []

    def canon(state, result, since, **kw):
        during.append(state["progress"])
        state["progress"] = "Canonicalizing (MusicBrainz)..."
    state = _scan(main_module, monkeypatch, False, post=canon)
    assert during == ["Scan complete"] and not state["running"]
    assert state["progress"] == "Scan complete"


def test_the_lyrics_row_counts_the_tracks_that_are_here(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    """PI-NODE-2B L6: the Lyrics row read `7 / 2 186` beside analysis rows of
    93 — its denominator counted the albums that were away. Both of its
    figures now name the tracks with a copy that is here; the Tracks cell
    still counts the library, away albums included."""
    cur.execute("""INSERT INTO track_lyrics (track_id, source, plain_lyrics)
                   SELECT id, 'lrclib', 'la' FROM tracks WHERE title IN ('Carrier', 'Probe B')""")
    stats = main_module.get_stats()
    assert (stats["total_tracks"], stats["present_tracks"], stats["tracks_with_lyrics"]) == (3, 3, 2)

    _move(library / "Q2 Probe", tmp_path / "card" / "Q2 Probe")
    _rescan(main_module, monkeypatch)

    stats = main_module.get_stats()
    assert (stats["total_tracks"], stats["present_tracks"], stats["tracks_with_lyrics"]) == (3, 2, 1)
    lib = settings_router._library_state()
    assert (lib["total_tracks"], lib["present_tracks"], lib["lyrics_done"]) == (3, 2, 1)


def test_a_cover_asked_for_a_copy_away_is_deferred_and_nothing_pinned(
        cur, library, main_module, monkeypatch, tmp_path, scanned_library):
    import covers
    from database import get_db_context
    from routers import covers as covers_route
    _move(library / "Ostrava Unit", tmp_path / "card" / "Ostrava Unit")
    _rescan(main_module, monkeypatch)
    cur.execute("SELECT id FROM media_files WHERE file_path LIKE '%/Pulse Archive/01.flac'")
    mf = cur.fetchone()[0]

    async def no_outside_art(source, url):
        raise AssertionError(f"a copy away asked {source} for {url}")
    monkeypatch.setattr(covers_route, "fetch_art", no_outside_art)
    cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid()")
    assert covers.look_on_disk(get_db_context, mf) == {mf: None}
    answer = asyncio.run(covers_route.get_cover_by_media(mf))
    assert (answer.status_code, answer.headers["cache-control"]) == (404, "public, max-age=60")

    cur.execute("SELECT count(*) FROM media_files WHERE cover_id IS NOT NULL")
    assert cur.fetchone()[0] == 0
