"""The discs of an album some of whose files are gone (GONE-DISC-1, 2026-12-26).

Tags put right by a tagger that renames the files too, before any analysis:
the old names are gone, beside the new ones, in one folder. Until then a gone
file's disc was a disc of the album's, so a CD was headed "Disc 2" and the
first disc of a set "Disc 3", and stayed so after the gone files were removed.

Real files, the real scan and removal, the real canon behind them, on a real
PostgreSQL built from the migrations; MusicBrainz's rows made up (mb_fakes).
Skipped without a cluster or ffmpeg."""

import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("mutagen")

from mb_fakes import FakeMusicBrainz, dump_fed, gid, record, slice_fed  # noqa: E402
from tests.test_canon_takes_db import BAND, Node  # noqa: E402
from tests.test_scan_unreachable import _answer, _job_ended, _remove_away, library, main_module  # noqa: E402,F401
from tests.test_unread_files_db import _tag  # noqa: E402

pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode, reason="no ffmpeg")

ONE = [("Amber", 5), ("Birch", 8), ("Cedar", 11), ("Dusk", 14)]
TWO = [("Alder", 9), ("Beech", 17), ("Clove", 6)]
ROADS = ("Scan for new", "Rescan")


@pytest.fixture(scope="module")
def noise(tmp_path_factory):
    """A FLAC of so many seconds, made once."""
    folder, made = tmp_path_factory.mktemp("noise"), {}

    def of(seconds: int) -> Path:
        if seconds not in made:
            made[seconds] = folder / f"{seconds}.flac"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"anoisesrc=d={seconds}:c=pink:r=44100:a=0.3:s={seconds}",
                            "-sample_fmt", "s16", str(made[seconds])], check=True)
        return made[seconds]
    return of


class House:
    """The band's folder, and what the node makes of it."""

    def __init__(self, node, main_module, root: Path, noise):  # noqa: F811
        self.node, self.main, self.root, self.noise = node, main_module, root / BAND, noise

    def rip(self, folder: str, album: str, songs, name="Track {n:02d}", titles="Track {n:02d}", disc=1,
            artist=BAND, guests=False) -> None:
        for n, (title, seconds) in enumerate(songs, 1):
            path = self.root / folder / (name.format(n=n) + ".flac")
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.noise(seconds), path)
            _tag(path, title=titles.format(n=n, title=title), artist=f"Guest {n}" if guests else artist,
                 albumartist="Various Artists" if guests else artist, album=album,
                 tracknumber=str(n), discnumber=str(disc))

    def put_right(self, folder: str, album: str, songs, name="Track {n:02d}", disc=1, to: str = None) -> None:
        """What a tagger does: the titles, the album and the disc, then the names, the folder's too."""
        for n, (title, _seconds) in enumerate(songs, 1):
            path = self.root / folder / (name.format(n=n) + ".flac")
            _tag(path, title=title, album=album, discnumber=str(disc))
            path.rename(path.with_name(f"{disc}-{n:02d} {title}.flac"))
        if to:
            (self.root / folder).rename(self.root / to)

    def scan(self, road="Scan for new") -> None:
        self.main.request_scan(prune=road == "Rescan")
        assert _job_ended(self.main)
        if self.node.fake:
            self.node.canon()

    def remove(self, road="Scan for new") -> None:
        """The gone files, by the question of either road."""
        if road == "Rescan":
            _answer(self.main, self.main._scan_state["prune_plan"]["id"], True)
        else:
            _remove_away(self.main)

    def rows(self) -> list:
        self.node.cur.execute("""
            SELECT f.id, al.id::text AS album, al.title, al.musicbrainz_id, v.id AS copy, v.raw_title, v.edition, f.disc,
                   f.absent_since, v.absent_since AS away
              FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id JOIN albums al ON al.id = v.album_id
             WHERE v.directory_path LIKE %s ORDER BY f.id""", (f"%/{BAND}%",))
        return [dict(r) for r in self.node.cur.fetchall()]

    def page(self, here=None) -> tuple:
        """(the album's name, {disc: its songs}), of the files that are here, those away, or both."""
        from routers import albums
        (album,) = {r["album"] for r in self.rows()}
        page, discs = albums.get_album(album, None), {}
        for t in page["tracks"]:
            if here is None or t["here"] is here:
                discs.setdefault(t["disc_number"], []).append(t["title"])
        return page["title"], discs

    def settled(self) -> None:
        """Two more scans, a Rescan and a whole pass of the canon change nothing."""
        was = self.rows()
        for road in ("Scan for new", "Scan for new", "Rescan"):
            self.scan(road)
            assert self.rows() == was
        self.node.whole_pass()
        assert self.rows() == was


