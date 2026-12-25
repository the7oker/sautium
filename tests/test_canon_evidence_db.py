"""What evidence binds an owned artist, album and file to MusicBrainz, and
what does not (CANON-MEND-1, 2026-12-24): a name that says nobody, a lone hit
of a merely alike title, another remixer's cut, a pair parted by names alone,
a tag in decomposed letters, a group asked for by the name the canon itself
wrote.

On a real PostgreSQL built from the migrations, MusicBrainz's rows made up
(mb_fakes.Slice); skipped without a cluster."""

import sys
import unicodedata
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

from mb_fakes import Library, Slice, dump_fed, gid, mbid, record  # noqa: E402
from tests.test_copy_removal_db import library  # noqa: E402,F401

UNKNOWN = "125ec42a-7229-4250-afc5-e057484327fe"
ANONYMOUS = "f731ccc4-e22a-43af-a747-64213329e088"
TRADITIONAL = "9be7f096-97ec-4615-8957-8d40b5dcbc41"


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    yield from dump_fed(scratch_dsn, monkeypatch)


def links(cur) -> dict:
    """{artist's name: {his MBID: its tier}}"""
    cur.execute("SELECT ar.name, am.mbid::text, am.confidence::text FROM artist_mbids am "
                "JOIN artists ar ON ar.id = am.artist_id")
    out: dict = {}
    for name, m, tier in cur.fetchall():
        out.setdefault(name, {})[m] = tier
    return out


def files(cur) -> dict:
    """{owned file's title: its recording's name in MusicBrainz, or None}"""
    cur.execute("SELECT t.title, r.name FROM media_files f JOIN tracks t ON t.id = f.track_id "
                "LEFT JOIN mb_recording r ON r.gid = f.recording_mbid")
    return dict(cur.fetchall())


def _canon(passes: int = 1, take_arriving: bool = True) -> None:
    """The import's canon and its residue, as canon.post_import runs them."""
    from canon import content
    for _ in range(passes):
        content.canonicalize_pending(take_arriving=take_arriving)
        content.distill_album_residue(dry_run=False, take_arriving=take_arriving)


# -- L1: music nobody named ----------------------------------------------------

TAPES = [[(f"Track {n}", 100 + 37 * ((n * 5 + d * 7) % 9)) for n in range(1, 13)] for d in range(3)]
UNTAGGED = [(f"Track {n}", 171.3 + 11.7 * n) for n in range(1, 11)]


@pytest.mark.parametrize("name", ("Unknown Artist", "unknown", "No Artist", "Unbekannter Interpret"))
def test_a_disc_ripped_without_tags_stays_as_it_was_ripped(node, name):
    """MusicBrainz keeps strangers' tapes under "[unknown]", whose aliases
    are what a ripper writes with no network: the disc took a tape's
    recordings, its group, its title and the artist's name, stated sure."""
    with node.cursor() as cur:
        s = Slice(cur)
        u = s.artist(UNKNOWN, "[unknown]", aliases=("Unknown Artist", "Unknown", "No Artist", "Unbekannter Interpret"))
        for d, tape in enumerate(TAPES):
            record(s, s.credit((u, "[unknown]")), f"Tape {d}", tape)
        Library(cur, name).album("Unknown Album", UNTAGGED)
        _canon(2)
        assert links(cur) == {}
        assert files(cur) == {t: None for t, _s in UNTAGGED}
        cur.execute("SELECT ar.name, al.title, al.musicbrainz_id FROM album_artists aa "
                    "JOIN artists ar ON ar.id = aa.artist_id JOIN albums al ON al.id = aa.album_id")
        assert cur.fetchall() == [(name, "Unknown Album", None)]


def test_an_untagged_disc_is_no_record_of_an_artist_really_called_unknown_artist(node):
    """MusicBrainz has such artists, with a "Track 1" to "Track 12" of their
    own: titles anybody's untagged disc verifies by, no length asked."""
    with node.cursor() as cur:
        s = Slice(cur)
        a = s.artist(mbid(), "Unknown Artist")
        record(s, s.credit((a, "Unknown Artist")), "Untitled", TAPES[0])
        Library(cur, "Unknown Artist").album("Unknown Album", UNTAGGED)
        _canon()
        assert links(cur) == {} and not any(files(cur).values())


