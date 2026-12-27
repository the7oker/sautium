"""A copy that stands whole at one edition of its album's group takes that
edition's recordings (CANON-WHOLE-1, B-301, 2026-12-26): each file alone was
given the take whose title reads closest, so an album of eleven songs was bound
to three pressings, and a song MusicBrainz prints otherwise to none.

On a real PostgreSQL built from the migrations, on a node with the dump and on
one fed by slices; the names are made up. Skipped without a cluster."""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from mb_fakes import gid  # noqa: E402
from tests.test_canon_takes_db import node  # noqa: E402,F401
from tests.test_copy_removal_db import library  # noqa: E402,F401

BAND, ALBUM = "Oak Assembly", "Tidewater"
SONGS = [("Overture", 181), ("Harbour", 192), ("Night Bus", 243), ("Wheat", 214), ("Tin Roof", 225)]


def _group(node, *editions, title=ALBUM, by=BAND) -> str:  # noqa: F811
    """A release group of editions: {name: [discs]}, a disc a list of (title, seconds, recording)."""
    credit = node.by(by)
    group = node.mb.release_group(gid(f"group {title}"), title, credit)
    for i, discs in enumerate(editions):
        (first, *more) = [[(t, round(sec * 1000), gid(rec)) for t, sec, rec in d] for d in discs]
        rel = node.mb.release(gid(f"{title} {i}"), title, group, credit, first)
        for d, tracks in enumerate(more, 2):
            node.mb.disc(rel, d, None, credit, tracks)
    return gid(f"group {title}")


def _edition(key: str, songs=SONGS, by: float = 0, **printed) -> list:
    """The songs as an edition has them, `by` seconds longer, some titled otherwise."""
    return [(printed.get(t.replace(" ", ""), t), sec + by, f"{key}/{t}") for t, sec in songs]


def _bound(node, tag=ALBUM) -> list:  # noqa: F811
    """The edition each file's recording is of, in the tracklist's order."""
    node.cur.execute("SELECT f.recording_mbid::text AS rec FROM media_files f JOIN album_variants av ON "
                     "av.id = f.album_variant_id WHERE av.raw_title = %s ORDER BY f.file_path", (tag,))
    names = {gid(f"{key}/{t}"): key for key in ("cd", "lp", "tape", "inst") for t, _s in SONGS}
    return [names.get(r["rec"], r["rec"]) for r in node.cur.fetchall()]


def _due(node) -> list:  # noqa: F811
    node.cur.execute("SELECT DISTINCT ar.name FROM artists ar JOIN track_artists ta ON ta.artist_id = ar.id "
                     "JOIN media_files f ON f.track_id = ta.track_id WHERE ar.last_mb_sync IS NULL ORDER BY 1")
    return [r["name"] for r in node.cur.fetchall()]


def _state(node) -> list:  # noqa: F811
    """Every file's recording and track, every binding and its row's own version."""
    node.cur.execute("SELECT id, recording_mbid::text, track_id::text FROM media_files ORDER BY id")
    files = [tuple(r.values()) for r in node.cur.fetchall()]
    node.cur.execute("SELECT recording_mbid::text, track_id::text, xmin::text FROM track_mbids ORDER BY 1")
    return files + [tuple(r.values()) for r in node.cur.fetchall()]


def _said(node) -> set:  # noqa: F811
    """The recordings the rule itself gives, whatever the matcher found."""
    from canon import whole_copies
    node.cur.execute("SELECT id FROM album_variants")
    return {r["recording"] for r in whole_copies.standing(node.cur, [r["id"] for r in node.cur.fetchall()])}


def test_every_file_is_of_the_edition_the_copy_stands_whole_at(node):  # noqa: F811
    """The CD prints two of the songs otherwise, one of them in other words
    altogether; the LP prints them as the files do, a second longer. Red
    before: Night Bus was the LP's and Wheat nobody's or the LP's."""
    _group(node, [_edition("cd", NightBus="Night Bus (seven inch take)", Wheat="Pšenice")], [_edition("lp", by=1.4)])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["cd"] * 5
    assert node.holders()[("Pšenice", ALBUM)] == ("Wheat", BAND)
    before = _state(node)
    node.whole_pass()
    assert _state(node) == before       # not a row written again: a seal on a binding stays