@pytest.fixture(params=("the dump",))
def house(request, scratch_dsn, monkeypatch, library, main_module, noise):  # noqa: F811
    import library_root
    import notary
    import scanner
    from canon import ai_album, scrobbles
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "start_aicanon_job", lambda *a, **k: False)
    monkeypatch.setattr(settings_router, "_derived_since", {})
    monkeypatch.setattr(scanner, "_looks", {})
    for module in (notary, scrobbles, ai_album):
        monkeypatch.setattr(module, "wake", lambda *a, **k: None)
    if request.param == "the dump":
        for conn in dump_fed(scratch_dsn, monkeypatch):
            library_root.invalidate()
            yield House(Node(conn, None), main_module, library, noise)
        return
    conn, pool, engine = slice_fed(scratch_dsn, monkeypatch)
    library_root.invalidate()
    yield House(Node(conn, FakeMusicBrainz().install(monkeypatch)), main_module, library, noise)
    conn.close()
    pool.closeall()
    engine.dispose()


def _titles(songs) -> list:
    return [title for title, _seconds in songs]


@pytest.mark.parametrize("known", (True, False), ids=("MusicBrainz has it", "MusicBrainz has it not"))
@pytest.mark.parametrize("road", ROADS)
def test_a_cd_whose_tags_were_put_right_has_no_second_disc(house, road, known):
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater" if known else "Salt", ONE if known else [("Brine", 200)])
    h.rip("rip", "Tidewater (Disc 1)", ONE)
    h.scan()
    h.put_right("rip", "Tidewater", ONE)
    h.scan(road)
    assert h.page(here=True) == ("Tidewater", {1: _titles(ONE)})
    assert h.page(here=False) == ("Tidewater", {1: [f"Track {n:02d}" for n in range(1, 5)]})
    h.scan(road)
    h.remove(road)
    assert h.page() == ("Tidewater", {1: _titles(ONE)})
    assert {r["raw_title"] for r in h.rows()} == {"Tidewater"}
    h.settled()


@pytest.mark.parametrize("house", ("slices",), indirect=True)
@pytest.mark.parametrize("titles", ("{n:02d} {title}", "Track {n:02d}"), ids=("its songs had their names", "they had none"))
@pytest.mark.parametrize("road", ROADS)
def test_so_it_is_on_a_node_fed_by_slices(house, road, titles):
    """MusicBrainz bears its group out by the songs' names: a card half of
    whose files, the gone ones, have none stays as it is until they go."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater", ONE)
    h.rip("rip", "Tidewater (Disc 1)", ONE, titles=titles)
    h.scan()
    h.put_right("rip", "Tidewater", ONE)
    h.scan(road)
    name, discs = h.page(here=True)
    assert discs == {1: _titles(ONE)} and (name == "Tidewater" or titles == "Track {n:02d}")
    h.scan(road)
    h.remove(road)
    h.node.canon()
    assert h.page() == ("Tidewater", {1: _titles(ONE)})
    h.settled()


@pytest.mark.parametrize("road", ROADS)
def test_a_cd_left_alone_by_its_first_disc_heads_its_gone_files_too(house, road):
    """New names say no disc yet, which is what a lone CD's say: only its gone files are to be told."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("CD1", "Tidewater CD1", TWO)
    h.rip("CD2", "Tidewater CD2", ONE)
    h.scan()
    assert {r["disc"] for r in h.rows()} == {1, 2}
    for path in (h.root / "CD1").iterdir():
        _tag(path, album="Night Bus")
    h.put_right("CD2", "Tidewater", ONE)
    h.scan(road)
    left = [r for r in h.rows() if r["title"] == "Tidewater"]
    assert [bool(r["absent_since"]) for r in left].count(True) == len(ONE) and {r["disc"] for r in left} == {None}


@pytest.mark.parametrize("folders, to, numbered", [
    (("CD1", "CD2"), (None, None), True), (("CD1", "CD2"), (None, None), False), (("rip", "rip"), (None, None), True),
    (("CD1", "CD2"), ("Disc 1", "Disc 2"), True), (("CD1", "CD2"), ("Disc 1", "Disc 2"), False)],
    ids=("a folder each", "a folder each, one number", "one folder", "folders renamed", "folders renamed, one number"))