def test_an_album_under_a_special_artist_a_name_gave_is_no_residue_of_his(node):
    """A node that already holds the link (the phantom canon's, a name's):
    his 227,573 recordings are no evidence for the residue's lengths either."""
    with node.cursor() as cur:
        s = Slice(cur)
        u = s.artist(UNKNOWN, "[unknown]", aliases=("Unknown Artist",))
        record(s, s.credit((u, "[unknown]")), "Unknown Album", UNTAGGED)
        lib = Library(cur, "Unknown Artist")
        lib.album("Unknown Album", UNTAGGED)
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, 'phantom')",
                    (UNKNOWN, lib.id))
        _canon()
        cur.execute("SELECT musicbrainz_id FROM albums")
        assert cur.fetchall() == [(None,)]


@pytest.mark.parametrize("others", (0, 1))
@pytest.mark.parametrize("name, special", (("Anonymous", ANONYMOUS), ("Traditional", TRADITIONAL)))
def test_a_name_a_special_artist_bears_too_binds_nobody_by_itself(node, name, special, others):
    """By name alone neither the special one nor, for being the only other
    bearer, a stranger."""
    with node.cursor() as cur:
        s = Slice(cur)
        s.artist(special, f"[{name.lower()}]", aliases=(name,))
        for _ in range(others):
            s.artist(mbid(), name)
        Library(cur, name).album("Songs", [("Greensleeves", 200)])
        _canon()
        assert links(cur) == {}


def test_a_band_whose_name_is_a_special_artists_alias_is_bound_by_its_music(node):
    with node.cursor() as cur:
        s = Slice(cur)
        s.artist(UNKNOWN, "[unknown]", aliases=("Chorus",))
        band = mbid()
        songs = [("Harbour", 201), ("Night Bus", 187), ("Wheat", 244)]
        record(s, s.credit((s.artist(band, "Chorus"), "Chorus")), "First", songs)
        Library(cur, "Chorus").album("First", songs)
        _canon()
        assert links(cur) == {"Chorus": {band: "overlap_verified"}} and all(files(cur).values())


# -- L7: tags in decomposed letters ---------------------------------------------

NATIVE = {"Korean": ("김광석", "다시 부르기", ["사랑했지만", "거리에서", "그날들", "기다려줘", "나의 노래"]),
          "Vietnamese": ("Trịnh Công Sơn", "Sơn Ca", ["Diễm xưa", "Biển nhớ", "Hạ trắng", "Cát bụi", "Một cõi đi về"]),
          "Ukrainian": ("Їхній Гурт", "Її пісні", ["Їжак", "Йорж", "Відчуття", "Її", "Гай"]),
          "Czech": ("Dvořák Trio", "Večer", ["Růže", "Něžná", "Příběh", "Štěstí", "Důvěra"])}


@pytest.mark.parametrize("form", ("NFC", "NFD"))
@pytest.mark.parametrize("language", list(NATIVE))
def test_a_tag_binds_alike_composed_and_decomposed(node, language, form):
    """Four of five files, out of order: the positions alone bind nothing,
    the titles do — whatever form a Mac left them in."""
    artist, album, titles = NATIVE[language]

    def tag(t: str) -> str:
        return unicodedata.normalize(form, t)

    songs = [(t, 190 + 23.0 * i) for i, t in enumerate(titles)]
    with node.cursor() as cur:
        s = Slice(cur)
        who = mbid()
        group = record(s, s.credit((s.artist(who, artist), artist)), album, songs)
        Library(cur, tag(artist)).album(tag(album), [(tag(t), sec) for t, sec in (songs[3], songs[0], songs[4], songs[1])])
        _canon()
        assert set(links(cur).popitem()[1]) == {who}
        assert files(cur) == {t: unicodedata.normalize("NFC", t) for t in files(cur)}
        cur.execute("SELECT DISTINCT musicbrainz_id::text FROM albums")
        assert cur.fetchall() == [(group,)]


# -- L5: a lone hit of an alike title, and another remixer's cut -----------------

