"""A library of several folders (LIBRARY-FOLDERS-1): two disks in the
automount's folder, each a folder of the library, real FLAC files scanned
through the one queue on the module's scratch database.

- One pulled: its albums are not connected (album_away 'disk'), the other's
  play; the queue hears each change once; back, nothing is lost.
- A Rescan with one out judges the folder that answers alone: a file
  deleted there is missing, nothing of the folder out is away (F14's case:
  a second disk's albums are never away while it is in).
- "Forget this disk and its albums", out or in: the plan's counts are what
  the yes removes; the listens and a heard track stay; an album held by a
  copy in the other folder stays; the row goes with the files.
- One album in two folders is one album with two copies.
"""

import asyncio
import shutil
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")
settings_router = pytest.importorskip("routers.settings")

import covers  # noqa: E402
import folder_pictures  # noqa: E402
import library_root  # noqa: E402
import scanner  # noqa: E402
from config import settings  # noqa: E402
from database import get_db_context  # noqa: E402
from tests.test_artist_photo_db import picture  # noqa: E402
from tests.test_library_reread_db import _flac, template  # noqa: E402,F401
from tests.test_scan_unreachable import (_answer, _job_ended, _post_import, _wait_until, cur, heard,  # noqa: E402,F401
                                         main_module)


@pytest.fixture
def disks(tmp_path, monkeypatch, cur, template, main_module):
    """The automount's folder with two disks plugged in — A holding "First
    Light" by Aurora, B holding "Night Walks" by Hidden Orchestra and a copy
    of "First Light" — each disk's Music a folder of the library, scanned.
    `pull(name)` takes a disk out (its mount point goes with it),
    `plug(name)` puts it back."""
    from canon import post_import
    root = tmp_path / "media" / "sautium"
    (root / ".names").mkdir(parents=True)
    (root / ".names" / "AAAA-1111").write_text("STICK A\n")
    (root / ".names" / "BBBB-2222").write_text("STICK B\n")
    a, b = root / "AAAA-1111", root / "BBBB-2222"
    _flac(template, a / "Music" / "Aurora" / "First Light" / "01.flac", "Dawn", "Aurora", "First Light", track=1)
    _flac(template, a / "Music" / "Aurora" / "First Light" / "02.flac", "Noon", "Aurora", "First Light", track=2)
    _flac(template, b / "Music" / "HO" / "Night Walks" / "01.flac", "Dusk", "Hidden Orchestra", "Night Walks",
          track=1)
    _flac(template, b / "Music" / "Aurora" / "First Light" / "01.flac", "Dawn", "Aurora", "First Light", track=1)
    mounted = {str(a): True, str(b): True}
    monkeypatch.setattr(settings, "sautium_library_roots", str(root))
    monkeypatch.setattr(settings, "music_library_path", "")
    monkeypatch.setattr(settings, "music_host_path", None)
    monkeypatch.setattr(library_root, "_mounts", lambda: dict(mounted))
    monkeypatch.setattr(post_import, "run", _post_import)
    folders = {name: library_root.add(str(root / f"{uuid}/Music"))["folder"]
               for name, uuid in (("A", "AAAA-1111"), ("B", "BBBB-2222"))}
    main_module.request_scan()
    main_module._scan_thread.join()
    away = tmp_path / "pulled"
    away.mkdir()

    def pull(name):
        disk = (a if name == "A" else b)
        mounted.pop(str(disk))
        shutil.move(str(disk), str(away / disk.name))
        scanner.look_all()                         # the mount table's wake

    def plug(name):
        disk = (a if name == "A" else b)
        shutil.move(str(away / disk.name), str(disk))
        mounted[str(disk)] = True
        scanner.look_all()
    return type("Disks", (), {"root": root, "folders": folders, "pull": staticmethod(pull),
                              "plug": staticmethod(plug), "a": a, "b": b})


def _album(cur, title):
    cur.execute("SELECT id::text FROM albums WHERE title = %s", (title,))
    return cur.fetchone()[0]


def _away_of(cur, album):
    from sql_queries import album_away
    from db_pool import db_query_one
    from playback.queue import reach_params
    return db_query_one(f"SELECT {album_away('%(a)s::uuid')} AS why", {"a": album, **reach_params()})["why"]


def _variants(cur, title):
    cur.execute("""SELECT av.directory_path, av.absent_since IS NOT NULL FROM album_variants av
                   JOIN albums al ON al.id = av.album_id WHERE al.title = %s ORDER BY 1""", (title,))
    return cur.fetchall()