@pytest.mark.parametrize("road", ROADS)
def test_a_set_whose_tags_were_put_right_has_its_two_discs(house, road, folders, to, numbered):
    """The gone files lie on the discs of those in their place, in a folder
    of theirs or, the folders renamed too, in copies that are away."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    names = [f"{'ab'[i]}{{n:02d}}" for i in range(2)]
    for i, songs in enumerate((ONE, TWO)):
        h.rip(folders[i], f"Tidewater CD{i + 1}", songs, name=names[i], titles=f"Track {i + 1}-{{n:02d}}")
    h.scan()
    before = {i + 1: [f"Track {i + 1}-{n:02d}" for n in range(1, len(songs) + 1)] for i, songs in enumerate((ONE, TWO))}
    assert h.page() == ("Tidewater", before)
    for i, songs in enumerate((ONE, TWO)):
        h.put_right(folders[i], "Tidewater", songs, name=names[i], disc=i + 1 if numbered else 1, to=to[i])
    right = ("Tidewater", {1: _titles(ONE), 2: _titles(TWO)})
    for _again in range(2):
        h.scan(road)
        assert h.page(here=True) == right
        assert h.page(here=False) == ("Tidewater", before)
    h.node.whole_pass()
    assert h.page(here=True) == right
    h.remove("Scan for new" if to[0] else road)         # copies away whole are the Library's to remove
    assert h.page() == right
    h.settled()


@pytest.mark.parametrize("folders, second", [
    (("CD1", "CD2"), TWO), (("rip", "rip"), TWO), (("rip", "rip"), [(f"{title} (Instrumental)", s) for title, s in ONE])],
    ids=("a folder each", "one folder", "one folder, as long song by song"))
@pytest.mark.parametrize("road", ROADS)
def test_a_disc_keeps_its_number_while_another_is_away(house, tmp_path, road, folders, second):
    """Disc 1 moved out and back: disc 2 is "Disc 2" all the while, though it
    be the same songs without the voice."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    for i, songs in enumerate((ONE, second)):
        h.rip(folders[i], f"Tidewater CD{i + 1}", songs, name="ab"[i] + "{n:02d}", titles="{title}")
    h.scan()
    name, both = h.page()
    assert both == {1: _titles(ONE), 2: _titles(second)}
    was = [(r["id"], r["album"], r["copy"], r["raw_title"], r["disc"]) for r in h.rows()]
    for path in sorted((h.root / folders[0]).glob("a*.flac")):
        shutil.move(path, tmp_path / path.name)
    for _again in range(2):
        h.scan(road)
        assert h.page() == (name, both) and h.page(here=True) == (name, {2: _titles(second)})
    h.node.whole_pass()
    assert h.page() == (name, both)
    for path in sorted(tmp_path.glob("a*.flac")):
        shutil.move(path, h.root / folders[0] / path.name)
    h.scan(road)
    assert h.page(here=True) == (name, both)
    h.settled()
    assert [(r["id"], r["album"], r["copy"], r["raw_title"], r["disc"]) for r in h.rows()] == was


@pytest.mark.parametrize("road", ROADS)
def test_a_second_disc_that_is_away_is_no_first_disc_put_right(house, road):
    """Numbers alone tell the two, and the songs are as long: those of the
    first disc lay there all along, and came in nobody's place."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, name="a{n:02d}", titles="{title}")
    h.rip("rip", "Tidewater", ONE, name="b{n:02d}", titles="{title} (Instrumental)", disc=2)
    h.scan()
    for path in (h.root / "rip").glob("b*.flac"):
        path.unlink()
    h.scan(road)
    assert h.page(here=True) == ("Tidewater", {1: _titles(ONE)})
    assert h.page(here=False) == ("Tidewater", {2: [f"{t} (Instrumental)" for t, _s in ONE]})
    h.settled()


@pytest.mark.parametrize("road", ROADS)
def test_a_disc_whose_tag_says_another_is_not_in_the_gone_ones_place(house, road):
    """CD1 out, CD2 in, in one folder and as long song by song: the tag says it is the second."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater CD1", ONE, name="a{n:02d}", titles="{title}")
    h.scan()
    for path in (h.root / "rip").glob("*.flac"):
        path.unlink()
    h.scan()
    h.rip("rip", "Tidewater CD2", ONE, name="b{n:02d}", titles="{title} (Instrumental)")
    h.scan(road)
    assert h.page(here=True)[1] == {2: [f"{t} (Instrumental)" for t, _s in ONE]}
    assert h.page(here=False)[1] == {1: _titles(ONE)}
    h.settled()


@pytest.mark.parametrize("road", ROADS)
def test_the_disc_number_put_right_is_the_gone_files_too(house, road):
    """A CD whose files said "disc 2": the old names lie on the one disc there is."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, disc=2)
    h.scan()
    h.put_right("rip", "Tidewater", ONE)
    h.scan(road)
    assert h.page(here=True) == ("Tidewater", {1: _titles(ONE)})
    assert h.page(here=False) == ("Tidewater", {1: [f"Track {n:02d}" for n in range(1, 5)]})
    h.settled()


@pytest.mark.parametrize("road", ROADS)
def test_so_put_right_beside_another_rip_no_song_is_listed_twice(house, road):
    """The other rip of the one disc says 2 still: a number said of every file
    would put each song on two discs."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("a", "Tidewater", ONE, disc=2)
    h.rip("b", "Tidewater", ONE, titles="{title}", disc=2)
    h.scan()
    h.put_right("a", "Tidewater", ONE)
    h.scan(road)
    assert sorted(t for songs in h.page(here=True)[1].values() for t in songs) == sorted(_titles(ONE))
    h.settled()