def _single(node, mine: str, theirs: str, owned: tuple, song: tuple, more=()) -> tuple:
    """`owned`, a one-track album of `mine`; MusicBrainz has an artist
    `theirs` with `song` among others, and (name, songs) of `more`. Returns
    the MBIDs, `theirs` first."""
    with node.cursor() as cur:
        s = Slice(cur)
        ids = []
        for who, songs in [(theirs, [("Stone", 150), song, ("Winter", 301)]), *more]:
            ids.append(mbid())
            record(s, s.credit((s.artist(ids[-1], who), who)), f"Record of {len(ids)}", songs)
        Library(cur, mine).album(owned[0], [owned])
        _canon()
    return ids


@pytest.mark.parametrize("mine, theirs", (("Kestrelle", "Kestrel"), ("Marko Petrenko", "Mark Petrenko")))
def test_the_nearest_name_is_not_the_artist_on_one_alike_title(node, mine, theirs):
    """MusicBrainz has no artist of the name, and one of a like name has
    "Angels" of 206 s: the artist of a 200 s "Angel" took his MBID, sure."""
    _single(node, mine, theirs, ("Angel", 200), ("Angels", 206))
    with node.cursor() as cur:
        assert links(cur) == {} and files(cur) == {"Angel": None}


def test_one_alike_title_is_no_word_for_one_of_two_namesakes(node):
    _single(node, "Nova", "Nova", ("Angel", 200), ("Angels", 206), more=[("Nova", [("Hollow", 111)])])
    with node.cursor() as cur:
        assert links(cur) == {} and files(cur) == {"Angel": None}


def test_an_alike_title_stands_for_the_one_artist_of_the_name(node):
    who, = _single(node, "Nova", "Nova", ("Angel", 200), ("Angels", 206))
    with node.cursor() as cur:
        assert links(cur) == {"Nova": {who: "overlap_verified"}} and files(cur) == {"Angel": "Angels"}


def test_an_exact_title_stands_for_a_namesake(node):
    who, _other = _single(node, "Nova", "Nova", ("Angel", 200), ("Angel", 206), more=[("Nova", [("Hollow", 111)])])
    with node.cursor() as cur:
        assert links(cur) == {"Nova": {who: "overlap_verified"}}


@pytest.mark.parametrize("whose", ("his own", "the namesake's"))
def test_an_artist_known_by_an_album_takes_an_alike_single_of_his_own_alone(node, whose):
    """One of two of the name is the artist by a whole album: a single alike
    to a song of his is his, one alike to the namesake's no longer gives him
    the namesake's MBID beside his own."""
    with node.cursor() as cur:
        s = Slice(cur)
        his, namesake = mbid(), mbid()
        first = [("Harbour", 201), ("Night Bus", 187), ("Wheat", 244)]
        record(s, s.credit((s.artist(his, "Nova"), "Nova")), "First",
               first + ([("Angels", 206)] if whose == "his own" else []))
        record(s, s.credit((s.artist(namesake, "Nova"), "Nova")), "Elsewhere",
               [("Hollow", 111), ("Angels", 206), ("Winter", 301)] if whose != "his own" else [("Hollow", 111)])
        lib = Library(cur, "Nova")
        lib.album("First", first)
        lib.album("Angel", [("Angel", 200)])
        _canon()
        assert links(cur) == {"Nova": {his: "overlap_verified"}}
        assert files(cur)["Angel"] == ("Angels" if whose == "his own" else None)


@pytest.mark.parametrize("mine, theirs, apart, bound", (
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (Otto Remix)", 7, False),
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (Otto Remix)", 1, True),
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (Otto Remix)", None, False),
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (Sol Remix)", 7, True),
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (Mira Sol dub)", 7, True),
    ("Signal in the Rain (Mira Sol Remix)", "Signal in the Rain (remix)", 7, True),
    ("Signal in the Rain (12\" Mix)", "Signal in the Rain (Radio Edit)", 7, False)))
@pytest.mark.parametrize("held", ("an album", "a compilation"))
def test_one_remix_does_not_pass_for_another(node, held, mine, theirs, apart, bound):
    """Of the album's three songs the third is a remix MusicBrainz has only
    another of; or the artist owns no album, and the track layer asks."""
    with node.cursor() as cur:
        s = Slice(cur)
        songs = [("Harbour", 201), ("Night Bus", 187)]
        record(s, s.credit((s.artist(mbid(), "Nova"), "Nova")), "First",
               [*songs, (theirs, None if apart is None else 330 + apart)])
        lib = Library(cur, "Nova")
        lib.album("First", [*songs, (mine, 330)])
        if held == "a compilation":
            other = Library(cur, "Somebody Else")
            cur.execute("UPDATE album_artists SET artist_id = %s", (other.id,))
        _canon()
        assert files(cur) == {"Harbour": "Harbour", "Night Bus": "Night Bus", mine: theirs if bound else None}


