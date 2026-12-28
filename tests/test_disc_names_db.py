"""An album of several discs is called what its discs' tags share, never
after one of them (DISC-NAME-1, B-648).

"Harbour (CD1)" and "Harbour (CD2)" are one album, and until 2026-12-25 it was
called after the disc a scan happened to read first. The title is a function
of the files the album holds now (scanner.name_by_discs): whichever disc came
first, alone or together, imported here or at an HQPlayer, re-tagged or
removed. What names the album follows it.

On a real PostgreSQL — the module's scratch database; the re-read, the removal
and the CUE sheets with real FLAC files (test_library_reread_db's)."""

import random
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("mutagen.flac")

import scanner  # noqa: E402
from album_identity import disc_names, folder_title, shared_title  # noqa: E402
from tests.test_album_titles_db import _album  # noqa: E402
from tests.test_library_reread_db import _clean, _flac, _started, _tag, pytestmark, template  # noqa: E402,F401
from tests.test_library_reread_db import _scan as _walk  # noqa: E402
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from uuid_utils import album_uuid  # noqa: E402

BAND = "Aurora"
FORMS = [("Harbour Disc 1", "Harbour Disc 2"), ("Harbour [CD1]", "Harbour [CD2]"),
         ("Harbour, Disc 1", "Harbour, Disc 2"), ("Harbour CD1", "Harbour CD2"),
         ("Harbour (CD1)", "Harbour (CD2)")]


# ---------------------------------------------------------------------------
# The title
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tags,title", [
    *((form, "Harbour") for form in FORMS),
    (["Harbour (CD2)"], "Harbour (CD2)"),                               # one disc keeps its tag
    (["Harbour (CD1)", "Harbour"], "Harbour"),
    (["Harbour", "Harbour (DVD)"], "Harbour"),
    (["Harbour CD1 The Concert", "Harbour CD2 The Studio"], "Harbour"),
    (["Harbour (Disc 1: The Concert)", "Harbour (Disc 2: Remixes)"], "Harbour"),
    (["Harbour [Mono] (CD1)", "Harbour [Mono] (CD2)"], "Harbour [Mono]"),
    (["Harbour (CD1) [Mono]", "Harbour (CD2) [Mono]"], "Harbour [Mono]"),
    (["Harbour (Limited Edition CD1)", "Harbour (Limited Edition CD2)"], "Harbour (Limited Edition)"),
    (["Harbour (Live CD1 Night)", "Harbour (Live CD2 Day)"], "Harbour (Live)"),
    (["Harbour (Takes Vol. 1)", "Harbour (Takes Vol. 2)"], "Harbour (Takes)"),
    (["Harbour Disc 1 of 2", "Harbour Disc 2 of 2"], "Harbour"),
    (["Гавань (Диск 1)", "Гавань (Диск 2)"], "Гавань"),
    (["Harbour Disc One", "Harbour Disc Two"], "Harbour"),
    (["Harbour / Part 1", "Harbour / Part 2"], "Harbour"),
    (["Harbour Vol. 1 CD1", "Harbour Vol. 1 CD2"], "Harbour Vol. 1"),
    (["Harbour: Bonus Disc - Takes Vol. 1", "Harbour: Bonus Disc - Takes Vol. 2"], "Harbour: Bonus Disc - Takes"),
    (["Harbour (Volume I)", "Harbour (Volume II)"], "Harbour"),
    (["Гавань, том 1", "Гавань, том 2"], "Гавань"), (["Гавань. Часть 1", "Гавань. Часть 2"], "Гавань"),
    (["Harbour Vol. 1 Tides", "Harbour Vol. 2 Winds"], None),           # it ends neither
    (["Harbour Vol. 1 CD1", "Harbour Vol. 2 CD2"], None),               # two things tell them apart
    (["Harbour (Deluxe) CD1", "Harbour CD2"], None),
    (["Harbour (CD1)", "Harbour [CD 01]"], None),                       # one disc, said twice
    (["Disc 1", "Disc 2"], ""),
    ([], None)])
def test_the_title_the_tags_share(tags, title):
    assert shared_title(tags) == title == shared_title(reversed(list(tags)))


def test_what_a_title_is_told_by():
    assert disc_names("Harbour (CD1)") & disc_names("harbour") and not disc_names("Harbour (CD1)") & disc_names("Haven")


@pytest.mark.parametrize("path,title", [
    ("/m/Aurora/Collected Works", "Collected Works"), ("/m/Aurora/Collected Works/[FLAC]", "Collected Works"),
    ("/m/Aurora", None),                    # his own name
    ("/m/CD 1", None), ("/m/[FLAC]", None), ("/m", None), ("", None)])
def test_the_folder_that_names_an_album(path, title):
    assert folder_title(path, BAND, lambda p: p.startswith("/m/")) == title


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------

def _import(*entries, sink=scanner.LOCAL_FILES):
    stats = {}
    scanner.import_metadata([e for part in entries for e in part], sink=sink, stats=stats)
    assert not stats["errors"]


def _disc(root, n, title, folder=None, songs=("One", "Two"), **kw):
    return _album(f"{root}/{folder or f'CD{n}'}", title, [f"{s} {n}" for s in songs], artist=BAND, disc=n, **kw)


def _cards(cur):
    """{album title: (its id, its copies' folders)} of the albums with files."""
    cur.execute("""SELECT al.title, al.id::text, array_agg(DISTINCT av.directory_path ORDER BY av.directory_path)
                     FROM albums al JOIN album_variants av ON av.album_id = al.id
                    WHERE EXISTS (SELECT 1 FROM owned_files f WHERE f.album_variant_id = av.id)
                    GROUP BY al.id, al.title""")
    rows = cur.fetchall()
    assert len({r[0] for r in rows}) == len(rows)
    return {title: (album, [d.rsplit("/", 1)[-1] for d in dirs]) for title, album, dirs in rows}


def _one_card(title, *folders, credit=BAND):
    return {title: (str(album_uuid(title, credit)), sorted(folders))}


@pytest.fixture
def shelf(cur, library):
    """The folder of the library its files' rows are stored under."""
    _clean(cur)
    cur.execute("DELETE FROM hqp_endpoints")
    return _started()


@pytest.mark.parametrize("order", ["together", "first", "second"])
@pytest.mark.parametrize("tags", FORMS)
def test_two_discs_are_called_what_they_share(cur, shelf, tags, order):
    """Whichever disc came first, or both at once; a second look moves nothing."""
    discs = [_disc(f"{shelf}/Harbour", n, tag) for n, tag in enumerate(tags, 1)]
    if order == "together":
        _import(*discs)
    else:
        first, later = discs if order == "first" else reversed(discs)
        _import(first)
        tag = first[0][1]["album"]
        assert list(_cards(cur)) == [tag]                               # alone, it keeps its tag
        _import(later)
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2")
    with scanner.get_db_context() as db:
        assert scanner.name_by_discs(db, [a for a, _d in _cards(cur).values()]) == 0


def test_the_discs_of_one_folder(cur, shelf):
    both = _disc(shelf, 1, "Harbour (CD1)", "Harbour") + _disc(shelf, 2, "Harbour (CD2)", "Harbour", ("One", "Two", "Three"))
    _import(both)
    assert _cards(cur) == _one_card("Harbour", "Harbour")


def test_a_part_and_a_volume_of_their_own_folders_stay_two_albums(cur, shelf):
    """Two parts are one album only where the folder rule makes them one."""
    for kind in ("Part", "Vol."):
        _import(_disc(shelf, 1, f"Harbour {kind} 1", f"{kind} one"))
        _import(_disc(shelf, 1, f"Harbour {kind} 2", f"{kind} two", ("Three", "Four")))
    assert set(_cards(cur)) == {"Harbour Part 1", "Harbour Part 2", "Harbour Vol. 1", "Harbour Vol. 2"}
    _clean(cur)
    cur.execute("DELETE FROM albums")
    _import(_disc(shelf, 1, "Harbour Part 1", "both") + _disc(shelf, 2, "Harbour Part 2", "both"))
    assert _cards(cur) == _one_card("Harbour", "both")


@pytest.mark.parametrize("order", [1, -1])
def test_discs_whose_tags_name_no_album_take_their_folder_s_name(cur, shelf, order):
    """... where it names one: not the artist's own folder, nor the library's.
    Then the first of the discs' tags stays, whichever came first."""
    for root, title in ((f"{shelf}/{BAND}/Collected Works", "Collected Works"), (f"{shelf}/{BAND}", "Disc 1"),
                        (shelf, "Disc 1")):
        cur.execute("DELETE FROM media_files")
        cur.execute("DELETE FROM albums")
        for n in (1, 2)[::order]:
            _import(_disc(root, n, f"Disc {n}"))
        assert _cards(cur) == _one_card(title, "CD1", "CD2")


@pytest.mark.parametrize("order", [1, -1])
def test_volumes_that_are_one_album_are_named_by_none_of_them(cur, shelf, order):
    """The folder rule reads "Harbour: Bonus Disc - …" as an edition of
    "Harbour", so three disc folders tagged so are one album; a name of theirs
    joins nothing."""
    for n in (1, 2, 3)[::order]:
        _import(_disc(f"{shelf}/Harbour", n, f"Harbour: Bonus Disc - Takes Vol. {n}"))
    assert _cards(cur) == _one_card("Harbour: Bonus Disc - Takes", "CD1", "CD2", "CD3")