@pytest.mark.parametrize("folders", (("CD1", "CD2"), ("rip", "rip")), ids=("a folder each", "one folder"))
@pytest.mark.parametrize("road", ROADS)
def test_a_mark_put_right_is_the_discs_number(house, road, folders):
    """"CD3" of an album of two, its files all numbered 1: the old mark is no file's that is here."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip(folders[0], "Tidewater CD1", ONE, name="a{n:02d}")
    h.rip(folders[1], "Tidewater CD3", TWO, name="b{n:02d}")
    h.scan()
    h.put_right(folders[1], "Tidewater CD2", TWO, name="b{n:02d}")
    h.scan(road)
    assert h.page(here=True) == ("Tidewater", {1: [f"Track {n:02d}" for n in range(1, 5)], 2: _titles(TWO)})
    h.settled()


@pytest.mark.parametrize("road", ROADS)
def test_no_card_is_called_by_what_a_gone_file_said(house, road):
    """The album's old tag named its disc: its files say the album's name alone
    now, and it is the copy whose songs are the group's."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater", ONE)
    h.rip("live", "Tidewater", TWO, titles="{title}")
    h.rip("rip", "Tidewater - Disc 2: The Shore", ONE)
    h.scan()
    h.put_right("rip", "Tidewater", ONE)
    h.scan(road)
    h.node.cur.execute("SELECT DISTINCT a.title, v.directory_path LIKE '%%/rip' AS rip FROM albums a "
                       "JOIN album_variants v ON v.album_id = a.id")
    called = {r["rip"]: r["title"] for r in h.node.cur.fetchall()}
    assert called[True] == "Tidewater" and "Shore" not in called[False]
    h.settled()


def test_a_folder_that_did_not_answer_whole_has_lost_nothing(house, monkeypatch):
    """Its listing broke behind the one file whose tags were changed: the
    others are not gone, and the compilation is one."""
    import os
    import scanner
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, titles="{title}", guests=True)
    for n, path in enumerate(sorted((h.root / "rip").glob("*.flac")), 1):
        _tag(path, albumartist=f"Guest {n}")
    h.scan()
    was = h.rows()
    (album,) = {r["album"] for r in was}
    _tag(h.root / "rip" / "Track 01.flac", title="Amber (2024 mix)")
    real = os.scandir

    class Broken:
        def __init__(self, listing):
            self.listing = listing

        def __enter__(self):
            return self

        def __exit__(self, *_e):
            self.listing.close()

        def __iter__(self):
            yield from sorted(self.listing, key=lambda e: e.name)[:1]
            raise OSError("the share is gone")
    with monkeypatch.context() as mp:
        mp.setattr(scanner.os, "scandir", lambda path=".": Broken(real(path)) if str(path).endswith("rip") else real(path))
        h.scan("Rescan")
    assert h.rows() == was
    h.scan("Rescan")
    assert {(r["album"], r["absent_since"]) for r in h.rows()} == {(album, None)}
    h.settled()


@pytest.mark.parametrize("back", ("where it was", "in another folder"))
@pytest.mark.parametrize("road", ROADS)
def test_an_album_that_is_away_whole_is_as_it_was(house, tmp_path, road, back):
    """With files of it gone before, beside those in their place."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    for i, songs in enumerate((ONE, TWO), 1):
        h.rip(f"CD{i}", f"Tidewater CD{i}", songs)
    h.scan()
    h.put_right("CD1", "Tidewater", ONE)
    h.scan(road)
    was, rows = h.page(here=True), h.rows()
    shutil.move(h.root, tmp_path / "away")
    h.rip("../Else/Salt", "Salt", [("Brine", 7)], artist="Else")        # the music folder answers
    h.scan(road)
    h.node.whole_pass()
    away = h.rows()
    assert all(r["away"] for r in away)
    assert [{**r, "away": None} for r in away] == rows
    shutil.move(tmp_path / "away", h.root if back == "where it was" else h.root / "Tidewater")
    h.scan(road)
    assert h.page(here=True) == was
    h.settled()


@pytest.mark.parametrize("folder", ("rip", "another"))
@pytest.mark.parametrize("road", ROADS)
def test_another_rip_of_a_disc_has_its_number_once_the_gone_one_is_removed(house, road, folder):
    """Songs of other lengths: that they are the gone disc's nothing says."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater (Disc 1)", ONE)
    h.scan()
    shutil.rmtree(h.root / "rip")
    other = [(title, seconds + 4) for title, seconds in ONE]
    h.rip(folder, "Tidewater", other, name="{n:02d}", titles="{title}")
    h.scan(road)
    h.scan(road)
    h.remove(road if folder == "rip" else "Scan for new")
    assert h.page() == ("Tidewater", {1: _titles(ONE)})
    h.settled()