# -- L6: a pair parted by its names alone ------------------------------------------

@pytest.mark.parametrize("name", ("Marmalade & Toast", "Marmalade and Toast", "Marmalade / Toast"))
def test_a_pair_parted_by_names_alone_is_no_word_of_sound(node, name):
    """A duo of its own, which MusicBrainz does not have, beside an artist
    of each part's name: both took the MBIDs `overlap_verified`."""
    with node.cursor() as cur:
        s = Slice(cur)
        ids = {n: mbid() for n in ("Marmalade", "Toast")}
        for n, m in ids.items():
            s.artist(m, n)
        Library(cur, name).album("Kitchen Tapes", [("Oven", 201), ("Butter", 187), ("Crumbs", 244)])
        _canon(2)
        assert links(cur) == {n: {m: "name_exact"} for n, m in ids.items()}


def test_a_pair_its_recordings_credit_is_heard(node):
    with node.cursor() as cur:
        s = Slice(cur)
        ids = {n: mbid() for n in ("Marmalade", "Toast")}
        songs = [("Oven", 201), ("Butter", 187), ("Crumbs", 244)]
        record(s, s.credit(*[(s.artist(m, n), n) for n, m in ids.items()]), "Kitchen Tapes", songs)
        Library(cur, "Marmalade & Toast").album("Kitchen Tapes", songs)
        _canon(2)
        assert links(cur) == {n: {m: "overlap_verified"} for n, m in ids.items()}


def test_a_name_takes_no_mbid_from_an_artist_who_owns_files(node):
    """"Marmalade" is another row's by its own album; the pair's part of the
    name does not take it over."""
    with node.cursor() as cur:
        s = Slice(cur)
        his, toast = mbid(), mbid()
        songs = [("Spread", 210), ("Orange", 190), ("Peel", 260)]
        record(s, s.credit((s.artist(his, "Marmalade", aliases=("The Marmalade",)), "Marmalade")), "Jars", songs)
        s.artist(toast, "Toast")
        Library(cur, "Marmalade").album("Jars", songs)
        cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) "
                    "SELECT %s, id, 'overlap_verified' FROM artists", (his,))
        Library(cur, "The Marmalade & Toast").album("Kitchen Tapes", [("Oven", 201), ("Butter", 187)])
        _canon(2)
        assert links(cur) == {"Marmalade": {his: "overlap_verified"}, "Toast": {toast: "name_exact"}}


# -- M1: an album held in part, and the name the canon itself wrote -----------------

SONGS = ["Overture", "Harbour", "Night Bus", "Wheat", "Tin Roof", "Nadia", "Salt", "Kingfisher", "Last Bus", "Low Water"]
STUDIO = [(t, 180 + 11 * i) for i, t in enumerate(SONGS)]
LIVE = [(t, sec + 24 + 3 * i) for i, (t, sec) in enumerate(STUDIO[:8])]


def _tidewater(cur) -> dict:
    """The studio album of ten songs and the live album of eight of them."""
    s = Slice(cur)
    c = s.credit((s.artist(gid("oak"), "Oak Assembly"), "Oak Assembly"))
    return {record(s, c, name, songs): name for name, songs in (("Tidewater", STUDIO), ("Tidewater Live", LIVE))}


def _bring(numbers, album: str = "Tidewater", songs=STUDIO) -> None:
    """The album's files `numbers` as a scan reads them, no total declared."""
    import scanner
    from config import settings
    root = f"{settings.music_library_path}/Oak Assembly/{album}"
    scanner.import_metadata([(root, {
        "file_path": f"{root}/{n:02d}.flac", "title": songs[n - 1][0], "artist": "Oak Assembly",
        "album_artist": "Oak Assembly", "album": album, "year": 2004, "track_number": n, "disc_number": 1,
        "track_total": None, "disc_total": None, "duration_seconds": songs[n - 1][1], "file_format": "FLAC",
        "is_lossless": True, "sample_rate": 44100, "bit_depth": 16}) for n in numbers],
        sink=scanner.LOCAL_FILES, stats={})