def test_one_album_in_two_folders_is_one_album_with_two_copies(cur, disks):
    assert [Path(p).parts[-4] for p, _away in _variants(cur, "First Light")] == ["AAAA-1111", "BBBB-2222"]
    cur.execute("SELECT count(*) FROM albums WHERE title = 'First Light'")
    assert cur.fetchone()[0] == 1


def test_a_disk_pulled_is_not_connected_and_the_other_plays(cur, disks, monkeypatch):
    import playback.manager as manager_mod
    changes = []
    monkeypatch.setattr(manager_mod, "reach_changed", lambda: changes.append(scanner.gone_prefixes()))
    b_music = disks.folders["B"]["path"]
    disks.pull("B")
    assert scanner.gone_prefixes() == [b_music + "/"]
    assert _wait_until(lambda: changes == [[b_music + "/"]])      # the queue hears it once
    assert _away_of(cur, _album(cur, "Night Walks")) == "disk"     # not connected, never away
    assert _away_of(cur, _album(cur, "First Light")) is None       # its copy on A opens
    lib = settings_router._library_state()
    state = {f["name"]: (f["connected"], f["albums"], f["tracks"]) for f in lib["folders"]}
    assert state == {"STICK A · Music": (True, 1, 2), "STICK B · Music": (False, 2, 2)}
    assert lib["away"] == {"albums": 0, "copies": 0, "files": 0}
    scanner.look_all()
    assert len(changes) == 1                                       # looked again, nothing changed
    disks.plug("B")
    assert scanner.gone_prefixes() == []
    assert _wait_until(lambda: len(changes) == 2)
    assert _away_of(cur, _album(cur, "Night Walks")) is None


def test_a_rescan_with_a_disk_out_judges_the_folder_that_answers_alone(cur, disks, main_module, monkeypatch):
    (disks.a / "Music" / "Aurora" / "First Light" / "02.flac").unlink()
    disks.pull("B")
    main_module.request_scan(prune=True)
    main_module._scan_thread.join()
    state = main_module._scan_state
    assert state["progress"].startswith("Scan complete")
    assert "STICK B · Music was not scanned: it is not connected" in state["progress"]
    plan = state["prune_plan"]
    assert (plan["counts"]["files"], plan["counts"]["away"]) == (1, 0)
    assert plan["folders"] == [disks.folders["A"]["path"]]
    assert not any(away for _p, away in _variants(cur, "Night Walks") + _variants(cur, "First Light"))
    # "Scan for new" with B out sets nothing of B aside either
    main_module.request_scan()
    main_module._scan_thread.join()
    assert not any(away for _p, away in _variants(cur, "Night Walks"))


def _listen(cur, title):
    cur.execute("""INSERT INTO listening_history (track_id, started_at, duration_listened, completed, skipped)
                   SELECT id, now(), 200, TRUE, FALSE FROM tracks WHERE title = %s""", (title,))


def test_a_disk_out_is_forgotten_with_what_it_alone_held(cur, disks, main_module):
    _listen(cur, "Dusk")
    disks.pull("B")
    asyncio.run(main_module.scan_forget(disks.folders["B"]["id"]))
    assert _job_ended(main_module)
    asked = main_module._prune_plan_counts(main_module._scan_state["prune_plan"])
    assert (asked["kind"], asked["name"], asked["connected"], asked["disk"], asked["elsewhere"]) == (
        "folder", "STICK B · Music", False, True, False)
    # B's two files; "Night Walks" only it held; "First Light" stays, held by A; "Dusk" was heard
    assert (asked["files"], asked["copies"], asked["albums"], asked["tracks"]) == (1, 1, 1, 0)
    _answer(main_module, asked["id"], True)
    assert main_module._scan_state["result"]["prune"]["pruned"] == 2
    assert library_root.paths() == [disks.folders["A"]["path"]]
    cur.execute("SELECT count(*) FROM albums WHERE title = 'Night Walks'")
    assert cur.fetchone()[0] == 0
    assert [Path(p).parts[-4] for p, _a in _variants(cur, "First Light")] == ["AAAA-1111"]
    cur.execute("SELECT count(*) FROM tracks WHERE title = 'Dusk'")
    assert cur.fetchone()[0] == 1                                  # a heard track stays, to stream
    cur.execute("SELECT count(*) FROM listening_history")
    assert cur.fetchone()[0] == 1
    assert scanner.gone_prefixes() == []                           # its look went with it
    # plugged in again, it is a disk the library never had: offered, not joined
    disks.plug("B")
    library_root.count_new_disks()
    assert [d["uuid"] for d in library_root.new_disks()] == ["BBBB-2222"]


