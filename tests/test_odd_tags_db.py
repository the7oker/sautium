"""A file's odd tag costs that tag at most, never the file (scanner.fit_tags,
SCAN-LEFT-1): each tag the scan writes, longer or larger than its column, on
real files through the whole scan. A value is left out whole, never cut; what
still keeps a file out — a title, an artist nobody stands in for — is said
with its own reason (left_out)."""

import struct
import sys
from pathlib import Path

import pytest
from mutagen.flac import FLAC

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

import scanner  # noqa: E402
from tests.test_left_out_db import _list, _round, fresh  # noqa: E402,F401
from tests.test_library_reread_db import _flac, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library, main_module  # noqa: E402,F401
from tests.test_wavpack import AUDIO  # noqa: E402

BIG = "99999999999"
HAN = "".join(chr(0x4E00 + i * 7919 % 20000) for i in range(1000))      # 3 000 bytes nothing compresses
WRITERS = [f"Writer Number{i}" for i in range(60)]
PLAIN = {"track": "One", "artist": "Aurora", "album": "LP", "credit": "Aurora", "genres": ["Rock"], "composers": ["Ann Bee"],
         "track_number": 1, "disc_number": 1, "track_total": 9, "disc_total": 2, "isrc": "USRC17607839",
         "label": "Moon", "catalog_number": "MN 1", "release_year": 2004, "barcode": "123"}
TAGS = {"title": "One", "artist": "Aurora", "album": "LP", "genre": "Rock", "composer": "Ann Bee", "tracknumber": "1/9",
        "discnumber": "1/2", "isrc": "USRC17607839", "label": "Moon", "catalognumber": "MN 1", "date": "2004",
        "barcode": "123"}
ROW = """
    SELECT t.title AS track, a.name AS artist, al.title AS album,
           (SELECT x.name FROM album_artists aa JOIN artists x ON x.id = aa.artist_id WHERE aa.album_id = al.id) AS credit,
           ARRAY(SELECT g.name::text FROM album_genres ag JOIN genres g ON g.id = ag.genre_id
                  WHERE ag.album_id = al.id ORDER BY 1) AS genres,
           ARRAY(SELECT x.name::text FROM track_credits c JOIN artists x ON x.id = c.artist_id
                  WHERE c.track_id = t.id AND c.role = 'composer' ORDER BY c.position) AS composers,
           mf.track_number, mf.disc_number, mf.track_total, mf.disc_total, mf.isrc, al.label, al.catalog_number,
           al.release_year, mf.barcode
      FROM media_files mf JOIN tracks t ON t.id = mf.track_id
      JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary' JOIN artists a ON a.id = ta.artist_id
      JOIN album_variants av ON av.id = mf.album_variant_id JOIN albums al ON al.id = av.album_id
     ORDER BY mf.cue_start_seconds NULLS FIRST"""


def _rows(cur):
    cur.execute(ROW)
    return [dict(zip([c.name for c in cur.description], r)) for r in cur.fetchall()]


