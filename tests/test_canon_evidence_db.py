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