def test_a_folder_that_answers_is_forgotten_and_its_files_stay(cur, disks, main_module, monkeypatch):
    monkeypatch.setattr(library_root, "_counted", {})
    asyncio.run(main_module.scan_forget(disks.folders["A"]["id"]))
    assert _job_ended(main_module)
    asked = main_module._prune_plan_counts(main_module._scan_state["prune_plan"])
    # A's copy of "First Light" goes, the album stays with B's; "Noon" only A held, unheard
    assert (asked["connected"], asked["files"], asked["copies"], asked["tracks"]) == (True, 0, 1, 1)
    _answer(main_module, asked["id"], True)
    assert library_root.paths() == [disks.folders["B"]["path"]]
    assert (disks.a / "Music" / "Aurora" / "First Light" / "02.flac").exists()   # nothing on the disk
    # still plugged in, the disk is one the library never had: offered at once, with no plug
    # to wake a count (the box, 2026-11-26)
    assert _wait_until(lambda: [d["uuid"] for d in library_root.new_disks()] == ["AAAA-1111"])
    assert [Path(p).parts[-4] for p, _a in _variants(cur, "First Light")] == ["BBBB-2222"]


def test_a_no_to_the_forget_keeps_everything_and_a_scan_meanwhile_is_refused(cur, disks, main_module):
    from fastapi import HTTPException
    asyncio.run(main_module.scan_forget(disks.folders["B"]["id"]))
    assert _job_ended(main_module)
    plan = main_module._scan_state["prune_plan"]
    with pytest.raises(HTTPException) as busy:
        asyncio.run(main_module.scan_forget(disks.folders["A"]["id"]))
    assert busy.value.status_code == 409                           # one question at a time
    _answer(main_module, plan["id"], False)
    assert library_root.paths() == [disks.folders["A"]["path"], disks.folders["B"]["path"]]
    cur.execute("SELECT count(*) FROM media_files")
    assert cur.fetchone()[0] == 4
    with pytest.raises(HTTPException) as no:
        asyncio.run(main_module.scan_forget(10 ** 6))
    assert no.value.status_code == 404


def test_the_notice_of_a_disk_out_is_a_warning_and_leaves_when_it_is_back(cur, disks, monkeypatch):
    monkeypatch.setattr(settings_router, "_derived_since", {})
    key = f"library.folder_out.{disks.folders['B']['id']}"
    disks.pull("B")
    items = {n["key"]: n for n in settings_router._notice_items()}
    assert items[key]["kind"] == "warning"
    assert items[key]["data"]["name"] == "STICK B · Music" and items[key]["data"]["albums"] == 2
    assert not any(k.startswith("library.folder_out.") and k != key for k in items)
    disks.plug("B")
    assert not any(k.startswith("library.folder_out.") for k in (n["key"] for n in settings_router._notice_items()))