@pytest.mark.parametrize("order", [1, -1])
def test_discs_that_differ_by_more_than_the_mark_are_named_the_same_from_either(cur, shelf, order):
    for n, tag in ((1, "Harbour (Deluxe) CD1"), (2, "Harbour CD2"))[::order]:
        _import(_disc(f"{shelf}/Harbour", n, tag))
    assert _cards(cur) == _one_card("Harbour (Deluxe) CD1", "CD1", "CD2")


def test_an_album_of_a_group_and_one_the_canon_named_keep_their_names(cur, shelf):
    from tests.test_library_reread_db import _canon_rename
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"))
    _canon_rename(cur, _cards(cur)["Harbour (CD1)"][0], "Port", BAND)
    _import(_disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"))
    assert _cards(cur) == _one_card("Port", "CD1", "CD2")
    _import(_disc(f"{shelf}/Quay", 1, "Quay (CD1)", songs=("Three",)))
    cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified' "
                "WHERE title = 'Quay (CD1)'")
    _import(_disc(f"{shelf}/Quay", 2, "Quay (CD2)", songs=("Three",)))
    assert set(_cards(cur)) == {"Port", "Quay (CD1)"}


def test_an_import_of_many_goes_on_after_a_rename(cur, shelf):
    """The commit every 100 files names what it holds; the import then goes on
    with the albums as they are called now — the first one's third disc, and
    another copy of its first disc alone, whose id the rename left free."""
    many = [f"T{i}" for i in range(60)]
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)", songs=many),
            _disc(f"{shelf}/Harbour", 2, "Harbour (CD2)", songs=many),
            _disc(f"{shelf}/Harbour", 3, "Harbour (CD3)"),
            _disc(f"{shelf}/spare", 1, "Harbour (CD1)", "Harbour one"))
    assert _cards(cur) == {**_one_card("Harbour", "CD1", "CD2", "CD3"), **_one_card("Harbour (CD1)", "Harbour one")}
    cur.execute("SELECT al.title, ar.name FROM albums al JOIN album_artists aa ON aa.album_id = al.id "
                "JOIN artists ar ON ar.id = aa.artist_id ORDER BY 1")
    assert cur.fetchall() == [("Harbour", BAND), ("Harbour (CD1)", BAND)]


def test_an_import_cut_after_a_commit_left_it_named(cur, shelf, monkeypatch):
    many = [f"T{i}" for i in range(60)]
    cuts = iter([False] * 100 + [True])
    monkeypatch.setattr(scanner, "settle_copies", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        scanner.import_metadata(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)", songs=many)
                                + _disc(f"{shelf}/Harbour", 2, "Harbour (CD2)", songs=many),
                                sink=scanner.LOCAL_FILES, stats={}, cancel_check=lambda: next(cuts))
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2")


# ---------------------------------------------------------------------------
# What names the album
# ---------------------------------------------------------------------------

def _life(cur, album):
    """What the owner and the node keep of an album, each once."""
    cur.execute("UPDATE albums SET user_rating = 4.5 WHERE id = %s", (album,))
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (album,))
    cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, gen_random_uuid())", (album,))
    cur.execute("""INSERT INTO ai_album_abstentions (album_id, digest, kind, conf) VALUES (%s, 'd', 'skip', 'low')""",
                (album,))
    cur.execute("INSERT INTO album_residue_asked (album_id, digest, reason) VALUES (%s, 'd', 'no_fit')", (album,))
    cur.execute("""WITH f AS (SELECT f.id, f.track_id FROM media_files f JOIN album_variants av
                                  ON av.id = f.album_variant_id WHERE av.album_id = %s),
                        s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, track_count, ended_at)
                              SELECT 'album', 'An evening', %s, count(*), now() FROM f RETURNING id)
                   INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                   SELECT s.id, row_number() OVER (ORDER BY f.id), f.track_id, f.id, %s FROM s, f""", (album,) * 3)


def _kept(cur):
    """{what: the titles of the albums it is of}"""
    out = {}
    for what, sql in {
            "rating": "SELECT al.title FROM albums al WHERE al.user_rating = 4.5",
            "pick": "SELECT al.title FROM seed_picks x JOIN albums al ON al.id = x.album_id",
            "refusal": "SELECT al.title FROM ai_album_refusals x JOIN albums al ON al.id = x.album_id",
            "session": "SELECT al.title FROM listening_sessions x JOIN albums al ON al.id = x.origin_album_id",
            "slots": """SELECT al.title FROM session_tracks x JOIN albums al ON al.id = x.album_id
                          JOIN media_files f ON f.id = x.media_file_id
                          JOIN album_variants av ON av.id = f.album_variant_id AND av.album_id = al.id"""}.items():
        cur.execute(sql)
        out[what] = [r[0] for r in cur.fetchall()]
    return out


def _all_on(title):
    return {"rating": [title], "pick": [title], "refusal": [title], "session": [title], "slots": [title] * 2}


def test_what_names_the_album_follows_it(cur, shelf):
    _import(_disc(f"{shelf}/Harbour", 2, "Harbour (CD2)", year="1998"))
    _life(cur, _cards(cur)["Harbour (CD2)"][0])
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)", year="1998"))
    assert _kept(cur) == _all_on("Harbour")
    cur.execute("SELECT (SELECT count(*) FROM ai_album_abstentions), (SELECT count(*) FROM album_residue_asked), "
                "(SELECT array_agg(release_year) FROM albums), (SELECT array_agg(title_latin) FROM albums)")
    assert cur.fetchone() == (1, 1, [1998], ["harbour"])


def _slot(cur, title):
    """A slot of the queue as an album's Play all makes it."""
    from playback.queue import items_for_media_ids
    cur.execute("SELECT f.id FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id "
                "JOIN albums al ON al.id = av.album_id WHERE al.title = %s ORDER BY f.id LIMIT 1", (title,))
    (item,) = items_for_media_ids([cur.fetchone()[0]])
    return item


def _snapshot(cur, item):
    """The queue's slot in Listening history, archived now."""
    from psycopg2.extras import RealDictCursor
    from playback import sessions
    cur.execute("INSERT INTO listening_sessions (origin, title) VALUES ('mix', 'Tonight') RETURNING id")
    session = cur.fetchone()[0]
    with cur.connection.cursor(cursor_factory=RealDictCursor) as c:
        sessions._write_snapshot(
            c, {"id": session, "origin": "mix", "title": "Tonight", "origin_album_id": None, "seed_track_id": None},
            [(item.track_id, item.media_file_id, item.album_id)], None, ends=True)
    cur.execute("SELECT al.title, st.media_file_id FROM session_tracks st LEFT JOIN albums al ON al.id = st.album_id "
                "WHERE st.session_id = %s", (session,))
    (row,) = cur.fetchall()
    return row


@pytest.mark.parametrize("lived", ["discs", "plain"])
@pytest.mark.parametrize("came_first", ["discs", "plain"])
def test_a_set_and_a_plain_album_of_that_name_are_one_card(cur, shelf, came_first, lived):
    """As two folders tagged alike are, whichever came first; the rating, the
    sessions and the queue of either are the one card's."""
    one, two = (_disc(f"{shelf}/box", n, f"Harbour (CD{n})") for n in (1, 2))
    plain = _disc(shelf, 1, "Harbour", "Harbour", ("Five", "Six"))
    steps = [one, plain, two] if came_first == "discs" else [plain, one, two]
    item = None
    for entries in steps:
        _import(entries)
        if entries is (one if lived == "discs" else plain):
            title = "Harbour (CD1)" if lived == "discs" else "Harbour"
            _life(cur, _cards(cur)[title][0])
            item = _slot(cur, title)
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2", "Harbour")
    assert _kept(cur) == _all_on("Harbour")
    assert _snapshot(cur, item) == ("Harbour", item.media_file_id)
    from playback.queue import rebind_origins
    assert rebind_origins([item]) == [None]                             # the slot plays the file it named


@pytest.mark.parametrize("order", [1, -1])
def test_a_shared_name_is_spelled_alike_whichever_came_first(cur, shelf, order):
    """Two spellings are one id, so no re-key tells them apart: the discs', and
    a plain album's of that name. Where no mark is left out the first scanned
    keeps its spelling, as before."""
    entries = [_disc(f"{shelf}/box", 1, "Harbour: Tides CD1"), _disc(f"{shelf}/box", 2, "Harbour (Tides) CD2"),
               _disc(shelf, 1, "Harbour, Tides", "plain", ("Five", "Six"))]
    for e in entries[::order]:
        _import(e)
    assert _cards(cur) == _one_card("Harbour (Tides)", "CD1", "CD2", "plain")
    plain = [_disc(shelf, 1, "Mill, Night", "one"), _disc(shelf, 1, "Mill: Night", "two")][::order]
    for e in plain:
        _import(e)
    with scanner.get_db_context() as db:
        assert scanner.name_by_discs(db, [a for a, _d in _cards(cur).values()]) == 0
    assert plain[0][0][1]["album"] in _cards(cur)