@pytest.mark.parametrize("tags, costs", [
    ({}, {}),
    ({"genre": "g" * 101}, {"genres": []}),
    ({"genre": "Rock; " + "g" * 5000 + "; Ambient"}, {"genres": ["Ambient", "Rock"]}),
    ({"genre": ", ".join(f"Kind {i:02d}" for i in range(30))}, {"genres": [f"Kind {i:02d}" for i in range(30)]}),
    ({"composer": "c" * 501}, {"composers": []}),
    ({"composer": HAN}, {"composers": []}),
    ({"composer": [HAN, "Ann Bee"]}, {}),
    ({"composer": ", ".join(WRITERS)}, {"composers": WRITERS}),
    ({"album": "a" * 501}, {"album": "A folder"}),              # named as a file with no album tag is
    ({"albumartist": "a" * 501}, {}),
    ({"artist": "a" * 501, "albumartist": "Aurora"}, {}),
    ({"artist": "a" * 500}, {"artist": "a" * 500, "credit": "a" * 500}),
    ({"title": "t" * 500}, {"track": "t" * 500}),
    ({"label": "l" * 201}, {"label": None}),
    ({"catalognumber": "c" * 101}, {"catalog_number": None}),
    ({"isrc": "USRC17607839;USRC17607840"}, {"isrc": None}),
    ({"date": "d" * 3000}, {"release_year": None}),
    ({"date": "2004" * 700}, {}),
    ({"barcode": "1" * 3000}, {"barcode": "1" * 3000}),
    ({"tracknumber": BIG}, {"track_number": None, "track_total": None}),
    ({"tracknumber": "-" + BIG, "discnumber": "-" + BIG}, {"track_number": None, "track_total": None, "disc_total": None}),
    ({"tracknumber": f"A{BIG}"}, {"track_number": None, "track_total": None}),
    ({"tracknumber": f"1/{BIG}"}, {"track_total": None}),
    ({"tracknumber": "9" * 5000}, {"track_number": None, "track_total": None}),
    # what an integer column holds and no album numbers so far: a barcode, a date
    ({"tracknumber": "10000"}, {"track_number": None, "track_total": None}),
    ({"tracknumber": "20041105/10000"}, {"track_number": None, "track_total": None}),
    ({"discnumber": "1/10000"}, {"disc_total": None}),
    ({"discnumber": "20041105"}, {"disc_total": None}),
    ({"tracknumber": "9999/9999"}, {"track_number": 9999, "track_total": 9999}),
    ({"discnumber": BIG}, {"disc_total": None}),
    ({"discnumber": f"1/{BIG}"}, {"disc_total": None}),
])
def test_an_odd_tag_costs_that_tag_alone(cur, library, template, main_module, tags, costs):  # noqa: F811
    path = _flac(template, library / "A folder" / "01.flac", "One", "Aurora", "LP")
    audio = FLAC(path)
    for key, value in {**TAGS, **tags}.items():
        audio[key] = value
    audio.save()
    for reread in (False, True):                        # imported, and read again in place
        _round(main_module, reread=reread)
        assert _rows(cur) == [{**PLAIN, **costs}]
        assert _list(cur) == {}
        cur.execute("SELECT count(*) FROM credits_due")
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("tags", [{"title": "t" * 501}, {"artist": "a" * 501},
                                  {"artist": "a" * 501, "albumartist": "b" * 501}])
def test_a_title_or_the_only_artist_too_long_keeps_the_file_out_and_says_so(
        cur, library, template, main_module, tags):  # noqa: F811
    path = _flac(template, library / "LP" / "01.flac", "One", "Aurora", "LP")
    audio = FLAC(path)
    audio.update(tags)
    audio.save()
    result, _ = _round(main_module)
    assert _rows(cur) == [] and _list(cur) == {"LP/01.flac": "too_long"}
    assert result["left_out"] == {"too_long": 1}


def _ape(*items):
    """An APEv2 tag as its bytes: mutagen writes no item that is not UTF-8."""
    body = b"".join(struct.pack("<II", len(v), kind << 1) + k + b"\0" + v for k, v, kind in items)
    return body + b"APETAGEX" + struct.pack("<4I", 2000, len(body) + 32, len(items), 0) + b"\0" * 8


@pytest.mark.parametrize("item, title", [
    ((b"Genre", "Рок".encode("cp1251"), 0), "One"), ((b"Genre", b"\x01\x02", 1), "One"),
    ((b"Title", "Рок".encode("cp1251"), 0), None), ((b"Title", b"\x01\x02", 1), None)])
def test_an_item_that_is_no_text_costs_an_ape_tag_that_item(cur, library, main_module, item, title):  # noqa: F811
    """mutagen refuses the file for one item that is no UTF-8, and says a
    binary one as its own repr()."""
    (library / "LP").mkdir()
    items = {b"Title": (b"Title", b"One", 0), b"Artist": (b"Artist", b"Aurora", 0), item[0]: item}
    (library / "LP" / "01.wv").write_bytes((AUDIO / "tone.wv").read_bytes() + _ape(*items.values()))
    _round(main_module)
    assert [(r["track"], r["artist"], r["genres"]) for r in _rows(cur)] == ([(title, "Aurora", [])] if title else [])
    assert _list(cur) == ({} if title else {"LP/01.wv": "no_title"})


def test_a_node_that_holds_a_huge_number_starts_and_scans(cur, library, template, main_module):  # noqa: F811
    """A release before 2026-12-24 (CANON-MEND-2) kept a number up to the
    column's width, and the canon built the list of every position below it:
    the first settle after such a file ate the node's memory. A row that is
    here already costs nothing now: no list is built, whatever the rows
    declare."""
    import database
    from canon.content import arriving_albums
    from canon.occurrence import settle_copies
    for n, title in enumerate(("One", "Two"), 1):
        path = _flac(template, library / "LP" / f"{n:02d}.flac", title, "Aurora", "LP")
        audio = FLAC(path)
        audio.update({"tracknumber": str(n)})
        audio.save()
    _round(main_module)
    cur.execute("SELECT DISTINCT album_id::text FROM album_variants")
    (album,), = cur.fetchall()
    huge = 2 ** 31 - 1
    for row in ({"track_number": huge}, {"track_total": huge}, {"disc_total": huge},
                {"disc_number": huge}, {"track_number": huge, "disc_number": huge, "track_total": huge,
                                        "disc_total": huge}):
        cur.execute("UPDATE media_files SET track_number = 2, disc_number = 1, track_total = NULL, disc_total = NULL "
                    "WHERE raw_track_name = 'Two'")
        cur.execute("UPDATE media_files SET " + ", ".join(f"{c} = %({c})s" for c in row) +
                    " WHERE raw_track_name = 'Two'", row)
        assert arriving_albums([album]) == ({album} if row.keys() & {"track_total", "disc_total"} else set())
        with database.SessionLocal() as db:
            assert settle_copies(db, complete=True)["moved"] == 0
            db.rollback()
        _round(main_module)                     # the next start's walk
    assert len(_rows(cur)) == 2