def test_two_copies_of_one_album_are_each_of_its_own_edition(node):  # noqa: F811
    """One track, two files, two recordings: the pick was the track's, one for
    both. The copy that stands nowhere whole keeps the pick."""
    _group(node, [_edition("cd")], [_edition("lp", by=5)])
    node.bring(BAND, ALBUM, SONGS)
    node.bring(BAND, f"{ALBUM} (LP)", [(t, s + 5.1) for t, s in SONGS], folder="lp")
    node.canon()
    assert (_bound(node), _bound(node, f"{ALBUM} (LP)")) == (["cd"] * 5, ["lp"] * 5)
    before = _state(node)
    node.whole_pass()
    assert _state(node) == before


@pytest.mark.parametrize("songs", (
    [(t, s + (2.4 if t == "Tin Roof" else 0)) for t, s in SONGS], SONGS[:2], SONGS[:4], SONGS + [("Low Water", 130)],
), ids=("one length off", "two files", "a song short", "a song over"))
def test_a_copy_that_is_no_edition_whole_keeps_the_picks(node, songs):  # noqa: F811
    """Wheat, printed in other words, is a recording only an edition gives."""
    _group(node, [_edition("cd", Wheat="Pšenice")])
    node.bring(BAND, ALBUM, songs)
    node.canon()
    assert _bound(node)[:2] == ["cd"] * 2
    if len(songs) > 3:
        assert _bound(node)[3] is None


def test_what_two_editions_answer_differently_is_the_matchers(node):  # noqa: F811
    """Two editions of one length and one spelling, Night Bus another
    recording on the second: the copy is either. What both say it takes
    (Wheat), what they part on is what it was."""
    tape = [(t, s, f"tape/{t[:5]}" if t == "Night Bus" else rec) for t, s, rec in _edition("cd", Wheat="Pšenice")]
    _group(node, [_edition("cd", Wheat="Pšenice")], [tape])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    got = _bound(node)
    assert (got[:2], got[3:]) == (["cd"] * 2, ["cd"] * 2) and got[2] in ("cd", gid("tape/Night"))
    assert _said(node) == {gid(f"cd/{t}") for t, _s in SONGS if t != "Night Bus"}
    before = _state(node)
    node.whole_pass()
    assert _state(node) == before


def test_of_two_editions_alike_the_one_most_releases_carry(node):  # noqa: F811
    """The clean edition is as long as the explicit one and prints the same
    titles. Song by song the matcher made the copy of both, which is no
    edition; two releases to one carry the explicit recordings."""
    _group(node, [_edition("lp")], [_edition("cd")], [_edition("cd")])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["cd"] * 5
    before = _state(node)
    node.whole_pass()
    assert _state(node) == before


def test_the_edition_that_prints_the_copys_titles_of_two_as_long(node):  # noqa: F811
    _group(node, [_edition("cd", Harbour="Harbor", TinRoof="Roof of Tin")], [_edition("lp", by=.01)])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["lp"] * 5


@pytest.mark.parametrize("off, of", ((.5, "cd"), (.09, "lp")), ids=("none is exact", "the nearest is"))
def test_the_nearest_edition_is_the_copys_only_where_it_is_exactly_near(node, off, of):  # noqa: F811
    """"Purple Rain" (READ-CANON-WHOLE-1, finding 3): half a second a file off
    the album every shop sold, a third off its Dolby Atmos mix."""
    _group(node, [_edition("cd", by=.5)], [_edition("cd", by=.5)], [_edition("lp", by=.35 if off == .5 else off)])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == [of] * 5


def test_a_clean_rip_beside_an_explicit_edition_almost_as_long_is_clean(node):  # noqa: F811
    """Two releases to one carry the others, a tenth of a second a file longer."""
    _group(node, [_edition("lp")], [_edition("cd", by=.08)], [_edition("cd", by=.08)])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["lp"] * 5


def test_two_files_whose_tags_are_traded_are_not_said_to_be_the_other_song(node):  # noqa: F811
    """The third file is named as the edition's fourth song and the fourth as
    its third: its place and length say one thing, its tag another."""
    _group(node, [_edition("cd")])
    node.bring(BAND, ALBUM, [("Wheat" if t == "Night Bus" else "Night Bus" if t == "Wheat" else t, s) for t, s in SONGS])
    node.canon()
    assert _said(node) == {gid(f"cd/{t}") for t in ("Overture", "Harbour", "Tin Roof")}