def test_a_removal_during_a_pass_of_the_canon_leaves_the_discs_to_the_next(house, monkeypatch):
    """The canon's lock is taken: the removal waits for nobody, and the artist is due."""
    import canon
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater (Disc 1)", ONE)
    h.scan()
    shutil.rmtree(h.root / "rip")
    h.rip("rip", "Tidewater", [(title, seconds + 4) for title, seconds in ONE], name="{n:02d}", titles="{title}")
    h.scan()
    with canon._mutate_lock:
        h.remove()
    assert h.page() == ("Tidewater", {2: _titles(ONE)})
    h.scan()
    assert h.page() == ("Tidewater", {1: _titles(ONE)})


def test_a_compilation_is_dealt_again_too(house):
    """Its card is "Various Artists"', who has no file of his own."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater (Disc 1)", ONE, guests=True)
    h.scan()
    shutil.rmtree(h.root / "rip")
    h.rip("rip", "Tidewater", [(title, seconds + 4) for title, seconds in ONE], name="{n:02d}", titles="{title}", guests=True)
    h.scan()
    assert h.page(here=True)[1] == {2: _titles(ONE)}
    h.remove()
    assert h.page()[1] == {1: _titles(ONE)}
    h.settled()


def test_what_a_disc_is_called_is_not_a_gone_files_word(house):
    from routers import albums
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("CD1", "Tidewater CD1 Dawn", ONE)
    h.rip("CD2", "Tidewater CD2 Night", TWO)
    h.scan()

    def called() -> dict:
        (album,) = {r["album"] for r in h.rows()}
        return albums.get_album(album, None)["disc_names"]
    assert called() == {1: "Dawn", 2: "Night"}
    h.put_right("CD1", "Tidewater CD1 Morning", ONE)
    h.scan()
    assert called() == {1: "Morning", 2: "Night"}


def test_what_is_left_names_a_copy_only_where_it_names_an_album():
    from album_identity import tag_left
    assert tag_left("Tidewater (Disc 1)", {"Tidewater (Disc 1)"}, ["Tidewater "]) == "Tidewater"
    assert tag_left("Tidewater", {"Tidewater"}, ["Tidewater (Disc 3)", "Tidewater (Disc 2)", None]) == "Tidewater (Disc 2)"
    for left in (["Unknown Album"], ["unknown  album", "", None], ["CD1"], [], ["Salt", "Brine"], ["Tidewater", "Salt"]):
        assert tag_left("Tidewater", {"Tidewater"}, left) == "Tidewater"
    # no gone file's word: the folder's, or what the discs' tags share
    assert tag_left("rip", {"Tidewater (Disc 1)"}, ["Tidewater"]) == "rip"


@pytest.mark.parametrize("own", (1, 2), ids=("the disc's number stood", "the disc's number put right"))
@pytest.mark.parametrize("road", ROADS)
def test_a_copy_stands_whole_at_its_edition_beside_the_names_it_had(house, road, own):
    """CANON-WHOLE-1: a file whose place another has taken is no file of the
    copy's to the edition, before the removal as after it. MusicBrainz prints
    Birch otherwise, so only the edition tells what the file is."""
    h = house
    first = [("Harbour", 21), ("Pier", 24), ("Quay", 27)]
    credit = h.node.by(BAND)
    printed = [("Bříza" if t == "Birch" else t, s * 1000, gid(f"cd/{t}")) for t, s in ONE]
    others = [(t, s * 1000, gid(f"cd/{t}")) for t, s in first]
    group = h.node.mb.release_group(gid("group Tidewater"), "Tidewater", credit)
    release = h.node.mb.release(gid("release Tidewater"), "Tidewater", group, credit, others if own == 2 else printed)
    if own == 2:
        h.node.mb.disc(release, 2, None, credit, printed)
        h.rip("first", "Tidewater", first, titles="{title}")
    h.rip("rip", "Tidewater", ONE, titles="{title} (rip)")
    h.scan()
    h.put_right("rip", "Tidewater", ONE, disc=own)

    def here() -> list:
        h.node.cur.execute("SELECT recording_mbid::text AS rec FROM media_files WHERE absent_since IS NULL "
                           "AND file_path LIKE '%/rip/%' ORDER BY track_number")
        return [r["rec"] for r in h.node.cur.fetchall()]
    h.scan(road)
    its = [gid(f"cd/{t}") for t, _s in ONE]
    assert here() == its
    h.node.whole_pass()
    assert here() == its
    h.scan(road)
    h.remove(road)
    assert here() == its
    h.settled()


@pytest.mark.parametrize("known", (True, False), ids=("MusicBrainz has it", "MusicBrainz has it not"))
@pytest.mark.parametrize("road", ROADS)
def test_an_artist_put_right_makes_no_compilation_of_the_folder(house, road, known):
    """CANON-WHOLE-1: the old names, gone, were of another credit, and the scan
    that met the new ones called the album by its folder, "Various Artists"'."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater" if known else "Salt", ONE if known else [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, artist=f"{BAND}, Ingrid Moss & Harbour Choir")
    h.scan()
    for n, (title, _seconds) in enumerate(ONE, 1):
        path = h.root / "rip" / f"Track {n:02d}.flac"
        _tag(path, title=title, artist=BAND, albumartist=BAND)
        path.rename(path.with_name(f"{n:02d} {title}.flac"))
    h.scan(road)
    new = [r for r in h.rows() if r["absent_since"] is None]
    assert {(r["title"], r["raw_title"]) for r in new} == {("Tidewater", "Tidewater")}
    h.node.cur.execute("SELECT DISTINCT ar.name FROM artists ar JOIN album_artists aa ON aa.artist_id = ar.id")
    assert "Various Artists" not in {r["name"] for r in h.node.cur.fetchall()}
    h.scan(road)
    h.remove(road)
    assert h.page() == ("Tidewater", {1: _titles(ONE)}) and len({r["album"] for r in h.rows()}) == 1
    h.settled()