def test_two_copies_of_an_album_part_where_one_is_a_disc_alone(cur, shelf):
    """A copy of the first disc alone is that disc's album: the card goes with
    the larger part, and what was played from the other's files follows it."""
    _import(_disc(f"{shelf}/spare", 1, "Harbour (CD1)", "Harbour one"), _disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"))
    assert _cards(cur) == _one_card("Harbour (CD1)", "CD1", "Harbour one")
    cur.execute("""INSERT INTO listening_sessions (origin, title, origin_album_id, seed_track_id, seed_media_file_id, ended_at)
                   SELECT 'track', 'One', av.album_id, f.track_id, f.id, now()
                     FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id""")
    _import(_disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"))
    assert _cards(cur) == {**_one_card("Harbour", "CD1", "CD2"), **_one_card("Harbour (CD1)", "Harbour one")}
    cur.execute("SELECT count(*) FROM listening_sessions s JOIN media_files f ON f.id = s.seed_media_file_id "
                "JOIN album_variants av ON av.id = f.album_variant_id AND av.album_id = s.origin_album_id")
    assert cur.fetchone() == (4,)


def test_two_copies_of_one_folder_stay_two(cur, shelf):
    """"Harbour [Live]" beside "Harbour CD1 [Live]" and its second disc in one
    folder: the folder rule reads two albums there, and a name makes them no
    one copy."""
    _import(_disc(shelf, 1, "Harbour [Live]", "all", ("Five",))
            + _disc(shelf, 1, "Harbour CD1 [Live]", "all") + _disc(shelf, 2, "Harbour CD2 [Live]", "all"))
    assert sorted(len(dirs) for _a, dirs in _cards(cur).values()) == [1, 1]


# ---------------------------------------------------------------------------
# An HQPlayer's own library
# ---------------------------------------------------------------------------

def test_the_discs_at_an_hqplayer_and_one_forgotten(cur, shelf):
    import hqp_library
    cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
    sink = scanner.FileSink("hqplayer", cur.fetchone()[0])
    _import(_disc("/music/Harbour", 2, "Harbour (CD2)"), sink=sink)
    _import(_disc("/music/Harbour", 1, "Harbour (CD1)"), sink=sink)
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2")
    cur.execute("SELECT id FROM hqp_library_files WHERE hqp_path LIKE '%/CD1/%'")
    with scanner.get_db_context() as db:
        hqp_library._forget(db, [r[0] for r in cur.fetchall()])
        db.commit()
    assert _cards(cur) == _one_card("Harbour (CD2)", "CD2")


# ---------------------------------------------------------------------------
# Files on the disk
# ---------------------------------------------------------------------------

def _files(template, library, n, tag, folder=None, name="Harbour"):
    return [_flac(template, library / BAND / name / (folder or f"CD{n}") / f"{i:02d}.flac", f"T{n}{i}", BAND, tag,
                  track=i, disc=n) for i in (1, 2)]


@pytest.mark.parametrize("tag", ["Harbour (CD%d)", "Harbour: Bonus Disc - Takes Vol. %d"])
def test_a_disc_that_goes_leaves_the_other_its_name(cur, shelf, library, template, tag):
    """Away, the disc keeps its rows and the album its name; removed, the disc
    left is the album its own tag names, as a first scan of it would make it."""
    import shutil
    for n in (1, 2):
        _files(template, library, n, tag % n)
    _walk()
    both = _one_card(shared_title([tag % 1, tag % 2]), "CD1", "CD2")
    assert _cards(cur) == both and both != _one_card(tag % 1, "CD1", "CD2")
    assert _walk()["added"] == 0 and _cards(cur) == both
    shutil.rmtree(library / BAND / "Harbour" / "CD1")
    _walk()
    assert _cards(cur) == both
    assert not scanner.plan_prune()["file_ids"]                         # a Rescan sets it aside, no more
    assert _cards(cur) == both
    plan = scanner.plan_away_removal()
    scanner.prune_missing_files(plan["file_ids"], scanner.prune_counts(plan), plan["uncut_ids"])
    assert _cards(cur) == _one_card(tag % 2, "CD2")


def test_a_retag_of_the_mark_alone_names_the_album_again(cur, shelf, library, template):
    """The disc's mark is no part of the folder rule's key: no file moves, and
    the album is called what its tags say now."""
    one = _files(template, library, 1, "Harbour (CD1)")
    _walk()
    for f in one:
        _tag(f, album="Harbour")
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1")
    for f in one:
        _tag(f, album="Harbour [CD1]")
    _walk()
    assert _cards(cur) == _one_card("Harbour [CD1]", "CD1")
    _tag(one[0], album="Harbour [CD2]")                                 # half of it
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1")


def test_a_disc_retagged_into_a_set_names_it(cur, shelf, library, template):
    """A copy moved by its tags (move_albums) into its sibling's album."""
    _files(template, library, 1, "Harbour (CD1)")
    two = _files(template, library, 2, "Something Else")
    _walk()
    assert set(_cards(cur)) == {"Harbour (CD1)", "Something Else"}
    for f in two:
        _tag(f, album="Harbour (CD2)")
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2")
    for f in two:
        _tag(f, album="Something Else")
    _walk()
    assert _cards(cur) == {**_one_card("Harbour (CD1)", "CD1"), **_one_card("Something Else", "CD2")}


def _two_rips(template, library, name, form):
    """Two rips that say one disc number each, so that every one is an album by its own tag."""
    return [[_flac(template, library / BAND / name / rip / f"{i:02d}.flac", f"{rip} {i}", BAND, form % (name, n), track=i)
             for i in (1, 2)] for n, rip in enumerate(("one", "two"), 1)]


def _lives(cur):
    """{the rip: (its card's title, its evening, its rating, pick, refusals, cover, the evening's slots on the card)}"""
    cur.execute("""SELECT split_part(min(t.title), ' ', 1), al.id::text, al.title,
                          (SELECT string_agg(s.title, ', ') FROM listening_sessions s WHERE s.origin_album_id = al.id),
                          al.user_rating::float, (SELECT sp.rank FROM seed_picks sp WHERE sp.album_id = al.id),
                          (SELECT array_agg(left(r.mbid::text, 1)) FROM ai_album_refusals r WHERE r.album_id = al.id),
                          al.cover_url,
                          (SELECT count(*) FROM session_tracks st WHERE st.album_id = al.id
                              AND st.media_file_id = ANY(array_agg(f.id)))
                     FROM albums al JOIN album_variants av ON av.album_id = al.id
                     JOIN media_files f ON f.album_variant_id = av.id JOIN tracks t ON t.id = f.track_id
                    GROUP BY al.id""")
    rows = cur.fetchall()
    assert all(album == str(album_uuid(title, BAND)) for _r, album, title, *_ in rows), rows
    assert len({r[0] for r in rows}) == len(rows), rows
    return {rip: (title, *life) for rip, _album, title, *life in rows}


def _live(cur, rips):
    """Each rip's album with a life of its own; what _lives is to say of them under the titles given."""
    for n, rip in enumerate(rips, 1):
        cur.execute("""SELECT av.album_id FROM album_variants av JOIN media_files f ON f.album_variant_id = av.id
                         JOIN tracks t ON t.id = f.track_id WHERE t.title = %s""", (f"{rip} 1",))
        (album,), = cur.fetchall()
        cur.execute("UPDATE albums SET user_rating = %s, cover_url = %s WHERE id = %s", (n, f"cover {n}", album))
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, %s)", (album, n))
        cur.execute("INSERT INTO ai_album_refusals (album_id, mbid) VALUES (%s, %s)", (album, str(n) * 32))
        cur.execute("""WITH s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                                  VALUES ('album', %s, %s, now()) RETURNING id)
                       INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                       SELECT s.id, row_number() OVER (ORDER BY f.id), f.track_id, f.id, av.album_id
                         FROM s, media_files f JOIN album_variants av ON av.id = f.album_variant_id WHERE av.album_id = %s""",
                    (f"evening {n}", album, album))
    return lambda *titles: {rip: (title, f"evening {n}", float(n), n, [str(n)], f"cover {n}", 2)
                            for n, (rip, title) in enumerate(zip(rips, titles), 1)}


MARKS = ["%s (CD%d)", "%s, Part %d"]
MARKS_IN_ORDER = {("Haven", MARKS[1]), ("Tidewater", MARKS[0]), ("Tidewater", MARKS[1])}    # by the ids of 1 and 2


@pytest.mark.parametrize("name", ["Harbour", "Haven", "Tidewater"])     # their ids sort either way
@pytest.mark.parametrize("form", MARKS)
@pytest.mark.parametrize("to", [(2, 1), (2, 3), (0, 1)])
def test_albums_whose_marks_change_in_one_walk_keep_each_its_own(cur, shelf, library, template, name, form, to):
    """Marks put right on a shelf: two trade them, all move on by one, or the
    first gives its up. The names are one answer: no album is met by a card
    that is on its way to another name, and what is on each stays with its
    files."""
    def tag(n):
        return form % (name, n) if n else name
    assert (album_uuid(tag(1), BAND) < album_uuid(tag(2), BAND)) == ((name, form) in MARKS_IN_ORDER)
    rips = _two_rips(template, library, name, form)
    _walk()
    said = _live(cur, ("one", "two"))
    assert _lives(cur) == said(tag(1), tag(2))
    for files, n in zip(rips, to):
        for f in files:
            _tag(f, album=tag(n))
    _walk()
    assert _lives(cur) == said(*map(tag, to))
    with scanner.get_db_context() as db:
        assert scanner.name_by_discs(db, [a for a, _d in _cards(cur).values()]) == 0


LAYOUTS = {"a folder each": "{rip}/{i:02d}.flac", "one folder": "{rip} {i:02d}.flac",
           "a disc's folder each": "CD{n}/{i:02d}.flac", "two discs each": "{rip}/CD{i}/01.flac"}


def _rips(template, library, layout, titles):
    """A rip of two songs per title, one after another as the walk lists them."""
    return [[_flac(template, library / BAND / "Shelf" / LAYOUTS[layout].format(rip=rip, n=n, i=i), f"{rip} {i}", BAND, title,
                   track=1 if layout == "two discs each" else i, disc=i if layout == "two discs each" else None)
             for i in (1, 2)] for n, (rip, title) in enumerate(zip(("one", "two", "three"), titles), 1)]


def _retitle(rips, titles):
    for files, title in zip(rips, titles):
        for f in files:
            _tag(f, album=title)
    _walk()


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("was,to", [
    (("Night Bus", "Day Train"), ("Day Train", "Night Bus")), (("Day Train", "Night Bus"), ("Night Bus", "Day Train")),
    (("Night Bus", "Day Train"), ("Day Train", "Harbour")), (("Day Train", "Night Bus"), ("Night Bus", "Harbour")),
    (("Night Bus", "Day Train"), ("Harbour", "Night Bus")), (("Day Train", "Night Bus"), ("Harbour", "Day Train")),
    (("Night Bus", "Day Train", "Harbour"), ("Day Train", "Harbour", "Night Bus")),
    (("Night Bus", "Day Train", "Harbour"), ("Harbour", "Night Bus", "Day Train"))],
    ids=["swap", "swap-2", "chain", "chain-2", "chain-back", "chain-back-2", "ring", "ring-back"])
def test_albums_that_trade_titles_in_one_walk_keep_each_its_own(cur, shelf, library, template, was, to, layout):
    """Swapped tags put right, or a row of them that moves on by one: the first
    copy moved was met by the album still under its new name, and the two were
    one card with one rating and all the evenings (B-662)."""
    rips = _rips(template, library, layout, was)
    _walk()
    names = ("one", "two", "three")[:len(was)]
    said = _live(cur, names)
    assert _lives(cur) == said(*was)
    queued = {rip: _slot(cur, title) for rip, title in zip(names, was)}
    _retitle(rips, to)
    assert _lives(cur) == said(*to)
    # a song queued before the trade is archived with the album its file is of
    assert {rip: _snapshot(cur, item)[0] for rip, item in queued.items()} == dict(zip(names, to))
    _retitle(rips, to)
    assert _lives(cur) == {rip: (*life[:-1], 3) for rip, life in said(*to).items()}      # that evening's slot too


def test_titles_dealt_anew_at_random(cur, shelf, library, template):
    """Twelve albums' titles dealt anew in one walk, some alike, some new: a
    rip alone under its new title has the life its album had, those of one
    title are one card with all their evenings."""
    rnd = random.Random(662)
    pool = ["Night Bus", "Day Train", "Harbour", "Haven", "Tidewater", "Quay", "Heron", "Ferry", "Marsh", "Low Ebb",
            "Alder", "Birch", "Cedar", "Ember", "Fjord", "Glass"]
    for _round in range(4):
        _clean(cur)
        names = [f"r{n:02d}" for n in range(12)]
        was, to = dict(zip(names, rnd.sample(pool, 12))), {r: rnd.choice(pool) for r in names}
        files = {r: _flac(template, library / BAND / "Shelf" / f"{r}" / "01.flac", r, BAND, was[r], track=1) for r in names}
        _walk()
        for n, (r, title) in enumerate(was.items()):
            album = str(album_uuid(title, BAND))
            cur.execute("UPDATE albums SET user_rating = %s WHERE id = %s", (n % 10 / 2 + .5, album))
            cur.execute("INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at) VALUES ('album', %s, %s, now())", (r, album))
        for r, title in to.items():
            _tag(files[r], album=title)
        _walk()
        cur.execute("""SELECT al.title, al.id::text, al.user_rating::float,
                              (SELECT array_agg(DISTINCT t.title ORDER BY t.title) FROM album_variants av JOIN media_files f
                                   ON f.album_variant_id = av.id JOIN tracks t ON t.id = f.track_id WHERE av.album_id = al.id),
                              (SELECT array_agg(s.title ORDER BY s.title) FROM listening_sessions s WHERE s.origin_album_id = al.id)
                         FROM albums al""")
        cards = {title: rest for title, *rest in cur.fetchall()}
        assert cards.keys() == set(to.values())
        for title, (album, rated, rips, evenings) in cards.items():
            assert album == str(album_uuid(title, BAND)) and rips == evenings == sorted(r for r in names if to[r] == title), title
            assert rated in {names.index(r) % 10 / 2 + .5 for r in rips}, title


STAYS = ["listed", "another copy", "at an HQPlayer", "in part", "picked"]


def _keep(cur, template, files, rip, title, how):
    """Gives an album what it stays under its title for when `files` leave it; the files that stay with it."""
    def more(*numbers, folder=files[0].parent):
        return [_flac(template, folder / files[0].name.replace("01", f"{n:02d}"), f"{rip} {n}", BAND, title, track=n) for n in numbers]
    rest = more(3) if how == "in part" else []
    album = str(album_uuid(title, BAND))
    if how == "listed":
        cur.execute("UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified' WHERE id = %s", (album,))
        cur.execute("INSERT INTO album_tracks (album_id, disc, position, track_id) SELECT %s, 1, row_number() OVER (), f.track_id "
                    "FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id WHERE av.album_id = %s", (album, album))
    elif how == "at an HQPlayer":
        cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
        _import(_album(f"/hqp/{rip}", title, [f"{rip} 1", f"{rip} 2"], artist=BAND),
                sink=scanner.FileSink("hqplayer", cur.fetchone()[0]))
    elif how == "picked":
        files += more(3, 4)
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) SELECT %s, 1, count(*) + 1 FROM seed_picks", (album,))
    elif how == "another copy":
        more(1, 2, folder=files[0].parent.with_name(f"{rip} again"))
    _walk()
    return rest