def test_every_tile_of_an_album_out_says_so(cur, disks, monkeypatch):
    """B-152: the album tiles beyond Home's shelves — the shared album
    hydrator (Similar albums, the assistant's blocks), Discovery's shuffle
    mosaic, the artist page, a release group's editions, a Listening
    history card of one album — carry the mark by the one definition
    (sql_queries.album_away): 'disk' while its folder is out, none when it
    is back or a copy elsewhere opens."""
    from entity_hydration import hydrate_albums
    from routers import artists, discovery, home, release_groups
    import routers.artists
    monkeypatch.setattr(routers.artists, "_is_discography_stale", lambda last: False, raising=False)
    night, first = _album(cur, "Night Walks"), _album(cur, "First Light")
    cur.execute("""INSERT INTO listening_sessions (origin, title, track_count, ended_at)
                   VALUES ('album', 'Night Walks', 1, now()) RETURNING id""")
    session = cur.fetchone()[0]
    cur.execute("""INSERT INTO session_tracks (session_id, position, track_id, album_id)
                   SELECT %s, 1, t.id, %s FROM tracks t WHERE t.title = 'Dusk'""", (session, night))
    cur.execute("SELECT ta.artist_id::text FROM track_artists ta JOIN tracks t ON t.id = ta.track_id "
                "WHERE t.title = 'Dusk'")
    artist = cur.fetchone()[0]

    def marks():
        tiles = {t["album_id"]: t["not_here"] for t in hydrate_albums([night, first])}
        shuffled = {a["id"]: a["not_here"] for a in discovery.shuffle_albums(limit=10, seed=1, offset=0)["albums"]}
        page = {a["id"]: a.get("not_here") for a in artists.get_artist(artist, sort="release_year", mbid=None)["albums"]}
        editions = {e["album_id"]: e["not_here"] for e in release_groups.get_release_group(night)["editions"]}
        cards = {c["album_id"]: c["not_here"] for c in home.get_listening_history(limit=5)["sessions"]}
        return tiles, shuffled, page, editions, cards

    for got in marks():
        assert got.get(night) is None and got.get(first) is None
    disks.pull("B")
    tiles, shuffled, page, editions, cards = marks()
    assert tiles == {night: "disk", first: None}                  # First Light opens from A
    assert shuffled[night] == "disk" and shuffled[first] is None
    assert page[night] == "disk" and editions[night] == "disk" and cards[night] == "disk"
    disks.plug("B")
    assert all(got.get(night) is None for got in marks())


def _artist_of(cur, title):
    cur.execute("SELECT ta.artist_id::text FROM track_artists ta JOIN tracks t ON t.id = ta.track_id "
                "WHERE t.title = %s AND ta.role = 'primary'", (title,))
    return cur.fetchone()[0]


def test_the_artist_pages_composed_shelf_says_an_album_out_too(cur, disks, monkeypatch):
    """B-152: an album the artist wrote for and performs on nowhere stands on
    their page's Composed shelf — its tile carries the mark as the Albums'
    do (its query had none)."""
    import routers.artists
    from routers import artists
    monkeypatch.setattr(routers.artists, "_is_discography_stale", lambda last: False, raising=False)
    aurora, night = _artist_of(cur, "Dawn"), _album(cur, "Night Walks")
    cur.execute("""INSERT INTO track_credits (track_id, artist_id, role, source, position)
                   SELECT t.id, %s, 'composer', 'tag', 0 FROM tracks t WHERE t.title = 'Dusk'""", (aurora,))

    def composed():
        return {a["id"]: a["not_here"] for a in artists.get_artist(aurora, sort="release_year", mbid=None)["composed"]}
    assert composed() == {night: None}
    disks.pull("B")
    assert composed() == {night: "disk"}
    disks.plug("B")
    assert composed() == {night: None}


def test_a_release_groups_tile_is_out_only_when_no_edition_of_it_opens(cur, disks, monkeypatch):
    """B-152: the artist page shows one tile for a release group of several
    editions; it took its primary edition's mark alone, so a group with an
    edition on the disk that is out read "not connected" while another
    edition played. It is out when none opens — on a disk when one is."""
    import uuid
    import routers.artists
    from routers import artists
    monkeypatch.setattr(routers.artists, "_is_discography_stale", lambda last: False, raising=False)
    aurora, night, first = _artist_of(cur, "Dawn"), _album(cur, "Night Walks"), _album(cur, "First Light")
    cur.execute("""INSERT INTO track_artists (track_id, artist_id, role)
                   SELECT t.id, %s, 'featured' FROM tracks t WHERE t.title = 'Dusk'""", (aurora,))
    cur.execute("UPDATE albums SET musicbrainz_id = %s WHERE id IN (%s, %s)", (str(uuid.uuid4()), night, first))
    # the edition on B leads the group (the shortest title): the tile was its mark alone
    cur.execute("UPDATE albums SET title = 'Night' WHERE id = %s", (night,))

    def tiles():
        return [(a["edition_count"], a["not_here"])
                for a in artists.get_artist(aurora, sort="release_year", mbid=None)["albums"]]
    assert tiles() == [(2, None)]
    disks.pull("B")                     # Night Walks out; First Light opens from A
    assert tiles() == [(2, None)]
    disks.pull("A")
    assert tiles() == [(2, "disk")]
    disks.plug("A")
    disks.plug("B")
    assert tiles() == [(2, None)]