def test_the_first_position_a_copy_lacks():
    """The one hole the canon asks for, against its definition written out:
    every position below the highest held or declared on a disc held, and the
    first of a disc lacked whole."""
    import random
    from canon.occurrence import _first_lacking
    rnd = random.Random(20261224)

    def holes(files):
        discs = {f["pos"][0] for f in files}
        last = max(max(discs), max(f["disc_total"] or 0 for f in files))
        out = {(d, 1) for d in range(1, last + 1) if d not in discs}
        for d in discs:
            held = {f["n"] for f in files if f["pos"][0] == d}
            top = max(max(held), max(f["track_total"] or 0 for f in files if f["pos"][0] == d))
            out |= {(d, n) for n in range(1, top + 1) if n not in held}
        return out

    for _ in range(2000):
        files = [{"n": n, "pos": (rnd.choice((1, 1, 2, 3)), n), "track_total": rnd.choice((None, 0, 3, 5)),
                  "disc_total": rnd.choice((None, None, 2, 4))}
                 for n in (rnd.randint(1, 5) for _ in range(rnd.randint(1, 8)))]
        assert _first_lacking(files) == min(holes(files), default=None)
    assert _first_lacking([]) is None


def test_a_sheets_odd_field_costs_that_field(cur, library, template, main_module):  # noqa: F811
    _flac(template, library / "Live" / "image.flac", "The whole tape", "Aurora", "Live")
    (library / "Live" / "image.cue").write_text(
        'PERFORMER "Aurora"\nTITLE "Live"\nREM GENRE "Ro\0ck"\nFILE "image.flac" WAVE\n'
        f'  TRACK 01 AUDIO\n    TITLE "{"t" * 501}"\n    INDEX 01 00:00:00\n'
        f'  TRACK 02 AUDIO\n    TITLE "Two"\n    PERFORMER "{"a" * 501}"\n    ISRC {"X" * 21}\n    INDEX 01 00:01:00\n'
        '  TRACK 03 AUDIO\n    TITLE "Th\0ree"\n    INDEX 01 00:02:00\n')
    _round(main_module)
    assert [(r["track"], r["artist"], r["genres"], r["isrc"]) for r in _rows(cur)] == [
        (title, "Aurora", [], None) for title in ("Track 01", "Two", "Track 03")]
    assert _list(cur) == {}


def test_an_hqplayer_librarys_odd_tag_costs_that_tag():
    from hqp_library import parse_library
    entries, _counts = parse_library(
        f'<LibraryGet><LibraryDirectory path="/m/LP" artist="Aurora" album="{"a" * 501}" genre="Rock">'
        f'<LibraryFile name="01 One.flac" song="{"t" * 501}" artist="{"b" * 501}" number="{BIG}" composer="{HAN}"/>'
        '</LibraryDirectory></LibraryGet>')
    md = entries[0][1]
    assert {k: md[k] for k in ("title", "artist", "album_artist", "album", "genre", "composers", "track_number")} == {
        "title": "01 One", "artist": None, "album_artist": "Aurora", "album": None, "genre": "Rock", "composers": [],
        "track_number": None}


def test_the_widths_are_the_columns(cur):  # noqa: F811
    cur.execute("""SELECT table_name || '.' || column_name, character_maximum_length FROM information_schema.columns
                    WHERE table_schema = 'public'""")
    held = dict(cur.fetchall())
    columns = {"title": "tracks.title", "artist": "artists.name", "album": "albums.title", "album_artist": "artists.name",
               "label": "albums.label", "catalog_number": "albums.catalog_number", "isrc": "media_files.isrc"}
    assert scanner._TAG_WIDTHS == {tag: held[column] for tag, column in columns.items()}
    assert held["genres.name"] == scanner.Genre.name.type.length
