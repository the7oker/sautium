"""An album whose own files declare positions that are not all here is
arriving by its own words, and a watcher's scan makes no canon decision
about it (LIBRARY-WATCH-DESIGN §3.5, §15): a partial album could be bound to
the same-titled single it fills half of and folded into the owned single
for good. Few tracks is no incomplete album: an album that declares nothing,
or declares 2/2 with its two files, is complete as soon as it is read.

Real FLACs scanned into the module's scratch database (the scan tests'
fixtures); the canon's resolve read with no MusicBrainz rows — what is asked
here is which albums it takes, not what it makes of them."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

from canon import content, post_import  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _scan, _tag, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from uuid_utils import album_uuid, artist_uuid  # noqa: E402

pytestmark = pytest.mark.usefixtures("cur")


def _album(title, artist="Aurora"):
    return str(album_uuid(title, artist))


def test_declared_positions_not_all_here_are_an_arriving_album(cur, library, template):
    _clean(cur)
    for i in (1, 2, 3):                                   # 3 of 12
        _flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP",
              track=f"{i}/12")
    for i in (1, 2):                                      # a whole two-track album
        _flac(template, library / "A" / "Long" / f"{i:02d}.flac", f"L{i}", "Aurora", "Long",
              track=f"{i}/2")
    _flac(template, library / "A" / "Bare" / "01.flac", "B1", "Aurora", "Bare", track=1)
    _scan()
    ids = [_album("LP"), _album("Long"), _album("Bare")]
    assert content.arriving_albums(ids) == {_album("LP")}
    for i in range(4, 13):
        _flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", "Aurora", "LP",
              track=f"{i}/12")
    _scan()
    assert content.arriving_albums(ids) == set()


def test_a_disc_total_counts_the_sibling_disc_folders(cur, library, template):
    _clean(cur)
    _flac(template, library / "A" / "X" / "CD1" / "01.flac", "A1", "Aurora", "X", track="1/1",
          disc="1/2")
    _scan()
    assert content.arriving_albums([_album("X")]) == {_album("X")}
    _flac(template, library / "A" / "X" / "CD2" / "01.flac", "B1", "Aurora", "X", track="1/1",
          disc="2/2")
    _scan()
    assert content.arriving_albums([_album("X")]) == set()


@pytest.mark.parametrize("discs, whole", [
    # (first number, last number, the total its files say) of each disc
    ([(1, 3, 5), (1, 2, 5)], True),                 # five in all, each disc numbered from one
    ([(1, 3, 5), (4, 5, 5)], True),                 # or on from the disc before
    ([(1, 2, 7), (1, 3, 7), (1, 2, 7)], True),
    ([(1, 3, None), (1, 2, 5)], True),              # one disc's tags say no total
    ([(1, 3, 3), (1, 2, 4), (3, 4, 4)], True),      # a disc of its own count beside the two that share one
    ([(1, 3, 5)], False),                           # the second disc is on its way
    ([(1, 3, 5), (1, 1, 5)], False),
    ([(1, 3, 5), (5, 6, 5)], False),                # as many as it says, and one of them missing
    ([(1, 5, 5), (1, 2, 5)], False),                # each disc has five: the second is not whole
    ([(1, 3, 5), (1, 2, 4)], False),
])
def test_a_total_may_count_the_tracks_of_all_the_discs(cur, library, template, discs, whole):
    """B-691: "1 of 22" on a disc of 13 beside one of 9 lacks nothing, and
    was arriving for ever: named by the passes that take such an album, and
    left out of the naming by those that do not."""
    _clean(cur)
    for d, (first, last, total) in enumerate(discs, 1):
        for n in range(first, last + 1):
            _flac(template, library / "A" / "X" / f"CD{d}" / f"{n:02d}.flac", f"T{d} {n}", "Aurora", "X",
                  track=f"{n}/{total}" if total else n, disc=d)
    _scan()
    assert content.arriving_albums([_album("X")]) == (set() if whole else {_album("X")})


def test_a_watcher_s_canon_leaves_an_arriving_album_and_an_explicit_one_takes_it(
        cur, library, template):
    _clean(cur)
    _flac(template, library / "A" / "X" / "01.flac", "X", "Aurora", "X", track="1/12")
    _flac(template, library / "A" / "Y" / "01.flac", "Y1", "Aurora", "Y", track="1/1")
    _scan()
    aid = str(artist_uuid("Aurora"))
    watched = {a["album_id"] for a in content.resolve_artist(aid, "Aurora", take_arriving=False)["albums"]}
    assert watched == {_album("Y")}
    taken = {a["album_id"] for a in content.resolve_artist(aid, "Aurora")["albums"]}
    assert taken == {_album("X"), _album("Y")}


def _due(cur) -> set:
    cur.execute("""SELECT DISTINCT ar.name FROM artists ar JOIN track_artists ta ON ta.artist_id = ar.id AND ta.role = 'primary'
                     JOIN media_files f ON f.track_id = ta.track_id
                    WHERE ar.last_mb_sync IS NULL OR f.content_at > ar.last_mb_sync""")
    return {n for n, in cur.fetchall()}


def _asked(cur) -> None:
    """A pass that takes the arriving albums has been over them all."""
    cur.execute("UPDATE artists SET last_mb_sync = %s", (content._ask_the_arriving(),))
    content._ask_the_arriving()
    assert _due(cur) == set()


def _remove(cur, *paths) -> None:
    import scanner
    cur.execute("SELECT id FROM media_files WHERE file_path LIKE ANY(%s)", (["%" + p for p in paths],))
    gone = [i for i, in cur.fetchall()]
    assert len(gone) == len(paths)
    scanner._prune_files(gone, scanner._prune_stats(), dry_run=False, progress_cb=None, cancel_check=None)


@pytest.mark.parametrize("how", ["removed", "retagged", "all retagged", "a sheet cut it"])
def test_files_that_leave_an_arriving_album_have_who_is_on_it_asked_again(cur, library, template, how):
    """Nothing left behind is newer for it, and it is not what the canon was
    asked with. A whole one loses its files as quietly: it arrives from then."""
    _clean(cur)
    lp = [_flac(template, library / "A" / "LP" / f"{i:02d}.flac", f"T{i}", f"Singer {i}", "LP", albumartist="Aurora",
                track=f"{i}/4") for i in (1, 2, 3, 4)]
    _flac(template, library / "B" / "Plain" / "01.flac", "P1", "Birch", "Plain", track=1)      # declares nothing
    _flac(template, library / "B" / "Plain" / "02.flac", "P2", "Birch", "Plain", track=2)
    _scan()
    _asked(cur)
    if how == "removed":
        _remove(cur, "/LP/01.flac", "/Plain/01.flac")
    elif how == "a sheet cut it":
        (library / "A" / "LP" / "01.cue").write_text(
            'PERFORMER "Singer 1"\nTITLE "Another"\nFILE "01.flac" WAVE\n'
            '  TRACK 01 AUDIO\n    TITLE "S1"\n    INDEX 01 00:00:00\n'
            '  TRACK 02 AUDIO\n    TITLE "S2"\n    INDEX 01 00:01:00\n')
        _scan()
    else:
        for n, f in enumerate(lp if how == "all retagged" else lp[2:], 1):
            _tag(f, album="Another", tracknumber=f"{n}/4")
        _scan()
    content._ask_the_arriving()
    gone = {"Singer 1"} if how == "removed" else set()
    assert _due(cur) == {f"Singer {i}" for i in (1, 2, 3, 4)} - gone
    if how == "retagged":
        assert content.arriving_albums([_album("LP"), _album("Another")]) == {_album("LP"), _album("Another")}


@pytest.mark.parametrize("left", ["a disc of it", "another copy of it"])
def test_an_album_that_arrives_no_more_for_a_folder_removed_is_asked_again(cur, library, template, left):
    """The disc begun, or the copy cut short, is taken back whole: what is
    left arrives no more, and was asked with files it has no more."""
    _clean(cur)
    whole, cut = ("Set/CD1", "Set/CD2") if left == "a disc of it" else ("Set", "Set again")
    for folder, of in ((whole, 2), (cut, 3)):
        for i in (1, 2):
            _flac(template, library / "A" / folder / f"{i:02d}.flac", f"T{i} {of}" if "CD" in folder else f"T{i}", "Aurora",
                  "Set", track=f"{i}/{of}")
    _scan()
    assert content.arriving_albums([_album("Set")]) == {_album("Set")}
    _asked(cur)
    _remove(cur, f"/{cut}/01.flac", f"/{cut}/02.flac")
    assert content.arriving_albums([_album("Set")]) == set()
    content._ask_the_arriving()
    assert _due(cur) == {"Aurora"}
    _asked(cur)


def test_the_ai_tier_waits_for_an_explicit_scan_and_then_takes_the_deferred_files(cur):
    cur.execute("DELETE FROM user_settings WHERE key = 'canon.ai_pending_since'")
    first = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
    assert post_import._ai_since(first, take_arriving=False) is None
    assert post_import._ai_since(first + timedelta(hours=1), take_arriving=False) is None
    explicit = first + timedelta(hours=2)
    assert post_import._ai_since(explicit, take_arriving=True) == first
    assert post_import._ai_since(explicit, take_arriving=True) == explicit
