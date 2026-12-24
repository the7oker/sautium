"""One table of tag names, a file of any container (scanner.TAG_NAMES,
SCAN-MORE-1, B-587): the APEv2 of an APE or a WavPack file names its number,
its disc and its date otherwise than a FLAC does, and none was read. And the
APEv2 a tagger writes beside the ID3 of an MP3 or a TTA."""

import shutil
import struct
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")
pytest.importorskip("mutagen")

from mutagen.apev2 import APEv2  # noqa: E402
from mutagen.flac import FLAC  # noqa: E402
from mutagen.id3 import ID3, TALB, TCOM, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TSRC, TXXX  # noqa: E402
from mutagen.mp4 import MP4  # noqa: E402

import scanner  # noqa: E402
from tests.test_library_reread_db import _clean, _scan, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from tests.test_wavpack import AUDIO  # noqa: E402

FIELDS = ("title", "artist", "album", "album_artist", "genre", "release_year", "track_number", "track_total",
          "disc_number", "disc_total", "label", "catalog_number", "isrc", "barcode", "composers")
SAID = dict(title="One", artist="Aurora", album="LP", album_artist="Boreas", genre="Rock", release_year=2004,
            track_number=3, track_total=12, disc_number=2, disc_total=2, label="Moon", catalog_number="MN 1",
            isrc="USRC17607839", barcode="5012345678900", composers=["Ann Bee"])
# An APEv2 as the format's own list and most taggers name it
APE = {"Title": "One", "Artist": "Aurora", "Album": "LP", "Album Artist": "Boreas", "Genre": "Rock", "Year": "2004-05-01",
       "Track": "3/12", "Disc": "2/2", "Label": "Moon", "Catalog": "MN 1", "ISRC": "USRC17607839",
       "EAN/UPC": "5012345678900", "Composer": "Ann Bee"}


def ape_bytes(seconds: float = 2) -> bytes:
    """A Monkey's Audio file of digital silence: the one frame ffmpeg's
    decoder needs nothing coded for. No tool of the node's writes the format."""
    blocks = int(44100 * seconds)
    frame = struct.pack("<8I", 0x80000000, 3, *[0] * 6)         # a crc whose top bit says flags follow: silence
    head = struct.pack("<HHIIIHHI", 1000, 0x20, blocks, blocks, 1, 16, 2, 44100)
    return (struct.pack("<4sHH7I16x", b"MAC ", 3990, 0, 52, len(head), 4, 0, len(frame), 0, 0)
            + head + struct.pack("<I", 80) + frame)


def tta_bytes() -> bytes:
    return b"TTA1" + struct.pack("<HHHIII", 1, 2, 16, 44100, 88200, 0) + bytes(4000)