def test_a_copy_the_removal_leaves_whole_is_of_its_edition_at_once(house):
    """CANON-WHOLE-1: a fifth song, of no edition, kept the copy from standing
    whole. No disc went, so its names are not dealt again; the edition is asked."""
    h = house
    credit, with_her = h.node.by(BAND), h.node.by(BAND, "Ingrid Moss")
    h.node.mb.release(gid("release Tidewater"), "Tidewater", h.node.mb.release_group(gid("group Tidewater"), "Tidewater", credit),
                      credit, [("Bříza", s * 1000, gid("cd/Birch"), with_her) if t == "Birch" else (t, s * 1000, gid(f"cd/{t}"))
                               for t, s in ONE])
    h.rip("rip", "Tidewater", [*ONE, ("Elm", 20)], titles="{title}")
    h.scan()

    def birch() -> str:
        h.node.cur.execute("SELECT recording_mbid::text AS rec FROM media_files WHERE track_number = 2")
        return h.node.cur.fetchone()["rec"]
    assert birch() is None
    (h.root / "rip" / "Track 05.flac").unlink()
    h.scan("Rescan")
    assert birch() is None          # the song is away, and may come back
    h.remove("Rescan")
    assert birch() == gid("cd/Birch")
    h.scan()                        # the next pass is told, and reads who else is on that recording
    h.node.cur.execute("SELECT array_agg(ar.name) AS names FROM media_files f JOIN track_artists ta ON ta.track_id = f.track_id "
                       "JOIN artists ar ON ar.id = ta.artist_id WHERE f.track_number = 2 AND ta.role = 'featured'")
    assert h.node.cur.fetchone()["names"] == ["Ingrid Moss"]
    h.settled()


def test_a_removal_that_takes_a_disc_waits_for_no_artists_mark(house, scratch_dsn):
    """A pass holds the artists it marks to its commit, and may want the files
    the removal has: each would wait for the other."""
    import threading
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    h.rip("rip", "Tidewater (Disc 1)", ONE)
    h.scan()
    h.put_right("rip", "Tidewater", ONE)
    h.scan()
    h.node.cur.execute("UPDATE artists SET last_mb_sync = now()")
    a_pass = psycopg2.connect(scratch_dsn)
    try:
        a_pass.cursor().execute("UPDATE artists SET last_mb_sync = last_mb_sync")
        removal = threading.Thread(target=h.remove)
        removal.start()
        removal.join(20)
        waited = removal.is_alive()
    finally:
        a_pass.close()
    removal.join()
    assert not waited
    h.node.cur.execute("SELECT count(*) AS n FROM media_files f JOIN track_artists ta ON ta.track_id = f.track_id "
                       "JOIN artists ar ON ar.id = ta.artist_id WHERE f.content_at <= ar.last_mb_sync")
    assert h.node.cur.fetchone()["n"] == 0          # and his next pass is told


# ── what hangs on the album when its files get other names (READ-CANON-WHOLE-1, findings 1 and 2) ──

GUEST = f"{BAND} feat. Ingrid Moss"


def _evening(h, folder: str) -> str:
    """The one album of the folder is played one evening, rated, and a pick of it refused."""
    cur = h.node.cur
    cur.execute("SELECT f.id, f.track_id, v.album_id FROM media_files f JOIN album_variants v ON v.id = f.album_variant_id "
                "WHERE v.directory_path LIKE %s AND f.absent_since IS NULL ORDER BY f.id", (f"%/{folder}",))
    files = cur.fetchall()
    (album,) = {r["album_id"] for r in files}
    cur.execute("UPDATE albums SET user_rating = 4 WHERE id = %s", (album,))
    cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, %s)", (album, gid("not this one")))
    cur.execute("INSERT INTO listening_sessions (origin, title, origin_album_id, track_count, ended_at) "
                "VALUES ('album', 'x', %s, %s, now()) RETURNING id", (album, len(files)))
    evening = cur.fetchone()["id"]
    for n, f in enumerate(files):
        cur.execute("INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id) VALUES (%s, %s, %s, %s, %s)",
                    (evening, n, f["track_id"], f["id"], album))
    return str(album)