@pytest.mark.parametrize("word, key", (("Instrumental", "inst"), (None, "cd")))
def test_the_songs_without_their_voice_are_the_second_disc(node, word, key):  # noqa: F811
    """The set's second disc is the first without its voice, second for
    second. A rip of it on its own, numbered as a first disc, is told by its
    titles alone."""
    _group(node, [_edition("cd"), [(f"{t} (instrumental)", s, f"inst/{t}") for t, s in SONGS]])
    tag = ALBUM if not word else f"{ALBUM} (Instrumentals)"
    node.bring(BAND, tag, [(f"{t} ({word})" if word else t, s) for t, s in SONGS])
    node.canon()
    if word:        # the album's name tells the matcher nothing: the group is given, as a person gives it
        node.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'user'", (gid(f"group {ALBUM}"),))
        node.whole_pass()
    assert _bound(node, tag) == [key] * 5
    assert _said(node) == {gid(f"{key}/{t}") for t, _s in SONGS}


def test_a_take_without_its_voice_on_a_whole_copy_is_not_the_song(node):  # noqa: F811
    """As long as the song it stands for: of another version the edition says nothing."""
    _group(node, [_edition("cd", Wheat="Pšenice")])
    node.bring(BAND, ALBUM, [(f"{t} (Instrumental)" if t == "Night Bus" else t, s) for t, s in SONGS])
    node.canon()
    assert _bound(node) == ["cd", "cd", None, "cd", "cd"]


def test_two_songs_are_no_edition_by_their_lengths(node):  # noqa: F811
    """Any two songs are, within two seconds, as long as some single's: the second is another song."""
    group = _group(node, [_edition("cd", SONGS[:2], by=1, Harbour="Low Ebb")])
    node.bring(BAND, ALBUM, SONGS[:2])
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'user'", (group,))
    node.canon()
    assert _bound(node)[1] is None


def test_a_second_disc_as_long_as_the_first_is_the_second(node):  # noqa: F811
    """The set's first disc in mono, a shade nearer in length: the files' own number says which."""
    _group(node, [_edition("cd"), _edition("tape", by=.3)])
    node.bring(BAND, ALBUM, [(t, s + .09) for t, s in SONGS])
    node.cur.execute("UPDATE media_files SET disc_number = 2")
    node.canon()
    assert _bound(node) == ["tape"] * 5


def test_a_bootleg_is_no_edition_of_the_album(node):  # noqa: F811
    """Two of them to the one release the shops sold; nor is a pseudo-release."""
    group, credit = _group(node, [_edition("cd", Wheat="Pšenice")]), node.by(BAND)
    node.cur.execute("SELECT id FROM mb_release_group WHERE gid = %s", (group,))
    group = node.cur.fetchone()["id"]
    for i, status in enumerate((3, 3, 4)):
        node.mb.release(gid(f"boot {i}"), ALBUM, group, credit, [(t, s * 1000, gid(f"tape/{t}")) for t, s in SONGS], status=status)
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["cd"] * 5


def test_a_data_track_is_no_song_the_copy_lacks(node):  # noqa: F811
    """A CD with a film on it: its rip has the songs."""
    _group(node, [_edition("cd", Wheat="Pšenice") + [("Making Of", 400, "cd/film")]])
    node.cur.execute("UPDATE mb_track SET is_data_track = TRUE WHERE name = 'Making Of'")
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["cd"] * 5


@pytest.mark.parametrize("tier, key", (("ai", None), ("user", "cd")))
def test_a_group_the_ai_canon_gave_answers_for_no_recording(node, tier, key):  # noqa: F811
    """A binding travels to other nodes; that group is a guess, a person's word is none."""
    group = _group(node, [_edition("cd", **{t.replace(" ", ""): f"Skladba {i}" for i, (t, _s) in enumerate(SONGS)})])
    # (as long, so the positions tell nothing)
    _group(node, [[(f"Part {i}", s, f"tape/{t}") for i, (t, s) in enumerate(SONGS)]], title="Parts")
    node.bring(BAND, "Tide Demo", SONGS)
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = %s", (group, tier))
    for run in (node.canon, node.whole_pass):
        run()
        assert _bound(node, "Tide Demo") == [key] * 5