def _away_in_both(disks, main_module, template):
    """A's copy of "First Light" and B's "Night Walks" away: every file of
    each gone, then a Rescan (B's "First Light" lacks "Noon", so A's copy is
    found nowhere else: away, not a copy to remove). A keeps an album of its
    own: a folder with no audio left is taken for one not mounted."""
    _flac(template, disks.a / "Music" / "Kept" / "01.flac", "Stay", "Kept", "Kept", track=1)
    shutil.rmtree(disks.a / "Music" / "Aurora" / "First Light")
    shutil.rmtree(disks.b / "Music" / "HO" / "Night Walks")
    main_module.request_scan(prune=True)
    main_module._scan_thread.join()
    assert main_module._scan_state["prune_plan"] is None          # set aside, nothing asked


def _plan_away(main_module, route, *args):
    asyncio.run(route(*args))
    assert _job_ended(main_module)
    return main_module._prune_plan_counts(main_module._scan_state["prune_plan"])


def _away_by_place(lib):
    return ({f["name"]: f["away_copies"] for f in lib["folders"]},
            (lib["elsewhere"] or {}).get("away_copies"),
            {**lib["away"], "waiting": sum(f["away_copies"] for f in lib["folders"] if not f["connected"])})


def test_a_folders_removal_of_its_albums_away_leaves_the_other_folders(cur, disks, main_module, template):
    """FOLDER-AWAY-1: each folder's row counts its own copies away, and its
    Remove asks about those alone, naming the folder in the question."""
    _away_in_both(disks, main_module, template)
    lib = settings_router._library_state()
    assert _away_by_place(lib) == ({"STICK A · Music": 1, "STICK B · Music": 1}, None,
                                   {"albums": 1, "copies": 2, "files": 0, "waiting": 0})

    asked = _plan_away(main_module, settings_router.remove_folder_away, disks.folders["A"]["id"])
    assert (asked["kind"], asked["name"], asked["disk"], asked["elsewhere"]) == ("away", "STICK A · Music", True, False)
    # A's copy; "First Light" stays with B's; "Noon" only it held, unheard
    assert (asked["copies"], asked["albums"], asked["tracks"]) == (1, 0, 1)
    _answer(main_module, asked["id"], True)

    assert [Path(p).parts[-4] for p, _a in _variants(cur, "First Light")] == ["BBBB-2222"]
    assert [away for _p, away in _variants(cur, "Night Walks")] == [True]   # B's, still away
    lib = settings_router._library_state()
    assert _away_by_place(lib) == ({"STICK A · Music": 0, "STICK B · Music": 1}, None,
                                   {"albums": 1, "copies": 1, "files": 0, "waiting": 0})


def test_a_folder_out_refuses_its_removal_and_the_away_rows_takes_what_can_go_now(cur, disks, main_module, template):
    """A folder out: its own Remove is refused in a removal's words (Q5), no
    plan made; the Away row's asks about what can go now — the number its
    button says, the sum less what waits (Q3)."""
    from fastapi import HTTPException
    _away_in_both(disks, main_module, template)
    disks.pull("B")
    lib = settings_router._library_state()
    places, _elsewhere, away = _away_by_place(lib)
    assert sum(places.values()) == away["copies"] == 2 and away["waiting"] == 1

    with pytest.raises(HTTPException) as refused:
        asyncio.run(settings_router.remove_folder_away(disks.folders["B"]["id"]))
    assert (refused.value.status_code, refused.value.detail) == (409, scanner.REMOVAL_UNREACHABLE)
    assert main_module._scan_state["prune_plan"] is None

    asked = _plan_away(main_module, settings_router.remove_away)
    assert asked["kind"] == "away" and "name" not in asked          # the library's: no place named
    assert asked["copies"] + asked["albums"] == away["copies"] - away["waiting"] == 1
    assert main_module._scan_state["prune_plan"]["folders"] == [disks.folders["A"]["path"]]
    _answer(main_module, asked["id"], True)
    assert [away for _p, away in _variants(cur, "Night Walks")] == [True]   # waits for B

    # B's alone left, out: the Away row's Remove is refused as its row's is
    with pytest.raises(HTTPException) as refused:
        asyncio.run(settings_router.remove_away())
    assert (refused.value.status_code, refused.value.detail) == (409, scanner.REMOVAL_UNREACHABLE)
    with pytest.raises(HTTPException) as no:
        asyncio.run(settings_router.remove_folder_away(10 ** 6))
    assert no.value.status_code == 404