def _shown(cur, groups: dict) -> list:
    """The owned albums: (title, its group's name, files, recordings of the
    studio album among theirs)."""
    cur.execute("""SELECT al.title, al.musicbrainz_id::text, count(*),
                          count(*) FILTER (WHERE f.recording_mbid = ANY(%s::uuid[]))
                     FROM media_files f JOIN album_variants av ON av.id = f.album_variant_id
                     JOIN albums al ON al.id = av.album_id GROUP BY al.id ORDER BY 1""",
                ([gid(f"Tidewater/{t}") for t in SONGS],))
    return [(title, groups.get(group), n, studio) for title, group, n, studio in cur.fetchall()]


@pytest.mark.parametrize("take", (True, False))
@pytest.mark.parametrize("first", (10, 4, 1))
def test_an_album_that_comes_in_parts_is_the_one_its_files_name(node, library, first, take):  # noqa: F811
    """Four files fill less than half of the album their tag names and half
    of a live album of the same songs: they took the live one's group and
    title, and the other six could not move them."""
    with node.cursor() as cur:
        groups = _tidewater(cur)
        _bring(range(1, first + 1))
        _canon(take_arriving=take)
        assert all(title == "Tidewater" and group in (None, "Tidewater")
                   for title, group, _n, _s in _shown(cur, groups))
        _bring(range(first + 1, 11))
        _canon(take_arriving=take)
        assert _shown(cur, groups) == [("Tidewater", "Tidewater", 10, 10)]


def test_a_group_the_canon_wrote_is_no_witness_of_itself(node, library):  # noqa: F811
    """The album as an earlier release left it: whole, tagged "Tidewater",
    in the live album's group and under its title. Its artist's next pass
    asks by the tag."""
    from canon.identity import recanonicalize_album_variants
    import database
    with node.cursor() as cur:
        groups = _tidewater(cur)
        _bring(range(1, 11))
        cur.execute("UPDATE albums SET musicbrainz_id = %s, mb_match_confidence = 'overlap_verified' "
                    "RETURNING id::text", (next(g for g, n in groups.items() if n == "Tidewater Live"),))
        album = cur.fetchone()[0]
        cur.execute("SELECT id FROM album_variants")
        with database.SessionLocal() as db:
            recanonicalize_album_variants(db, album, [cur.fetchone()[0]], "Tidewater Live")
            db.commit()
        assert _shown(cur, groups)[0][:2] == ("Tidewater Live", "Tidewater Live")
        _canon()
        assert _shown(cur, groups) == [("Tidewater", "Tidewater", 10, 10)]


def test_a_live_album_held_in_part_is_the_live_album(node, library):  # noqa: F811
    with node.cursor() as cur:
        groups = _tidewater(cur)
        _bring(range(1, 5), "Tidewater Live", LIVE)
        _canon()
        assert _shown(cur, groups)[0][:2] == ("Tidewater Live", "Tidewater Live")


def test_a_title_no_group_bears_is_still_known_by_its_songs(node, library):  # noqa: F811
    """A regional title: no release of the tag's name keeps the others out."""
    with node.cursor() as cur:
        groups = _tidewater(cur)
        _bring(range(1, 11), "Wasserstand")
        _canon()
        assert _shown(cur, groups) == [("Tidewater", "Tidewater", 10, 10)]


HITS = [(t, 150 + 9 * i) for i, t in enumerate(SONGS)]


def _group_of(cur, tag: str, releases: dict, songs=HITS) -> tuple:
    """(the title shown, the group's name) of an album tagged `tag`, held
    whole as `songs`, among the artist's `releases` ({name: songs})."""
    s = Slice(cur)
    c = s.credit((s.artist(gid("oak"), "Oak Assembly"), "Oak Assembly"))
    groups = {record(s, c, name, theirs): name for name, theirs in releases.items()}
    _bring(range(1, len(songs) + 1), tag, songs)
    _canon()
    [(title, group, _n, _studio)] = _shown(cur, groups)
    return title, group


def _off(songs, by: float) -> list:
    return [(t, sec + by) for t, sec in songs]