def test_a_copy_the_positional_pass_bound_keeps_its_release(node):  # noqa: F811
    """Its places chose the release (canon.positional), though two others carry the CD's recordings."""
    _group(node, [_edition("lp")], [_edition("cd")], [_edition("cd")])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    assert _bound(node) == ["cd"] * 5
    node.cur.execute("UPDATE media_files f SET recording_mbid = r.gid FROM mb_track t JOIN mb_medium m ON m.id = t.medium "
                     "JOIN mb_release l ON l.id = m.release JOIN mb_recording r ON r.id = t.recording "
                     "WHERE l.gid = %s AND t.position = f.track_number", (gid(f"{ALBUM} 0"),))
    node.cur.execute("UPDATE album_variants SET positional_bound = TRUE, release_mbid = %s", (gid(f"{ALBUM} 0"),))
    node.whole_pass()
    assert _bound(node) == ["lp"] * 5


def test_a_recording_no_file_has_any_more_is_not_the_songs(node):  # noqa: F811
    """What the settle takes a file from goes from its track too: its listeners and its guests were read by it."""
    from canon import whole_copies
    _group(node, [_edition("cd")], [_edition("lp", by=1.4)])
    node.bring(BAND, ALBUM, SONGS)
    node.canon()
    bindings = "SELECT recording_mbid::text AS rec FROM track_mbids ORDER BY 1"
    node.cur.execute(bindings)
    was = [r["rec"] for r in node.cur.fetchall()]
    node.cur.execute("UPDATE media_files SET recording_mbid = %s WHERE track_number = 3", (gid("lp/Night Bus"),))
    node.cur.execute("UPDATE track_mbids SET recording_mbid = %s WHERE recording_mbid = %s",
                     (gid("lp/Night Bus"), gid("cd/Night Bus")))
    node.cur.execute("SELECT id FROM album_variants")
    whole_copies.settle([r["id"] for r in node.cur.fetchall()])
    node.cur.execute(bindings)
    assert [r["rec"] for r in node.cur.fetchall()] == was == sorted(gid(f"cd/{t}") for t, _s in SONGS)


DAWN = [("Dawn", 131), ("Dawn again", 148)]       # the other disc of a set
TEN = SONGS + [(f"Reef {i}", 160 + 13 * i) for i in range(5)]


def test_a_group_whose_songs_the_edition_tells_may_name_the_album(node):  # noqa: F811
    """The set's second disc, numbered as a first and tagged by another name:
    three of its ten songs are printed in other words, and by the titles alone
    seven tenths of it were the group's, too few to name it."""
    group = _group(node, [_edition("tape", DAWN), _edition("cd", TEN, Harbour="Přístav", Wheat="Pšenice", TinRoof="Plech")])
    node.bring(BAND, "The Shore Sessions", TEN)
    node.canon()
    node.cur.execute("SELECT DISTINCT musicbrainz_id::text AS grp, mb_match_confidence::text AS how FROM albums")
    assert [tuple(r.values()) for r in node.cur.fetchall()] == [(group, "overlap_verified")]
    assert _bound(node, "The Shore Sessions")[:5] == ["cd"] * 5


def test_a_group_that_may_not_name_an_album_answers_for_none_of_its_files(node):  # noqa: F811
    """One folder of it is the set's second disc, the other three songs that are on no record MusicBrainz knows."""
    if node.fake:
        pytest.skip("a slice never says which releases of a group it lacks: no group is refused by it")
    _group(node, [_edition("tape", DAWN), _edition("cd", TEN, Wheat="Pšenice")])
    node.bring(BAND, "The Shore Sessions", TEN, folder="a")
    node.bring(BAND, "The Shore Sessions", [(f"Shoal {i}", 150 + 11 * i) for i in range(3)], folder="b")
    node.canon()
    node.cur.execute("SELECT DISTINCT musicbrainz_id::text AS grp FROM albums")
    assert [r["grp"] for r in node.cur.fetchall()] == [None]
    assert _bound(node, "The Shore Sessions")[:5] == ["cd", "cd", "cd", None, "cd"]