def test_the_albums_away_elsewhere_go_with_no_folder_to_wait_for(cur, disks, main_module, template):
    """B leaves the library's list with its files: its copy away is
    Elsewhere's, counted on Elsewhere's row and removed from it with no
    folder to answer; the summed row and the places agree."""
    _away_in_both(disks, main_module, template)
    cur.execute("DELETE FROM library_folders WHERE id = %s", (disks.folders["B"]["id"],))
    library_root.invalidate()
    scanner.look_all()
    disks.pull("A")
    lib = settings_router._library_state()
    places, elsewhere, away = _away_by_place(lib)
    assert (places, elsewhere) == ({"STICK A · Music": 1}, 1)
    assert sum(places.values()) + elsewhere == away["copies"] == 2 and away["waiting"] == 1

    # A out: the Away row's still asks — about Elsewhere's, which waits for nothing
    asked = _plan_away(main_module, settings_router.remove_away)
    assert asked["copies"] + asked["albums"] == away["copies"] - away["waiting"] == 1
    _answer(main_module, asked["id"], False)

    asked = _plan_away(main_module, settings_router.remove_elsewhere_away)
    assert (asked["kind"], asked["name"], asked["elsewhere"], asked["albums"]) == ("away", None, True, 1)
    _answer(main_module, asked["id"], True)
    cur.execute("SELECT count(*) FROM albums WHERE title = 'Night Walks'")
    assert cur.fetchone()[0] == 0
    assert [away for _p, away in _variants(cur, "First Light")] == [True, False]   # A's waits; B's elsewhere stays
    lib = settings_router._library_state()
    assert _away_by_place(lib)[1:] == (0, {"albums": 0, "copies": 1, "files": 0, "waiting": 1})


def test_a_folders_rescan_walks_it_alone_and_asks_only_its_removals(cur, disks, main_module):
    """A folder's Rescan judges that folder alone and names it in its
    question; the library's Rescan judges both and names neither."""
    from fastapi import HTTPException
    (disks.a / "Music" / "Aurora" / "First Light" / "02.flac").unlink()       # a file missing in A
    (disks.b / "Music" / "Aurora" / "First Light" / "01.flac").unlink()       # B's copy, held by A's
    asyncio.run(settings_router.trigger_scan(prune=True, folder_id=disks.folders["A"]["id"]))
    main_module._scan_thread.join()
    plan = main_module._scan_state["prune_plan"]
    asked = main_module._prune_plan_counts(plan)
    assert (asked["kind"], asked["name"], asked["disk"], asked["files"], asked["copies"]) == (
        "rescan", "STICK A · Music", True, 1, 0)
    assert plan["folders"] == [disks.folders["A"]["path"]]
    assert not any(away for _p, away in _variants(cur, "First Light"))       # B was not judged
    _answer(main_module, plan["id"], False)

    main_module.request_scan(prune=True)
    main_module._scan_thread.join()
    asked = main_module._prune_plan_counts(main_module._scan_state["prune_plan"])
    assert (asked["files"], asked["copies"]) == (1, 1) and "name" not in asked

    with pytest.raises(HTTPException) as no:
        asyncio.run(settings_router.trigger_scan(prune=True, folder_id=10 ** 6))
    assert no.value.status_code == 404


# ─── The walk a start owes where no file event comes (B-628) ──────────────


@pytest.fixture
def starts(disks, main_module, monkeypatch):
    """A node's start on disks that send no events (a NAS, Docker Desktop's
    bind): what its watch asked to be walked, by folder, once the queue has
    done it."""
    import library_watch
    monkeypatch.setattr(library_watch, "mount_kind", lambda root: "cifs")
    walked = []
    scan = scanner.LibraryScanner.scan_and_import

    def walk(self, *a, scopes=None, **kw):
        out = scan(self, *a, scopes=scopes, **kw)
        walked.extend(s for s, _recursive in self.last_scopes)
        return out
    monkeypatch.setattr(scanner.LibraryScanner, "scan_and_import", walk)

    def start():
        names = {f["path"]: name for name, f in disks.folders.items()}
        walked.clear()
        library_watch.start(main_module.request_scan)
        library_watch.stop()
        assert _job_ended(main_module)
        return sorted(names[p] for p in walked)
    return start


def _updated(cur):
    """The node as an update that reads the library anew leaves it."""
    cur.execute("UPDATE library_folders SET tags_read_rev = NULL, pictures_seen_rev = NULL")