def _hangs_on(h) -> set:
    """The albums the evening began from, its slots name, the rating and the refusal are of."""
    h.node.cur.execute("""
        SELECT origin_album_id::text AS album FROM listening_sessions UNION SELECT album_id::text FROM session_tracks
        UNION SELECT id::text FROM albums WHERE user_rating IS NOT NULL UNION SELECT album_id::text FROM ai_album_refusals""")
    return {r["album"] for r in h.node.cur.fetchall()}


def _put_the_artist_right(h, folder: str, names=lambda n, title: f"Track {n:02d}.flac", artist=BAND, **tags) -> None:
    for n, path in enumerate(sorted((h.root / folder).glob("*.flac")), 1):
        _tag(path, artist=artist, albumartist=artist, **tags)
        path.rename(path.with_name(names(n, path.stem)))


def _present(h) -> list:
    return [r for r in h.rows() if r["absent_since"] is None and r["away"] is None]


@pytest.mark.parametrize("known", (True, False), ids=("MusicBrainz has it", "MusicBrainz has it not"))
@pytest.mark.parametrize("files", ("one deleted", "one renamed", "each renamed", "each renamed, one deleted"))
@pytest.mark.parametrize("road", ROADS)
def test_the_evening_goes_where_the_files_went(house, road, files, known):
    """The artist put right and the files renamed or deleted in one go: the gone
    names stayed on the old card, and it took the evening with it."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater" if known else "Salt", ONE if known else [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, titles="{title}", artist=GUEST)
    h.scan()
    _evening(h, "rip")
    if "deleted" in files:
        (h.root / "rip" / "Track 03.flac").unlink()
    _put_the_artist_right(h, "rip", {"one renamed": lambda n, stem: f"{stem}{' new' if n == 3 else ''}.flac",
                                     "one deleted": lambda n, stem: f"{stem}.flac"}.get(files, lambda n, stem: f"new {stem}.flac"))
    left = 3 if "deleted" in files else 4
    h.scan(road)
    for removed in (False, True):
        if removed:
            h.scan(road)
            h.remove(road)
        here = _present(h)
        (album,) = {r["album"] for r in here}
        assert len(here) == left and _hangs_on(h) == {album} and {r["title"] for r in here} == {"Tidewater"}
        assert {r["album"] for r in h.rows()} == {album}
    h.settled()


@pytest.mark.parametrize("picked", (True, False), ids=("a pick", "no pick"))
@pytest.mark.parametrize("road", ROADS)
def test_an_album_put_again_in_its_folder_is_here(house, road, picked):
    """Its folder was empty for a scan, and the copy away whole: the files that
    came joined it under its mark, and none of the album was here."""
    from uuid_utils import album_uuid, artist_uuid
    h = house
    record(h.node.mb, h.node.by(BAND), "Salt", [("Brine", 200)])
    if picked:
        pick, artist = str(album_uuid("Tidewater", BAND)), str(artist_uuid(BAND))
        h.node.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, BAND))
        h.node.cur.execute("INSERT INTO albums (id, title, musicbrainz_id, imported) VALUES (%s, 'Tidewater', %s, true)", (pick, gid("group g")))
        h.node.cur.execute("INSERT INTO album_artists (album_id, artist_id, role) VALUES (%s, %s, 'primary')", (pick, artist))
        h.node.cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (pick,))
    h.rip("rip", "Tidewater", ONE, titles="{title}", artist=GUEST)
    h.rip("other", "Salt", [("Brine", 7)])
    h.scan()
    _evening(h, "rip")
    old = {r["id"] for r in h.rows() if r["title"] == "Tidewater"}
    for path in (h.root / "rip").glob("*.flac"):
        path.unlink()
    h.scan()
    h.rip("rip", "Tidewater", ONE, titles="{title}", name="new {n:02d}")
    h.scan(road)
    now = [r for r in h.rows() if r["title"] == "Tidewater"]
    assert {r["id"] for r in now if r["absent_since"] is not None or r["away"] is not None} == old and len(now) == 8
    assert {r["album"] for r in now} == _hangs_on(h)
    h.settled()


def test_a_better_rip_in_the_old_ones_folder_is_here_at_once(house):
    """B-687: its album tag says more, so the old rip's card took it in, away."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Tidewater", ONE)
    h.rip("rip", "Tidewater", ONE, titles="{title}")
    h.scan()
    album = _evening(h, "rip")
    for path in (h.root / "rip").glob("*.flac"):
        path.unlink()
    h.rip("rip", "Tidewater (24-96)", [(t, s + 1) for t, s in ONE], titles="{title}", name="{n:02d} hi-res")
    h.scan()
    assert len(_present(h)) == 4 and len(h.rows()) == 8
    assert {r["album"] for r in h.rows()} == _hangs_on(h) == {album}
    h.settled()