def _deal(dealt):
    """[(file, its album's title from now on)], each folder's tracks of an album numbered from 1."""
    numbers = Counter()
    for f, title in dealt:
        numbers[f.parent, title] += 1
        _tag(f, album=title, tracknumber=numbers[f.parent, title])
    _walk()


def _rated(cur, titles):
    """Each album of these with a rating, and an evening of all its files' songs."""
    for n, title in enumerate(titles, 1):
        album = str(album_uuid(title, BAND))
        cur.execute("UPDATE albums SET user_rating = %s WHERE id = %s", (n / 2, album))
        cur.execute("""WITH s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                                  VALUES ('album', %s, %s, now()) RETURNING id)
                       INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                       SELECT s.id, row_number() OVER (ORDER BY f.id), f.track_id, f.id, av.album_id
                         FROM s, media_files f JOIN album_variants av ON av.id = f.album_variant_id WHERE av.album_id = %s""",
                    (title, album, album))


def _on_shelf(cur):
    """{title: (the rips on it, its rating, the albums its evenings were)}, and the slots whose file is on another card"""
    cur.execute("""SELECT al.title, al.id::text,
                          ARRAY(SELECT DISTINCT split_part(t.title, ' ', 1) FROM album_variants av JOIN owned_files f
                                    ON f.album_variant_id = av.id JOIN tracks t ON t.id = f.track_id WHERE av.album_id = al.id ORDER BY 1),
                          al.user_rating::float,
                          ARRAY(SELECT s.title FROM listening_sessions s WHERE s.origin_album_id = al.id ORDER BY 1)
                     FROM albums al""")
    rows = cur.fetchall()
    assert all(album == str(album_uuid(title, BAND)) for title, album, *_ in rows), rows
    cur.execute("""SELECT DISTINCT split_part(t.title, ' ', 1) FROM session_tracks st JOIN tracks t ON t.id = st.track_id
                     JOIN media_files f ON f.id = st.media_file_id JOIN album_variants av ON av.id = f.album_variant_id
                    WHERE st.album_id <> av.album_id""")
    return {title: tuple(rest) for title, _album, *rest in rows}, {r for r, in cur.fetchall()}


@pytest.mark.parametrize("layout", ["a folder each", "one folder"])
@pytest.mark.parametrize("how", STAYS)
@pytest.mark.parametrize("was,to", [
    (("Night Bus", "Day Train"), ("Day Train", "Night Bus")), (("Day Train", "Night Bus"), ("Night Bus", "Day Train")),
    (("Night Bus", "Day Train", "Harbour"), ("Day Train", "Harbour", "Night Bus")),
    (("Night Bus", "Day Train", "Harbour"), ("Harbour", "Night Bus", "Day Train")),
    (("Night Bus", "Day Train", "Harbour"), ("Day Train", "Harbour", "Harbour"))],
    ids=["swap", "swap-2", "ring", "ring-back", "between-two"])