def test_the_release_an_album_is_track_for_track_stands_before_a_likelier_name(node, library):  # noqa: F811
    """Ten files that are, each at its length, the ten tracks of one release:
    the tag's bare "Greatest Hits" is the name of another one, of other
    recordings."""
    with node.cursor() as cur:
        assert _group_of(cur, "Greatest Hits", {
            "Greatest Hits": _off(HITS, 21)[:9] + [(f"Reprise {i}", 200 + i) for i in range(4)],
            "Oak Assembly’s Greatest Hits": HITS})[1] == "Oak Assembly’s Greatest Hits"


def test_an_albums_own_name_stands_when_its_tracks_fit_too(node, library):  # noqa: F811
    """The same ten recordings stand by themselves under another name; the
    album's own has them all at their lengths, and two more."""
    with node.cursor() as cur:
        assert _group_of(cur, "Tidewater", {
            "Tidewater": HITS + [("Postlude", 90), ("Hidden Track", 300)],
            "Low Water Mark": HITS})[1] == "Tidewater"


def test_a_likeness_alone_stands_after_what_the_songs_prove(node, library):  # noqa: F811
    """"The Record - 2nd Pressing" is like a hit collection's "The Record New
    Pressing", which has six of its ten songs; the album all ten are on is
    named as the artist."""
    with node.cursor() as cur:
        assert _group_of(cur, "The Record - 2nd Pressing", {
            "Golden Tunes, Volume 1: The Record New Pressing":
                _off(HITS, 15)[:6] + [(f"Encore {i}", 200 + i) for i in range(5)],
            "Oak Assembly": _off(HITS, 4)})[1] == "Oak Assembly"


@pytest.mark.parametrize("drift", (0, 2.6), ids=("exact", "another-pressing"))
@pytest.mark.parametrize("name, held", (("Tidewater / Ebb", 2), ("Tidewater EP", 4)))
def test_a_single_held_whole_is_no_part_of_the_album_of_its_name(node, library, name, held, drift):  # noqa: F811
    """Tagged by its A side, its songs all on the album of that name."""
    with node.cursor() as cur:
        assert _group_of(cur, "Tidewater", {"Tidewater": HITS, name: HITS[:held]},
                         _off(HITS[:held], drift))[1] == name


def test_a_single_no_length_speaks_of_is_no_part_of_the_album_either(node, library):  # noqa: F811
    with node.cursor() as cur:
        assert _group_of(cur, "Tidewater", {"Tidewater": HITS, "Tidewater / Ebb": [(t, None) for t, _s in HITS[:2]]},
                         HITS[:2])[1] == "Tidewater / Ebb"


@pytest.mark.parametrize("live", (lambda: _off(HITS[:4], 11), lambda: [(t, None) for t, _s in HITS[:4]]),
                         ids=("its own lengths", "no lengths"))
def test_a_live_ep_of_the_songs_held_is_no_part_of_the_album(node, library, live):  # noqa: F811
    """Four files of the album, and exactly these four songs on a live EP:
    the lengths are the album's."""
    with node.cursor() as cur:
        assert _group_of(cur, "Tidewater", {"Tidewater": HITS, "Tidewater: Four Live": live()},
                         HITS[:4])[1] in (None, "Tidewater")


def test_a_disc_of_a_set_is_the_album_it_is_track_for_track(node, library):  # noqa: F811
    """The set the tag names holds every one of them and more than as many
    again, so the names give nothing; the disc was an album of its own as
    well, and the lengths in their places say so."""
    from canon import content
    with node.cursor() as cur:
        releases = {"Thirty Hits / Second to None": [(f"Single {i}", 160 + 3 * i) for i in range(12)] + HITS,
                    "Oak: Second to None": HITS}
        s = Slice(cur)
        c = s.credit((s.artist(gid("oak"), "Oak Assembly"), "Oak Assembly"))
        groups = {record(s, c, name, theirs): name for name, theirs in releases.items()}
        _bring(range(1, 11), "Thirty Hits / Second to None (CD2)", HITS)
        content.canonicalize_pending()
        assert _shown(cur, groups)[0][1] == "Oak: Second to None"


def test_a_tag_without_its_accents_is_the_same_name(node, library):  # noqa: F811
    with node.cursor() as cur:
        assert _group_of(cur, "Marees d’ete", {
            "Marées d’été": HITS,
            "Marees d’ete": _off(HITS, 3) + [("Coda", 60), ("Encore", 61)]})[1] == "Marées d’été"