def test_a_compilation_of_a_known_group_is_bound_song_by_song(node):  # noqa: F811
    """No plan of any one artist's holds another's album: each singer has a
    record of his own, so the track layer never asked for his song here."""
    from canon import content
    singers = [f"Singer {n}" for n in "ABC"]
    credits = [node.by(s) for s in singers]
    rel_group = node.mb.release_group(gid("group hits"), "Harbour Hits", node.by(BAND))
    node.mb.release(gid("hits"), "Harbour Hits", rel_group, node.by(BAND),
                    [(f"Song {i}", 200000 + 7000 * i, gid(f"hits/{i}"), c) for i, c in enumerate(credits)])
    for i, s in enumerate(singers):
        _group(node, [[(f"Own {i}{n}", 150 + 9 * n, f"own/{i}{n}") for n in range(3)]], title=f"Own {i}", by=s)
        node.bring(s, f"Own {i}", [(f"Own {i}{n}", 150 + 9 * n) for n in range(3)])
    node.bring("Various Artists", "Harbour Hits", [(f"Song {i} [radio]", 200 + 7 * i, s) for i, s in enumerate(singers)],
               album_artist="Various Artists")
    node.canon()
    node.cur.execute("UPDATE albums a SET musicbrainz_id = %s, mb_match_confidence = 'user' FROM album_variants av "
                     "WHERE av.album_id = a.id AND av.raw_title = 'Harbour Hits'", (gid("group hits"),))
    assert _due(node) == []
    node.cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE name = 'Singer A'")
    content.canonicalize_pending()
    assert _bound(node, "Harbour Hits") == [gid(f"hits/{i}") for i in range(3)]
    # the settle wrote them, behind the editions and the deal of the cards
    # that read them: whose they are is due once more, and nobody after it
    assert _due(node) == singers
    node.canon()
    assert _due(node) == []
    before = _state(node)
    for s in reversed(singers):
        node.cur.execute("UPDATE artists SET last_mb_sync = NULL WHERE name = %s", (s,))
        node.canon()
    assert _state(node) == before


def test_so_it_is_for_singers_who_have_no_other_song_here(node):  # noqa: F811
    """The track layer's: each singer's songs are on a single of his too, under
    their very titles, and the compilation prints them otherwise. The first
    one asked binds the whole copy, and the others hear of it."""
    from canon import content
    singers = [f"Singer {n}" for n in "ABC"]
    credits = [node.by(s) for s in singers]
    songs = [(f"Song {i}", 200 + 7 * i, i % 3) for i in range(6)]
    node.mb.release(gid("hits"), "Harbour Hits", node.mb.release_group(gid("group hits"), "Harbour Hits", node.by(BAND)), node.by(BAND),
                    [(f"Píseň {i}", sec * 1000, gid(f"hits/{i}"), credits[k]) for i, (_t, sec, k) in enumerate(songs)])
    for k, s in enumerate(singers):
        _group(node, [[(t, sec, f"own/{t}") for t, sec, of in songs if of == k]], title=f"Single {k}", by=s)
    node.bring("Various Artists", "Harbour Hits", [(t, sec, singers[k]) for t, sec, k in songs], album_artist="Various Artists")
    node.canon()
    assert _bound(node, "Harbour Hits") == [gid(f"own/{t}") for t, *_x in songs]
    node.cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'user'", (gid("group hits"),))
    node.cur.execute("UPDATE artists SET last_mb_sync = CASE WHEN name <> 'Singer A' THEN now() END")
    content.canonicalize_pending()
    its = [gid(f"hits/{i}") for i in range(6)]
    assert _bound(node, "Harbour Hits") == its and _due(node) == singers
    for _again in range(2):
        node.canon()
        assert _bound(node, "Harbour Hits") == its
    assert _due(node) == []


def test_the_step_wakes_whom_the_rule_answers_otherwise_and_nobody_twice(node):  # noqa: F811
    from canon import whole_copies
    _group(node, [_edition("cd", Wheat="Pšenice")])
    node.bring(BAND, ALBUM, SONGS)
    _group(node, [_edition("tape", [(t + " II", s) for t, s in SONGS])], title="Second", by="Kestrel")
    node.bring("Kestrel", "Second", [(t + " II", s) for t, s in SONGS])
    node.canon()
    assert whole_copies.wake() == {"copies": 0, "artists": 0}
    node.cur.execute("UPDATE media_files SET recording_mbid = NULL WHERE raw_track_name = 'Wheat'")
    node.cur.execute("DELETE FROM track_mbids WHERE recording_mbid = %s", (gid("cd/Wheat"),))
    assert whole_copies.wake() == {"copies": 1, "artists": 1}
    node.cur.execute("SELECT name FROM artists WHERE last_mb_sync IS NULL AND name IN (%s, 'Kestrel')", (BAND,))
    assert [r["name"] for r in node.cur.fetchall()] == [BAND]
    node.canon()
    assert _bound(node) == ["cd"] * 5
    assert whole_copies.wake() == {"copies": 0, "artists": 0}