def test_albums_that_trade_titles_where_one_stays_keep_their_names(cur, shelf, library, template, was, to, how, layout):
    """The first of them cannot go with its files: it has MusicBrainz's
    tracklist, another copy, or leaves in part. The other went alone, into its
    card, and one rating of the two was gone, all the evenings on one."""
    rips = _rips(template, library, layout, was)
    _walk()
    rest = _keep(cur, template, rips[0], "one", was[0], how)
    _rated(cur, was)
    names, goes = ("one", "two", "three"), [[t] * 2 for t in to]
    if how == "picked":
        goes[0] += ["Haven"] * 2
    _deal([(f, title) for files, titles in zip(rips, goes) for f, title in zip(files, titles)] + [(f, was[0]) for f in rest])
    on = {title: {rip for rip, titles in zip(names, goes) if title in titles} for title in (*was, *goes[0])}
    if how in ("another copy", "at an HQPlayer", "in part"):
        on[was[0]].add("one")
    said = {title: (sorted(on[title]), n / 2, [title]) for n, title in enumerate(was, 1)}
    if how == "picked":
        said["Haven"] = (["one"], None, [])
    assert _on_shelf(cur) == (said, set())
    _walk()
    assert _on_shelf(cur) == (said, set())
    cur.execute("SELECT album_id::text FROM seed_picks")
    assert cur.fetchall() == [(str(album_uuid(was[0], BAND)),)] * (how == "picked")


@pytest.mark.parametrize("renamed", ["Night Bus", "Harbour"])
def test_a_trade_while_the_canon_renames_an_album_beside_the_walk(cur, shelf, library, template, monkeypatch, renamed):
    """Between the walk's two looks at the albums, one of the trade or one
    beside it: the walk ended there, none of its albums moved."""
    from canon.identity import rename_albums
    rips = _rips(template, library, "a folder each", ("Night Bus", "Day Train", "Harbour"))
    _walk()
    real, give_up, looked = scanner._albums_of, scanner._give_up_names, []

    def look(db, copies):
        out = real(db, copies)
        if not looked:
            looked.append(out)
            with scanner.get_db_context() as other:
                rename_albums(other, {str(album_uuid(renamed, BAND)): (str(album_uuid("Ferry", BAND)), "Ferry")})
        return out

    def given(*args):
        with monkeypatch.context() as m:
            m.setattr(scanner, "_albums_of", look)
            return give_up(*args)
    monkeypatch.setattr(scanner, "_give_up_names", given)
    _retitle(rips, ("Day Train", "Night Bus", "Quay"))
    assert looked and {title: rips_on for title, (rips_on, *_rest) in _on_shelf(cur)[0].items()} == {
        "Day Train": ["one"], "Night Bus": ["two"], "Quay": ["three"]}


def test_a_name_a_copy_takes_without_its_row_keeps_what_is_on_it(cur, shelf, library, template):
    """Two copies part, and the row goes with the other of them."""
    one, two, _three = _rips(template, library, "a folder each", was := ("Night Bus", "Day Train", "Harbour"))
    again = [_flac(template, library / BAND / "Shelf" / "one again" / f.name, f"one {n}", BAND, "Night Bus", track=n) for n, f in enumerate(one, 1)]
    _walk()
    _rated(cur, was)
    _deal([*((f, "Day Train") for f in one), *((f, "Haven") for f in again), *((f, "Harbour") for f in two)])
    assert _on_shelf(cur)[0] == {"Day Train": (["one"], 1., ["Day Train"]), "Haven": (["one"], .5, ["Night Bus"]),
                                 "Harbour": (["three", "two"], 1.5, ["Harbour"])}


@pytest.mark.parametrize("rated", [True, False])
def test_an_album_goes_to_a_card_with_no_files_unless_he_rated_it(cur, shelf, library, template, rated):
    rips = _rips(template, library, "a folder each", was := ("Night Bus", "Day Train"))
    _walk()
    _keep(cur, template, rips[0], "one", "Night Bus", "another copy")
    _rated(cur, was)
    cur.execute("INSERT INTO albums (id, title, user_rating) VALUES (%s, 'Harbour', %s)",
                (str(album_uuid("Harbour", BAND)), 4 if rated else None))
    _retitle(rips, ("Day Train", "Harbour"))
    two = (1., ["Day Train"])
    assert _on_shelf(cur)[0] == {"Night Bus": (["one"], .5, ["Night Bus"]), "Day Train": (["one"], *(two if rated else (None, []))),
                                 "Harbour": (["two"], *((4., []) if rated else two))}


@pytest.mark.parametrize("disc", [1, 2])
def test_a_name_a_disc_was_to_take_is_the_set_s(cur, shelf, library, template, disc):
    """Two discs that leave a listed album for "Quay (CD1)" and "Quay (CD2)"
    are one album, whichever of the two names a card had."""
    discs = [_flac(template, library / BAND / "Shelf" / f"CD{d}" / f"{i:02d}.flac", f"one {d}{i}", BAND, "Harbour", track=i, disc=d)
             for d in (1, 2) for i in (1, 2)]
    (other,) = _rips(template, library, "a folder each", (f"Quay (CD{disc})",))
    for f in other:
        _tag(f, title=f"two {f.stem}")
    _walk()
    _keep(cur, template, discs, "one", "Harbour", "listed")
    _rated(cur, ("Harbour", f"Quay (CD{disc})"))
    for f, d in zip(discs, (1, 1, 2, 2)):
        _tag(f, album=f"Quay (CD{d})")
    _retitle([other], ("Harbour",))
    assert _on_shelf(cur) == ({"Harbour": (["two"], .5, ["Harbour"]), "Quay": (["one"], 1., [f"Quay (CD{disc})"])}, set())


