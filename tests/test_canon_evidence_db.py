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

from mb_fakes import Library, Slice, dump_fed, mbid, record  # noqa: E402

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


def _canon(passes: int = 1) -> None:
    """The import's canon and its residue, as canon.post_import runs them."""
    from canon import content
    for _ in range(passes):
        content.canonicalize_pending()
        content.distill_album_residue(dry_run=False)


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