def test_a_library_of_two_folders_is_walked_once_and_not_at_every_start(cur, disks, starts):
    """The first folder's round begins before the second is asked for: no
    round was ever of the whole library, and only one wrote that it was read."""
    _updated(cur)
    assert starts() == ["A", "B"]
    assert starts() == []


def test_a_folder_that_is_away_stays_due_and_makes_no_other_walk(cur, disks, starts):
    _updated(cur)
    disks.pull("B")
    assert starts() == ["A"]
    assert starts() == []
    disks.plug("B")
    assert starts() == ["B"]
    assert starts() == []


def test_a_folder_that_leaves_during_its_walk_is_due_still(cur, disks, starts, monkeypatch):
    _updated(cur)
    find = scanner.LibraryScanner.find_audio_files

    def cut(self, *a, scopes, **kw):
        found = find(self, *a, scopes=scopes, **kw)
        if any(s == disks.folders["B"]["path"] for s, _r in scopes):
            disks.pull("B")
        return found
    with monkeypatch.context() as m:
        m.setattr(scanner.LibraryScanner, "find_audio_files", cut)
        assert starts() == ["A", "B"]
    disks.plug("B")
    assert starts() == ["B"]
    assert starts() == []


def test_a_folders_first_walk_keeps_the_pictures_it_doubts_and_no_other_folders(cur, disks):
    """One round over a folder whose sleeves are listed and one whose are not:
    what the first took off its files stayed, worn by nothing, for good."""
    folder = {n: f"{disks.folders[n]['path']}/{album}/" for n, album in
              (("A", "Aurora/First Light"), ("B", "HO/Night Walks"))}
    with get_db_context() as db:
        worn = {n: str(covers.ingest_cover(db, picture(n), "external", folder[n] + "cover.jpg")) for n in folder}
        db.commit()
    for n in folder:
        cur.execute("UPDATE media_files SET cover_id = %s WHERE starts_with(file_path, %s)", (worn[n], folder[n]))
        assert cur.rowcount
    cur.execute("INSERT INTO library_pictures (path, bytes, mtime_ns) VALUES (%s, 1, 1)", (folder["A"] + "cover.jpg",))
    cur.execute("UPDATE library_folders SET pictures_seen_rev = CASE WHEN path = %s THEN %s END",
                (disks.folders["A"]["path"], folder_pictures.SEEN_REV))
    whole = [f["path"] for f in disks.folders.values()]
    with get_db_context() as db:
        folder_pictures.saw(db, {}, [(p, True) for p in whole], [], whole=whole)     # both sleeves gone
        db.commit()
    cur.execute("SELECT count(*) FROM media_files WHERE cover_id = ANY(%s::uuid[])", (list(worn.values()),))
    assert cur.fetchone() == (0,)
    cur.execute("SELECT id::text FROM covers WHERE id = ANY(%s::uuid[])", (list(worn.values()),))
    assert cur.fetchall() == [(worn["B"],)]


def test_a_folder_that_joins_is_the_one_walked(cur, disks, starts, template):
    """Its row is new: no number of the library's says anything of it."""
    assert starts() == []
    _flac(template, disks.a / "More" / "HO" / "Reorchestrations" / "01.flac", "Flight", "Hidden Orchestra",
          "Reorchestrations", track=1)
    added = library_root.add(str(disks.a / "More"))["folder"]
    disks.folders["A2"] = added
    assert starts() == ["A2"]
    assert starts() == []


def test_a_canon_step_that_wants_files_read_anew_makes_every_folder_due(cur, disks, starts):
    with get_db_context() as db:
        scanner.read_again(db)
        db.commit()
    assert starts() == ["A", "B"]
    assert starts() == []


def test_only_the_folder_with_something_an_older_reader_left_is_walked(cur, disks, starts):
    """One reader on: a folder whose files the older one read as well is not
    walked for another's."""
    cur.execute("UPDATE library_folders SET tags_read_rev = 2")
    assert starts() == []
    cur.execute("UPDATE media_files SET tags_read_rev = 2 WHERE file_path LIKE '%/Night Walks/%'")
    assert starts() == ["B"]
    cur.execute("UPDATE library_folders SET tags_read_rev = 2")
    cur.execute("INSERT INTO library_left_out (folder, name, reason, since) VALUES (%s, 'a.tta', 'no_title', now())",
                (disks.folders["A"]["path"],))
    assert starts() == ["A"]
    assert starts() == []