def _dealt_round(cur, library, template, rnd):
    """Ten albums' titles dealt anew, some of them of albums that stay."""
    pool = ["Night Bus", "Day Train", "Harbour", "Haven", "Tidewater", "Quay", "Heron", "Ferry", "Marsh", "Low Ebb",
            "Alder", "Birch", "Cedar", "Ember", "Fjord", "Glass"]
    names = [f"r{n:02d}" for n in range(10)]
    was = dict(zip(names, rnd.sample(pool, 10)))
    layout = LAYOUTS[rnd.choice(["a folder each", "one folder"])]
    files = {r: [_flac(template, library / BAND / "Shelf" / layout.format(rip=r, i=i), f"{r} {i}", BAND, was[r], track=i)
                 for i in (1, 2)] for r in names}
    _walk()
    hows = {r: rnd.choice([h for h in STAYS if h != "at an HQPlayer"]) for r in names if rnd.random() < .35}
    rest = [(f, was[r]) for r, how in hows.items() for f in _keep(cur, template, files[r], r, was[r], how)]
    _rated(cur, was.values())
    dealt = rnd.sample(list(was.values()), 10)
    to = {r: [t if rnd.random() < .8 else rnd.choice(pool)] for r, t in zip(names, dealt)}
    for r in names:
        if hows.get(r) == "picked":
            to[r].append(rnd.choice([t for t in pool if t not in to[r]]))
    _deal([(f, to[r][i // 2]) for r in names for i, f in enumerate(files[r])] + rest)

    rip_of = {title: r for r, title in was.items()}
    stay = {was[r] for r in names if r in hows or to[r] == [was[r]]}
    kept = set(stay)
    for title in stay:          # who takes his title, and whose that one takes … up to one that stays
        for step in to[rip_of[title]]:
            way = []
            while step in rip_of and step not in stay and step not in way:
                way.append(step)
                step, = to[rip_of[step]]
            if step in stay:
                kept.update(way)
    shelf, astray = _on_shelf(cur)
    said = (was, hows, to)
    assert shelf.keys() == kept | {t for titles in to.values() for t in titles}, said
    for title, (rips, rated, evenings) in shelf.items():
        came = {r for r in names if title in to[r]}
        rest = {rip_of[title]} if title in kept and hows.get(rip_of[title]) in ("another copy", "in part") else set()
        went = [was[r] for r in came if was[r] not in kept]         # with their rows
        assert rips == sorted(came | rest), (title, said)
        assert evenings == sorted([*went, *([title] if title in kept else [])]), (title, said)
        ratings = {t: n / 2 for n, t in enumerate(was.values(), 1)}
        assert rated in ({ratings[title]} if title in kept else {ratings[t] for t in went} or {None}), (title, said)
    assert astray <= set(hows), said            # what stays where no one trades with it keeps its evening whole
    _walk()
    assert _on_shelf(cur) == (shelf, astray), said


def test_titles_dealt_anew_among_albums_that_stay(cur, shelf, library, template):
    """A rating or an evening is gone or astray in no deal: an album whose name
    comes from one that stays and whose files go to one that stays is on its
    card yet, the others' life is where their files are."""
    rnd = random.Random(670)
    for _round in range(5):
        _clean(cur)
        cur.execute("DELETE FROM media_files; DELETE FROM album_variants; DELETE FROM albums")
        shutil.rmtree(library / BAND, ignore_errors=True)
        _dealt_round(cur, library, template, rnd)


def test_a_picked_album_that_comes_apart_keeps_its_row_from_the_one_that_takes_its_title(cur, shelf, library, template):
    """An album the seed picked stays where its files leave for several; the
    copy that takes its title in the same walk is one with it, as any other."""
    one, two = _rips(template, library, "a folder each", ("Night Bus", "Day Train"))
    one += [_flac(template, one[0].parent / f"{i:02d}.flac", f"one {i}", BAND, "Night Bus", track=i) for i in (3, 4)]
    _walk()
    cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 7)", (str(album_uuid("Night Bus", BAND)),))
    for i, f in enumerate(one):
        _tag(f, album="Harbour" if i < 2 else "Haven", tracknumber=i % 2 + 1)
    _retitle([two], ["Night Bus"])
    assert {t: a for t, (a, _d) in _cards(cur).items()} == {t: str(album_uuid(t, BAND)) for t in ("Harbour", "Haven", "Night Bus")}
    cur.execute("SELECT album_id::text, rank FROM seed_picks")
    assert cur.fetchall() == [(str(album_uuid("Night Bus", BAND)), 7)]


def test_marks_dealt_anew_at_random(cur, shelf):
    """Of each name two to six rips that are no set of one another, their marks
    dealt anew in one round, some alike: a rip alone under its new name has the
    life its album had, those of one name are one card with all their evenings."""
    rnd = random.Random(12)
    was, to = {}, {}
    for name in ("Harbour", "Haven", "Tidewater", "Quay", "Heron", "Kingfisher", "Ferry", "Marsh", "Low Ebb", "Night Bus", "Alder", "Birch"):
        marks = [name, *(f"{name} (CD{n})" for n in range(1, 9))]
        for n, tag in enumerate(rnd.sample(marks, rnd.randint(2, 6))):
            was[f"{name} {n}"], to[f"{name} {n}"] = tag, rnd.choice(marks)
    _import(*(_disc(f"{shelf}/{rip}", 1, tag, rip, (rip,)) for rip, tag in was.items()))
    rating = {rip: n % 10 / 2 + .5 for n, rip in enumerate(was)}
    for rip, tag in was.items():
        album = str(album_uuid(tag, BAND))
        cur.execute("UPDATE albums SET user_rating = %s, cover_url = %s WHERE id = %s", (rating[rip], rip, album))
        cur.execute("INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at) VALUES ('album', %s, %s, now())", (rip, album))
    for rip, tag in to.items():
        cur.execute("UPDATE media_files SET raw_album = %s WHERE file_path LIKE %s", (tag, f"%/{rip}/{rip}/%"))
        cur.execute("UPDATE album_variants SET raw_title = %s WHERE directory_path LIKE %s", (tag, f"%/{rip}/{rip}"))
    with scanner.get_db_context() as db:
        scanner.name_by_discs(db, [str(album_uuid(tag, BAND)) for rip, tag in was.items() if tag != to[rip]])
        db.commit()
    cur.execute("""SELECT al.title, al.id::text, al.user_rating::float, al.cover_url,
                          (SELECT array_agg(s.title ORDER BY s.title) FROM listening_sessions s WHERE s.origin_album_id = al.id)
                     FROM albums al""")
    cards = {title: (album, rated, cover, evenings) for title, album, rated, cover, evenings in cur.fetchall()}
    rips = {tag: sorted(r for r in to if to[r] == tag) for tag in to.values()}
    assert {title: folders for title, (_a, folders) in _cards(cur).items()} == rips and cards.keys() == rips.keys()
    for tag, (album, rated, cover, evenings) in cards.items():
        assert album == str(album_uuid(tag, BAND)) and evenings == rips[tag], tag
        assert rated in {rating[r] for r in rips[tag]} and cover in rips[tag], tag


@pytest.mark.parametrize("case", ["the other of two comes after the commit", "a commit within the album"])
def test_a_commit_of_a_long_walk_falls_between_no_two_names(cur, shelf, library, template, case):
    """The rows read again are written a hundred at a time, and named at each
    writing. An album is named when all that share its name are read: never
    after the one that still has the name it takes, nor after half of itself."""
    trade = case.startswith("the other")
    songs = 100 if trade else 103
    one = [_flac(template, library / BAND / "a" / "one" / f"{i:03d}.flac", f"one {i}", BAND, "Harbour (CD1)", track=i)
           for i in range(1, songs + 1)]
    tag = "Harbour (CD2)" if trade else "Harbour"
    two = [_flac(template, library / BAND / "b" / "two" / f"{i}.flac", f"two {i}", BAND, tag, track=i) for i in (1, 2)]
    _walk()
    _live(cur, ("one", "two"))
    for f in one:
        _tag(f, album="Harbour (CD2)")
    for f in two if trade else ():
        _tag(f, album="Harbour (CD1)")
    _walk()
    assert {rip: life[:3] for rip, life in _lives(cur).items()} == {
        "one": ("Harbour (CD2)", "evening 1", 1.0), "two": ("Harbour (CD1)" if trade else "Harbour", "evening 2", 2.0)}


def test_albums_far_apart_that_trade_marks_hold_up_no_commit(cur, shelf, monkeypatch):
    """The files of one name are read one after another wherever they lie, the
    others after them: a commit waits for one name, not for all that is read
    between its first file and its last."""
    ends = [_disc(f"{shelf}/{place}", 1, tag, rip) for place, rip, tag in (
        ("a", "one", "Harbour (CD1)"), ("z", "two", "Harbour (CD2)"))]
    others = [_disc(f"{shelf}/m", 1, f"Record {n:02d}", f"r{n:02d}", tuple(f"{n} {i}" for i in range(10))) for n in range(40)]
    entries = [e for part in (ends[0], *others, ends[1]) for e in part]
    _import(entries)
    cur.execute("UPDATE albums SET user_rating = CASE title WHEN 'Harbour (CD1)' THEN 1 ELSE 2 END WHERE title LIKE 'Harbour%'")
    with scanner.get_db_context() as db:
        rows = {r.file_path: r for r in db.execute(scanner._REREAD_ROWS_SQL, {"paths": [md["file_path"] for _d, md in entries]})}
    trade = {"Harbour (CD1)": "Harbour (CD2)", "Harbour (CD2)": "Harbour (CD1)"}
    again = [(d, {**md, "album": trade.get(md["album"], md["album"])}, rows[md["file_path"]]) for d, md in entries]
    stats, locked, lock = {"errors": 0}, [], scanner.lock_credits
    monkeypatch.setattr(scanner, "lock_credits", lambda db: locked.append(stats.get("reread", 0)) or lock(db))
    scanner.reread_metadata(again, {md["file_path"]: (md["album"], BAND, None, None) for _d, md, _r in again}, stats, {}, set())
    assert stats["reread"] == 404 and locked == [0, 100, 200, 300, 400]         # taken anew after each commit
    cur.execute("SELECT title, user_rating::int FROM albums WHERE title LIKE 'Harbour%' ORDER BY 1")
    assert cur.fetchall() == [("Harbour (CD1)", 2), ("Harbour (CD2)", 1)]


def test_a_card_that_gives_up_no_name_is_met_in_the_walk_that_moves_others(cur, shelf, library, template):
    """One of two that trade places ends under the name of an album no tag
    changed for: the two are one album in two copies, with both lives."""
    one, two = _two_rips(template, library, "Harbour", "%s (CD%d)")
    _flac(template, library / BAND / "Harbour" / "plain" / "01.flac", "plain 1", BAND, "Harbour", track=1)
    _walk()
    _live(cur, ("one", "two"))
    for files, tag in ((one, "Harbour (CD2)"), (two, "Harbour")):
        for f in files:
            _tag(f, album=tag)
    _walk()
    assert _cards(cur) == {**_one_card("Harbour (CD2)", "one"), **_one_card("Harbour", "plain", "two")}
    cur.execute("SELECT title, user_rating::int FROM albums ORDER BY 1")
    assert cur.fetchall() == [("Harbour", 2), ("Harbour (CD2)", 1)]


def test_the_discs_of_cue_sheets(cur, shelf, library, template):
    """An image a disc, each with its sheet; and a sheet that goes with its
    disc's slices leaves the image, tagged as another album, by itself."""
    sheets = []
    for n in (1, 2):
        d = library / BAND / "Harbour" / f"CD{n}"
        _flac(template, d / "image.flac", f"Side {n}", BAND, f"Image {n}", track=1, disc=n)
        sheets.append(d / "image.cue")
        sheets[-1].write_text(f'PERFORMER "{BAND}"\nTITLE "Harbour (CD{n})"\nFILE "image.flac" WAVE\n'
                              f'  TRACK 01 AUDIO\n    TITLE "A{n}"\n    INDEX 01 00:00:00\n'
                              f'  TRACK 02 AUDIO\n    TITLE "B{n}"\n    INDEX 01 00:01:00\n')
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2")
    sheets[0].unlink()
    _walk()
    assert _cards(cur) == {**_one_card("Harbour (CD2)", "CD2"), **_one_card("Image 1", "CD1")}


def _genres(cur):
    cur.execute("SELECT al.title, g.name, ag.count FROM album_genres ag JOIN albums al ON al.id = ag.album_id "
                "JOIN genres g ON g.id = ag.genre_id WHERE ag.source = 'filetag' ORDER BY 1, 2")
    return cur.fetchall()


def test_the_genres_of_a_card_two_albums_became(cur, shelf, library, template):
    for f in _files(template, library, 1, "Harbour", folder="plain") + _files(template, library, 1, "Harbour (CD1)", name="Box"):
        _tag(f, genre="Jazz")
    _walk()
    assert _genres(cur) == [("Harbour", "Jazz", 2), ("Harbour (CD1)", "Jazz", 2)]
    for f in _files(template, library, 2, "Harbour (CD2)", name="Box"):
        _tag(f, genre="Jazz")
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1", "CD2", "plain") and _genres(cur) == [("Harbour", "Jazz", 6)]


def test_files_read_again_after_the_rename_count_for_the_album(cur, shelf, library, template):
    """A re-read of more than one commit renames the album at the first; the
    genres of the files read after it are that album's."""
    files = [_flac(template, library / BAND / "Harbour" / "CD1" / f"{i:03d}.flac", f"T{i}", BAND, "Harbour (CD1)",
                   track=i, disc=1, genre="Rock") for i in range(1, 104)]
    _walk()
    for f in files:
        _tag(f, album="Harbour", genre="Jazz")
    _walk()
    assert _cards(cur) == _one_card("Harbour", "CD1") and _genres(cur) == [("Harbour", "Jazz", 103)]


# ---------------------------------------------------------------------------
# A set some wrong group took, given its own title back: the mover of
# album_titles_v1, trigram_letters_v1 and misnamed_albums_v1
# ---------------------------------------------------------------------------

def _misled(cur, apart=False):
    """Every copy on the shelf in an album of one wrong group, or each in an album of its own of it."""
    cur.execute("SELECT id, raw_title, raw_artist FROM album_variants ORDER BY directory_path")
    copies = [dict(v=v, title=title, credit=credit, rg="a group", album=str(album_uuid(f"Port {n}" if apart else "Port", BAND)))
              for n, (v, title, credit) in enumerate(cur.fetchall())]
    for c in copies:
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence) "
                    "VALUES (%s, 'Port', md5('Port')::uuid, 'overlap_verified') ON CONFLICT DO NOTHING", (c["album"],))
        cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists ON CONFLICT DO NOTHING",
                    (c["album"],))
        cur.execute("UPDATE album_variants SET album_id = %s WHERE id = %s", (c["album"], c["v"]))
    cur.execute("DELETE FROM albums al WHERE NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)")
    return copies


