"""The dump loader's row filters (backend/mb_dump_load.py): a url row
survives only for a Bandcamp shop or a Deezer artist page (PHOTO-ID-1), a
link row only when its url did; a link
only of the vocal or member-of-band type, its attributes and relations only
when it did, an attribute type only of the vocal tree — decided on the COPY
text the dump ships, through the reader COPY drains."""

import io
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

mb = pytest.importorskip("mb_dump_load")

URL_ROWS = [
    b"1\tg1\thttps://jonhopkins.bandcamp.com/album/immunity\t0\t2020-01-01 00:00:00+00\n",
    b"2\tg2\thttps://www.hdtracks.com/#/album/5def4d96b45f07686f01498e\t0\t\\N\n",
    b"3\tg3\thttps://daily.bandcamp.com/best-of-2013\t0\t\\N\n",
    b"4\tg4\thttp://NinjaTune.Bandcamp.com/\t0\t\\N\n",
    b"5\tg5\thttps://bandcamp.com/tag/ambient\t0\t\\N\n",
    b"6\tg6\thttps://notbandcamp.com/album/x\t0\t\\N\n",
    b"7\tg7\thttps://evil.example/?u=https://x.bandcamp.com/\t0\t\\N\n",
    b"8\tg8\thttps://www.deezer.com/artist/159967712\t0\t\\N\n",
    b"9\tg9\thttps://www.deezer.com/fr/artist/159967642\t0\t\\N\n",
    b"10\tg10\thttps://www.deezer.com/album/302127\t0\t\\N\n",
    b"11\tg11\thttps://www.deezer.com/artist/27/top_track\t0\t\\N\n",
    b"12\tg12\thttps://evil.example/?u=https://www.deezer.com/artist/1\t0\t\\N\n",
]
KEPT = URL_ROWS[0] + URL_ROWS[3] + URL_ROWS[7] + URL_ROWS[8]


def _drain(reader, size):
    out = b""
    while True:
        chunk = reader.read(size)
        if not chunk:
            return out
        assert chunk.endswith(b"\n"), "a chunk must end on a row boundary"
        out += chunk


def _filters(url_ids=(), link_ids=()):
    return mb._row_filters({"mb_url": set(url_ids), "mb_link": set(link_ids)})


def test_url_filter_keeps_bandcamp_shops_and_deezer_artist_pages_only():
    kept = {"mb_url": set(), "mb_link": set()}
    ids = kept["mb_url"]
    reader = mb._FilteredReader(io.BytesIO(b"".join(URL_ROWS)), mb._row_filters(kept)["mb_url"])
    assert _drain(reader, 32) == KEPT
    assert ids == {1, 4, 8, 9}
    assert (reader.seen, reader.kept) == (12, 4)


def test_link_filter_follows_the_surviving_urls():
    keep = _filters(url_ids={1, 4})["mb_l_release_url"]
    rows = [b"100\t9\t555\t1\t0\t\\N\t0\t\t\n",
            b"101\t9\t556\t2\t0\t\\N\t0\t\t\n",
            b"102\t9\t557\t4\t0\t\\N\t0\t\t\n"]
    reader = mb._FilteredReader(io.BytesIO(b"".join(rows)), keep)
    assert _drain(reader, 8192) == rows[0] + rows[2]


def test_chunks_end_on_row_boundaries_at_any_size():
    for size in (1, 7, 64, 100_000):
        reader = mb._FilteredReader(io.BytesIO(b"".join(URL_ROWS)),
                                    _filters()["mb_url"])
        assert _drain(reader, size) == KEPT, size


def test_link_tables_load_after_url_and_relations_after_link():
    assert mb._FILTER_AFTER == {"mb_l_artist_url": "mb_url", "mb_l_release_url": "mb_url",
                                "mb_link_attribute": "mb_link", "mb_l_artist_artist": "mb_link",
                                "mb_l_artist_recording": "mb_link"}
    order = [t for t, _ in mb.TABLES]
    assert order.index("mb_url") < order.index("mb_l_artist_url") < order.index("mb_l_release_url")
    assert set(_filters()) == {"mb_url", "mb_l_artist_url", "mb_l_release_url", "mb_link",
                               "mb_link_attribute", "mb_l_artist_artist", "mb_l_artist_recording"}
    assert "mb_link_attribute_type" not in order          # 001 ships the vocal tree


LINK_ROWS = [                       # id, link_type, dates…, attribute_count, created, ended
    b"10\t149\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t1\t\\N\tf\n",
    b"11\t103\t1972\t\\N\t\\N\t\\N\t\\N\t\\N\t0\t\\N\tf\n",
    b"12\t148\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t1\t\\N\tf\n",          # instrument
]


def test_the_voice_filters_keep_vocal_and_member_links_and_what_hangs_on_them():
    kept = {"mb_url": set(), "mb_link": set()}
    f = mb._row_filters(kept)
    reader = mb._FilteredReader(io.BytesIO(b"".join(LINK_ROWS)), f["mb_link"])
    assert _drain(reader, 64) == LINK_ROWS[0] + LINK_ROWS[1]
    assert kept["mb_link"] == {10, 11}
    attrs = [b"10\t4\t\\N\n", b"12\t229\t\\N\n"]
    assert _drain(mb._FilteredReader(io.BytesIO(b"".join(attrs)), f["mb_link_attribute"]), 64) == attrs[0]
    rels = [b"1\t10\t5\t6\t0\t\\N\t0\t\t\n", b"2\t12\t5\t6\t0\t\\N\t0\t\t\n", b"3\t11\t5\t7\t0\t\\N\t0\t\t\n"]
    for t in ("mb_l_artist_recording", "mb_l_artist_artist"):
        assert _drain(mb._FilteredReader(io.BytesIO(b"".join(rels)), f[t]), 64) == rels[0] + rels[2]