def ape_tagged(path: Path, data: bytes, tags: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    ape = APEv2()
    for name, value in tags.items():
        ape[name] = value
    ape.save(path)
    return path


def read(path: Path) -> dict:
    md = scanner.LibraryScanner.extract_metadata(path)
    return {field: md[field] for field in FIELDS}


def test_each_container_says_the_same_of_a_file_tagged_alike(template, tmp_path):
    flac = Path(shutil.copy(template, tmp_path / "a.flac"))
    f = FLAC(flac)
    f.update(title="One", artist="Aurora", album="LP", albumartist="Boreas", genre="Rock", date="2004-05-01",
             tracknumber="3", tracktotal="12", discnumber="2/2", label="Moon", catalognumber="MN 1",
             isrc="USRC17607839", barcode="5012345678900", composer="Ann Bee")
    f.save()
    assert read(flac) == SAID
    for name, data in (("a.ape", ape_bytes()), ("a.wv", (AUDIO / "stereo.wv").read_bytes()), ("a.tta", tta_bytes())):
        assert read(ape_tagged(tmp_path / name, data, APE)) == SAID, name

    mp3 = Path(shutil.copy(AUDIO / "tone.mp3", tmp_path / "a.mp3"))
    t = ID3()
    for frame, text in ((TIT2, "One"), (TPE1, "Aurora"), (TALB, "LP"), (TPE2, "Boreas"), (TCON, "Rock"),
                        (TDRC, "2004-05-01"), (TRCK, "3/12"), (TPOS, "2/2"), (TPUB, "Moon"), (TSRC, "USRC17607839"),
                        (TCOM, "Ann Bee")):
        t.add(frame(encoding=3, text=[text]))
    t.save(mp3)
    assert read(mp3) == {**SAID, "catalog_number": None, "barcode": None}       # ID3 has no frame for the two
    m4a = Path(shutil.copy(AUDIO / "tone.m4a", tmp_path / "a.m4a"))
    m = MP4(m4a)
    m.update({"\xa9nam": ["One"], "\xa9ART": ["Aurora"], "\xa9alb": ["LP"], "aART": ["Boreas"], "\xa9gen": ["Rock"],
              "\xa9day": ["2004-05-01"], "trkn": [(3, 12)], "disk": [(2, 2)], "\xa9wrt": ["Ann Bee"]})
    m.save()
    assert read(m4a) == {**SAID, "label": None, "catalog_number": None, "isrc": None, "barcode": None}


def test_a_total_that_is_no_number_leaves_the_word_to_the_next_name(template, tmp_path):
    flac = Path(shutil.copy(template, tmp_path / "a.flac"))
    f = FLAC(flac)
    f.update(title="One", artist="Aurora", tracknumber="3/9", tracktotal="0", totaltracks="12", disctotal="?")
    f.save()
    got = read(flac)
    assert (got["track_number"], got["track_total"], got["disc_total"]) == (3, 12, None)


@pytest.mark.parametrize("tags, says", [
    ({"TRACK": "07"}, {"track_number": 7}),
    ({"track": "B02"}, {"track_number": 2, "disc_number": 2}),              # a side of a vinyl rip
    ({"Track": "4", "Totaltracks": "9", "Disc": "1", "TotalDiscs": "3"},
     {"track_number": 4, "track_total": 9, "disc_number": 1, "disc_total": 3}),
    ({"Tracknumber": "5", "Track": "6"}, {"track_number": 5}),              # the name read before 2026-12-24 first
    ({"Track": "Bonus", "Disc": "CD 2", "Year": "n.d."}, {}),
    ({"Year": "1999"}, {"release_year": 1999}),
    ({"Date": "2001", "Year": "1999"}, {"release_year": 2001}),
    ({"Publisher": "Moon"}, {"label": "Moon"}),
    ({"Album artist": "Boreas"}, {"album_artist": "Boreas"}),
])
def test_the_names_apes_taggers_write(tmp_path, tags, says):
    got = read(ape_tagged(tmp_path / "a.ape", ape_bytes(), {"Title": "One", "Artist": "Aurora", "Album": "LP", **tags}))
    nothing = {**dict.fromkeys(FIELDS), "title": "One", "artist": "Aurora", "album": "LP", "disc_number": 1,
               "composers": []}
    assert got == {**nothing, **says}


def _mp3(path: Path, frames: dict, ape: dict) -> Path:
    shutil.copy(AUDIO / "tone.mp3", path)
    ID3(path).delete(path)
    if frames:
        t = ID3()
        for frame, text in frames.items():
            t.add(frame(encoding=3, text=[text]))
        t.save(path)
    if ape:
        tag = APEv2()
        for name, value in ape.items():
            tag[name] = value
        tag.save(path)
    return path


def test_an_mp3s_id3_stays_first_and_its_apev2_fills_what_that_leaves_out(tmp_path):
    ape = {**APE, "Title": "Another", "Artist": "Zephyr"}
    named = {TIT2: "One", TPE1: "Aurora", TALB: "LP"}
    assert read(_mp3(tmp_path / "a.mp3", named, ape)) == SAID
    # its number is ID3's, the count of its tracks the APEv2's alone; a vinyl's or a "3" loses neither
    both = read(_mp3(tmp_path / "b.mp3", {TIT2: "One", TPE1: "Aurora", TRCK: "8"}, ape))
    assert (both["title"], both["artist"], both["track_number"], both["track_total"]) == ("One", "Aurora", 8, 12)
    assert read(_mp3(tmp_path / "c.mp3", {}, APE)) == SAID                     # no ID3 at all


@pytest.mark.parametrize("desc", ["TITLE", "Title", "title"])
def test_a_users_text_frame_names_a_file_no_tit2_does(cur, library, desc):  # noqa: F811
    _clean(cur)
    path = library / "Aurora" / "LP" / "a.mp3"
    path.parent.mkdir(parents=True)
    _mp3(path, {TPE1: "Aurora", TALB: "LP", TRCK: "1"}, {"Title": "The APEv2's"})
    t = ID3(path)
    t.add(TXXX(encoding=3, desc="SUBTITLE", text=["Not it"]))
    t.add(TXXX(encoding=3, desc=desc, text=["One"]))
    t.save()
    assert read(path)["title"] == "One"
    assert _scan()["added"] == 1
    cur.execute("SELECT title FROM tracks")
    assert cur.fetchall() == [("One",)]
    t.add(TIT2(encoding=3, text=["The title"]))
    t.save()
    assert read(path)["title"] == "The title"                   # its own frame first


def test_the_apev2_of_a_file_its_id3_names_is_not_looked_for(tmp_path, monkeypatch):
    whole = _mp3(tmp_path / "a.mp3", {TIT2: "One", TPE1: "Aurora", TALB: "LP", TRCK: "3"}, APE)
    asked = []

    class Asked(APEv2):
        def __init__(self, path):
            asked.append(Path(path).name)
            super().__init__(path)
    monkeypatch.setattr(scanner, "APEv2", Asked)
    assert read(whole)["release_year"] is None and asked == []
    read(_mp3(tmp_path / "b.mp3", {TIT2: "One"}, APE))
    assert asked == ["b.mp3"]


def test_a_damaged_apev2_beside_an_id3_costs_the_file_nothing(tmp_path):
    path = _mp3(tmp_path / "a.mp3", {TIT2: "One", TPE1: "Aurora", TALB: "LP"}, {"Track": "3/12"})
    assert read(path)["track_number"] == 3
    data = path.read_bytes()
    at = data.index(b"APETAGEX") + 32 + 4
    path.write_bytes(data[:at] + struct.pack("<I", 6) + data[at + 4:])      # an item of a kind there is none of
    with pytest.raises(scanner.APETagError):
        APEv2(path)
    got = read(path)
    assert (got["title"], got["track_number"]) == ("One", None)


def test_a_wavpack_album_comes_in_with_its_order_its_discs_and_its_year(cur, library):  # noqa: F811
    _clean(cur)
    for disc, n, title in ((1, 1, "Dawn"), (1, 2, "Interlude"), (2, 1, "Interlude"), (2, 2, "Dusk")):
        ape_tagged(library / "Aurora" / "LP" / f"{disc}-{n}.wv", (AUDIO / "stereo.wv").read_bytes(),
                   {"Title": title, "Artist": "Aurora", "Album": "LP", "Year": "1999", "Track": f"{n}/2",
                    "Disc": f"{disc}/2", "Label": "Moon"})
    assert _scan()["added"] == 4
    cur.execute("""SELECT mf.disc_number, mf.track_number, mf.track_total, mf.disc_total, t.title, t.occurrence
                     FROM media_files mf JOIN tracks t ON t.id = mf.track_id ORDER BY 1, 2""")
    assert cur.fetchall() == [(1, 1, 2, 2, "Dawn", 1), (1, 2, 2, 2, "Interlude", 1),
                              (2, 1, 2, 2, "Interlude", 2), (2, 2, 2, 2, "Dusk", 1)]
    cur.execute("SELECT DISTINCT al.title, al.release_year, al.label FROM albums al "
                "JOIN album_variants av ON av.album_id = al.id")
    assert cur.fetchall() == [("LP", 1999, "Moon")]