def _give_back(copies):
    from canon import album_titles
    st = {"files": 0, "tracks_settled": 0, "albums": set()}
    for leaving in album_titles.leaving_in_turn(copies):
        album_titles.leave(leaving, st)
    return st["files"]


def _on_cards(cur):
    """{a copy's folder, its title's: the card's title} — of the owned"""
    cur.execute("SELECT av.directory_path, al.title FROM album_variants av JOIN albums al ON al.id = av.album_id ORDER BY 1")
    return {d.rsplit("/", 1)[-1]: title for d, title in cur.fetchall()}


SETS = {    # {how the discs of "Harbour" lie: (their files, whether each has an album of its own)}
    "two folders": (lambda s: [_disc(f"{s}/Harbour", 1, "Harbour (CD1)"), _disc(f"{s}/Harbour", 2, "Harbour (CD2)")], False),
    "one folder": (lambda s: [_disc(s, 1, "Harbour (CD1)", "Harbour") + _disc(s, 2, "Harbour (CD2)", "Harbour", ("One", "Two", "Three"))],
                   False),
    "an album of another title with them": (lambda s: [_disc(f"{s}/Harbour", 1, "Harbour (CD1)"), _disc(f"{s}/Harbour", 2, "Harbour (CD2)"),
                                                       _disc(s, 1, "Night Bus", "bus", ("Seven", "Eight"))], False),
    "two spellings of the artist": (lambda s: [_disc(f"{s}/Harbour", 1, "Harbour (CD1)"),
                                               _disc(f"{s}/Harbour", 2, "Harbour (CD2)", credit=BAND.upper())], False),
    "an album of the group each": (lambda s: [_disc(f"{s}/Harbour", 1, "Harbour (CD1)"), _disc(f"{s}/Harbour", 2, "Harbour (CD2)")], True)}


@pytest.mark.parametrize("how", SETS)
def test_a_set_given_its_title_back_is_not_put_on_another_record_s_card(cur, shelf, how, caplog):
    """It ends under the name its discs share, whatever shape it leaves in:
    where a card has that name the set stays as it is, and it is said. What
    leaves with it goes to its own title. Without the card it is the set's."""
    files, apart = SETS[how]
    _import(*files(shelf))
    copies = _misled(cur, apart)
    taken = _on_cards(cur)
    _card_beside(cur, shelf, "listed")
    listed = next(r for r in _stands(cur) if r[1] == "Harbour")
    with caplog.at_level("INFO", logger="canon.album_titles"):
        _give_back(copies)
    other = {"bus": "Night Bus"} if "bus" in taken else {}
    assert _on_cards(cur) == {**taken, **other}
    assert next(r for r in _stands(cur) if r[1] == "Harbour") == listed
    of_the_set = [c for c in copies if c["title"] != "Night Bus"]
    assert len([m for m in caplog.messages if "stays in the album" in m]) == len(of_the_set)
    cur.execute("DELETE FROM albums WHERE title = 'Harbour'")
    _give_back(of_the_set)
    assert _on_cards(cur) == {**dict.fromkeys(taken, "Harbour"), **other}
    assert _cards(cur)["Harbour"][0] == str(album_uuid("Harbour", BAND))


@pytest.mark.parametrize("how", ["two folders", "one folder"])
def test_a_set_that_is_called_after_its_first_disc_stays_off_that_card_too(cur, shelf, how):
    """It has the title of its copy's tag, so giving it back moves nothing; the
    name its discs share is asked all the same."""
    _import(*SETS[how][0](shelf))
    copies = _misled(cur)
    tag = copies[0]["title"]
    copies = [{**c, "album": str(album_uuid(tag, BAND))} for c in copies]
    cur.execute("UPDATE albums SET id = %s, title = %s, user_rating = 5", (copies[0]["album"], tag))
    _card_beside(cur, shelf, "listed")
    before = _stands(cur)
    _give_back(copies)
    assert _stands(cur) == before
    cur.execute("DELETE FROM albums WHERE title = 'Harbour'")
    _give_back(copies)
    assert set(_on_cards(cur).values()) == {"Harbour"}


def test_a_set_given_its_title_back_is_not_put_on_the_card_of_one_of_its_discs(cur, shelf):
    """The name the discs share is free, and on the way to it the first would
    join another copy of that disc, an album of its own."""
    _import(*SETS["two folders"][0](shelf))
    copies = _misled(cur)
    _import(_disc(f"{shelf}/spare", 1, "Harbour (CD1)", "Harbour one"))
    cur.execute("UPDATE albums SET user_rating = 3 WHERE title = 'Harbour (CD1)'")
    before = _stands(cur)
    assert _on_cards(cur) == {"CD1": "Port", "CD2": "Port", "Harbour one": "Harbour (CD1)"}
    _give_back(copies)
    assert _stands(cur) == before


@pytest.mark.parametrize("tag", ["Harbour Vol. %d", "Harbour (CD%d)"])
def test_two_rips_that_leave_a_wrong_group_each_go_to_their_own_title(cur, shelf, tag):
    """In folders that make them no set each is an album by its own tag: a card
    of the name the two share is in neither's way."""
    _import(_disc(f"{shelf}/a", 1, tag % 1, "one"), _disc(f"{shelf}/b", 1, tag % 2, "two", ("Three", "Four")))
    copies = _misled(cur)
    _card_beside(cur, shelf, "listed")
    _give_back(copies)
    assert _cards(cur) == {**_one_card(tag % 1, "one"), **_one_card(tag % 2, "two")}


def test_a_group_is_asked_once_whether_it_left_or_stays(cur, shelf, monkeypatch):
    """The first that can go is looked for again after each that went: not
    among those that have, nor those whose title's card still stands."""
    from canon import album_titles
    for n in range(12):
        _import(_disc(shelf, 1, f"Harbour {n:02d}", f"rip {n:02d}", (f"Song {n}",)))
    copies = [{**c, "rg": f"group {n:02d}"} for n, c in enumerate(_misled(cur, apart=True))]
    for n in range(4):
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (str(album_uuid(f"Harbour {n:02d}", BAND)), f"Harbour {n:02d}"))
    asked, real = [], album_titles._who_leaves
    monkeypatch.setattr(album_titles, "_who_leaves", lambda albums: asked.append(albums) or real(albums))
    assert _give_back(copies) == 8 and len(asked) == 12
    assert _on_cards(cur) == {f"rip {n:02d}": "Port" if n < 4 else f"Harbour {n:02d}" for n in range(12)}


def test_the_canon_undone_leaves_the_set_whole(cur, shelf):
    """mb_split_editions --revert: the scan-time identity of a disc is its set's."""
    import mb_split_editions
    from tests.test_library_reread_db import _canon_rename
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"), _disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"))
    assert mb_split_editions.revert_editions()["reverted"] == 0
    _canon_rename(cur, _cards(cur)["Harbour"][0], "Port", BAND)
    assert mb_split_editions.revert_editions()["reverted"] == 2
    assert [dirs for _a, dirs in _cards(cur).values()] == [["CD1", "CD2"]]


# ---------------------------------------------------------------------------
# The nodes that have such albums (disc_names_v1)
# ---------------------------------------------------------------------------

@pytest.fixture
def before(monkeypatch):
    """A scan as it was until 2026-12-25: nothing names an album again."""
    m = pytest.MonkeyPatch()
    m.setattr(scanner, "name_by_discs", lambda *a, **k: 0)
    yield m.undo
    m.undo()


def _step(cur):
    import db_migrate
    return db_migrate._name_disc_sets(cur.connection)