def test_files_whose_tags_name_an_album_that_is_away_are_here(house):
    """They go to the copy their folder has of that album, and that one was gone."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Alder", [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, titles="{title}", name="a {n:02d}")
    h.rip("rip", "Salt", [*TWO, *((f"{t} again", s) for t, s in ONE)], titles="{title}", name="b {n:02d}")
    h.scan()
    for path in (h.root / "rip").glob("a *.flac"):
        path.unlink()
    h.scan()
    for n in (6, 7):
        _tag(h.root / "rip" / f"b {n:02d}.flac", album="Tidewater", tracknumber=str(n - 5))
    h.scan()
    assert Counter((r["title"], r["absent_since"] is None and r["away"] is None) for r in h.rows()) == {
        ("Salt", True): 5, ("Tidewater", False): 4, ("Tidewater", True): 2}
    h.settled()


@pytest.mark.parametrize("what", ("a song of it on a compilation", "a single and the album that has its song"))
def test_the_evening_goes_to_no_album_that_shares_a_song(house, what):
    h = house
    record(h.node.mb, h.node.by(BAND), "Alder", [("Brine", 200)])
    single = what.startswith("a single")
    h.rip("rip", "Tidewater", ONE[:1] if single else ONE, titles="{title}")
    h.scan()
    was = _evening(h, "rip")
    for path in sorted((h.root / "rip").glob("*.flac"))[0 if single else 1:]:
        path.unlink()
    if single:
        h.rip("rip", "Harbour", [(t, s + 1) for t, s in (ONE[0], *TWO)], titles="{title}", name="new {n:02d}")
    else:
        _tag(h.root / "rip" / "Track 01.flac", album="Harbour", tracknumber="4")
        h.rip("rip", "Harbour", TWO, titles="{title}", name="new {n:02d}")
    h.scan()
    assert {r["title"] for r in _present(h)} == {"Harbour"} and _hangs_on(h) == {was}
    assert was not in {r["album"] for r in _present(h)}
    h.settled()


def test_the_old_names_back_are_what_their_tags_say(house):
    """The tagger's work undone: the gone names went with the album put right, and leave it as they come."""
    h = house
    record(h.node.mb, h.node.by(BAND), "Alder", [("Brine", 200)])
    h.rip("rip", "Tidewater", ONE, titles="{title}")
    h.scan()
    was = _evening(h, "rip")
    old = {r["id"] for r in h.rows()}
    _put_the_artist_right(h, "rip", lambda n, stem: f"new {stem}.flac", artist="Harbour Choir")
    h.scan()
    assert _hangs_on(h) == {r["album"] for r in _present(h)} != {was}
    _put_the_artist_right(h, "rip", lambda n, stem: f"{stem[4:]}.flac")
    h.scan()
    assert {r["id"] for r in _present(h)} == old and _hangs_on(h) == {was} == {r["album"] for r in h.rows()}
    h.settled()


@pytest.mark.parametrize("stays, comes, copy_says, files_say", [
    ("2026-01-01", None, None, ("2026-01-01", None)),
    (None, "2026-01-01", None, (None, "2026-01-01")),
    ("2026-01-01", "2026-02-02", "2026-02-02", ("2026-01-01", None)),
    ("2026-02-02", "2026-01-01", "2026-02-02", (None, "2026-01-01")),
    ("2026-01-01", "2026-01-01", "2026-01-01", (None, None)),
    (None, None, None, (None, None))],
    ids=("the one that stays is away", "the one that comes is", "both, it first", "both, the other first", "both at once", "neither"))
def test_two_copies_of_a_folder_in_one_have_each_file_here_or_gone_as_it_was(house, stays, comes, copy_says, files_say):
    """canon.identity._merge_album_variants, whoever calls it."""
    from canon.identity import _merge_album_variants
    from database import get_db_context
    h = house
    h.rip("rip", "Tidewater", ONE, titles="{title}")
    h.rip("rip", "Harbour", TWO, titles="{title}", name="b {n:02d}")
    h.scan()
    (first, album), (second, _other) = ({(r["copy"], r["album"]) for r in h.rows() if r["title"] == t}.pop() for t in ("Tidewater", "Harbour"))
    was = {r["id"]: r["copy"] for r in h.rows()}
    for copy, mark in ((first, stays), (second, comes)):
        h.node.cur.execute("UPDATE album_variants SET absent_since = %s WHERE id = %s", (mark, copy))
    with get_db_context() as db:
        _merge_album_variants(db, album, variant_ids=[second])
        db.commit()
    day = lambda mark: mark and str(mark.date())
    now = h.rows()
    assert len(now) == 7 and {(r["copy"], day(r["away"])) for r in now} == {(first, copy_says)}
    assert {(was[r["id"]], day(r["absent_since"])) for r in now} == set(zip((first, second), files_say))