def test_the_step_names_what_a_first_scan_would(cur, shelf, before, caplog):
    """... with what names each album, one line an album, and once."""
    _import(_disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"), _disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"),
            _disc(f"{shelf}/Quay", 1, "Quay CD1", songs=("Three",)))
    assert _cards(cur) == {**_one_card("Harbour (CD2)", "CD1", "CD2"), **_one_card("Quay CD1", "CD1")}
    cur.execute("UPDATE albums SET user_rating = 4.5 WHERE title = 'Harbour (CD2)'")
    cur.execute("""WITH s AS (INSERT INTO listening_sessions (origin, title, origin_album_id, ended_at)
                              SELECT 'album', 'An evening', id, now() FROM albums WHERE title = 'Harbour (CD2)' RETURNING *)
                   INSERT INTO session_tracks (session_id, position, track_id, media_file_id, album_id)
                   SELECT s.id, row_number() OVER (ORDER BY f.id), f.track_id, f.id, s.origin_album_id
                     FROM s, media_files f JOIN album_variants av ON av.id = f.album_variant_id
                    WHERE av.album_id = s.origin_album_id AND f.track_number = 1""")
    before()
    with caplog.at_level("INFO", logger="scanner"):
        assert _step(cur) == {"asked": 2, "named": 1}
    said = [r.getMessage() for r in caplog.records if "is called" in r.getMessage()]
    assert said == ["album 'Harbour (CD2)' is called 'Harbour' now, by its discs' tags"]
    named = {**_one_card("Harbour", "CD1", "CD2"), **_one_card("Quay CD1", "CD1")}
    assert _cards(cur) == named
    assert (_kept(cur)["rating"], _kept(cur)["session"], _kept(cur)["slots"]) == (["Harbour"], ["Harbour"], ["Harbour"] * 2)
    assert _step(cur) == {"asked": 2, "named": 0} and _cards(cur) == named


@pytest.mark.parametrize("said", [
    "UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'overlap_verified'",
    "UPDATE albums SET musicbrainz_id = gen_random_uuid(), mb_match_confidence = 'ai'",
    "UPDATE albums SET musicbrainz_id = gen_random_uuid()",
    "UPDATE albums SET mb_match_confidence = 'user'",
    "UPDATE albums SET imported = true",
    "INSERT INTO ai_album_refusals (album_id, mbid) SELECT id, gen_random_uuid() FROM albums",
    "INSERT INTO seed_picks (album_id, tier, rank) SELECT id, 1, 1 FROM albums"])
def test_the_step_leaves_an_album_someone_decided_on(cur, shelf, before, said):
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"), _disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"))
    cur.execute(said)
    before()
    assert _step(cur) == {"asked": 0, "named": 0}
    assert _cards(cur) == _one_card("Harbour (CD1)", "CD1", "CD2")


def test_the_step_leaves_an_album_whose_tags_share_no_name(cur, shelf, before):
    """The first of its discs' titles is another disc's name, no better."""
    for root, tags in (("Harbour", ("Harbour (Deluxe) CD1", "Harbour CD2")), (BAND, ("Disc 1", "Disc 2"))):
        for n in (2, 1):
            _import(_disc(f"{shelf}/{root}", n, tags[n - 1]))
    before()
    called = {**_one_card("Harbour CD2", "CD1", "CD2"), **_one_card("Disc 2", "CD1", "CD2")}
    assert _cards(cur) == called
    assert _step(cur) == {"asked": 2, "named": 0} and _cards(cur) == called


def test_the_step_leaves_a_name_that_is_only_spelled_otherwise(cur, shelf, caplog):
    _import(_disc(f"{shelf}/Harbour", 1, "Harbour: Tides CD1"), _disc(f"{shelf}/Harbour", 2, "Harbour (Tides) CD2"))
    cur.execute("UPDATE albums SET title = 'Harbour: Tides'")
    with caplog.at_level("INFO", logger="scanner"):
        assert _step(cur) == {"asked": 1, "named": 0}
    assert not [m for m in caplog.messages if m.startswith("album ")]   # no name was refused it
    assert _cards(cur) == _one_card("Harbour: Tides", "CD1", "CD2")


def _card_beside(cur, shelf, kind):
    """A card called "Harbour" that is not the set's: as the discography lists
    it (its group, its cover, its places, no file), with no group yet, as
    another node sent it, or the owner's, a plain album of that tag."""
    if kind == "owned":
        return _import(_disc(f"{shelf}/plain", 1, "Harbour", "Harbour", ("Five", "Six")))
    card = _one_card("Harbour")["Harbour"][0]
    cur.execute("""INSERT INTO albums (id, title, musicbrainz_id, mb_match_confidence, cover_url, imported)
                   VALUES (%s, 'Harbour', CASE WHEN %s THEN gen_random_uuid() END,
                           CASE WHEN %s THEN 'phantom'::mb_match_confidence END, 'https://example.org/harbour.jpg', %s)""",
                (card, kind != "no group", kind != "no group", kind == "imported"))
    cur.execute("INSERT INTO album_artists (album_id, artist_id, role) SELECT %s, id, 'primary' FROM artists WHERE name = %s",
                (card, BAND))
    for n in range(1, 11):
        cur.execute("""WITH t AS (INSERT INTO tracks (id, title) VALUES (gen_random_uuid(), %s) RETURNING id)
                       INSERT INTO album_tracks (album_id, track_id, position) SELECT %s, id, %s FROM t""",
                    (f"Listed {n}", card, n))


def _stands(cur):
    """Every card, owned or listed, with what it says and what is on it."""
    cur.execute("""SELECT al.id::text, al.title, al.musicbrainz_id::text, al.mb_match_confidence, al.cover_url, al.imported,
                          al.user_rating::float,
                          (SELECT count(*) FROM album_tracks t WHERE t.album_id = al.id),
                          (SELECT array_agg(f.file_path ORDER BY f.file_path) FROM album_variants av
                             JOIN media_files f ON f.album_variant_id = av.id WHERE av.album_id = al.id)
                     FROM albums al ORDER BY al.id""")
    return [tuple(r) for r in cur.fetchall()]


@pytest.mark.parametrize("kind", ["listed", "no group", "imported", "owned"])
def test_the_step_takes_no_name_a_card_has(cur, shelf, before, caplog, kind):
    """The card may stand for another record, and nothing would part the set
    from it again: the set stays as it is called, and the card as it was."""
    _import(_disc(f"{shelf}/box", 1, "Harbour (CD1)"), _disc(f"{shelf}/box", 2, "Harbour (CD2)"),
            _disc(f"{shelf}/Quay", 1, "Quay (CD1)", songs=("Three",)), _disc(f"{shelf}/Quay", 2, "Quay (CD2)", songs=("Three",)))
    _card_beside(cur, shelf, kind)
    before()
    stood = _stands(cur)
    with caplog.at_level("INFO", logger="scanner"):
        assert _step(cur) == {"asked": 3 if kind == "owned" else 2, "named": 1}
    assert "album 'Harbour (CD1)' stays called so, not 'Harbour': a card has that name" in caplog.messages
    quay = _one_card("Quay (CD1)")["Quay (CD1)"][0], _one_card("Quay")["Quay"][0]
    assert sorted(_stands(cur)) == sorted((quay[1], "Quay", *r[2:]) if r[0] == quay[0] else r for r in stood)
    assert _step(cur)["named"] == 0


def test_the_step_parts_no_album(cur, shelf, before, caplog):
    """A scan makes the copy of a disc alone a card of its own: more than a name."""
    _import(_disc(f"{shelf}/spare", 1, "Harbour (CD1)", "Harbour one"),
            _disc(f"{shelf}/Harbour", 1, "Harbour (CD1)"), _disc(f"{shelf}/Harbour", 2, "Harbour (CD2)"))
    before()
    stood = _stands(cur)
    with caplog.at_level("INFO", logger="scanner"):
        assert _step(cur) == {"asked": 1, "named": 0} and _stands(cur) == stood
    assert "album 'Harbour (CD1)' stays called so, not 'Harbour': its copies would be two albums" in caplog.messages


@pytest.mark.parametrize("cut_at", [None, 1, 2, 3])
def test_a_step_cut_short_gives_the_same_names_at_the_next_start(cur, shelf, before, monkeypatch, cut_at):
    """Two rips of one set would take one name: the first by its id has it. The
    set that would be called as one of them is now does not get the name that
    one leaves, wherever the run was cut."""
    import db_migrate
    import db_pool
    for root, form in (("one", "Harbour (CD%d)"), ("two", "Harbour [Disc %d]"), ("three", "Harbour CD1 Vol. %d"),
                       ("Quay", "Quay (CD%d)"), ("Haven", "Haven (CD%d)")):
        _import(*(_disc(f"{shelf}/{root}", n, form % n, songs=(root,)) for n in (1, 2)))
    before()
    monkeypatch.setattr(db_pool, "ID_BATCH", 1)
    was = _cards(cur)
    assert set(was) == {"Harbour (CD1)", "Harbour [Disc 1]", "Harbour CD1 Vol. 1", "Quay (CD1)", "Haven (CD1)"}
    first, second = sorted(("Harbour (CD1)", "Harbour [Disc 1]"), key=lambda title: was[title][0])
    if cut_at:
        real, calls = scanner.derive_filetag_genres, iter(range(1, 9))

        def cut(*a):
            if next(calls) == cut_at:
                raise KeyboardInterrupt
            return real(*a)
        with monkeypatch.context() as m:
            m.setattr(scanner, "derive_filetag_genres", cut)
            with pytest.raises(KeyboardInterrupt):
                db_migrate._name_disc_sets(cur.connection)
        assert _cards(cur) == was
    assert _step(cur) == {"asked": 5, "named": 3}
    assert _cards(cur) == {
        **_one_card("Harbour", "CD1", "CD2"), second: was[second], "Harbour CD1 Vol. 1": was["Harbour CD1 Vol. 1"],
        **_one_card("Quay", "CD1", "CD2"), **_one_card("Haven", "CD1", "CD2")}
