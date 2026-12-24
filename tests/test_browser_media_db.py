"""What "This device" is given of an owned file (routers/media.py): the file
itself where a browser plays its format, a FLAC of the whole file where none
does, or Safari alone (SCAN-MORE-1, B-594)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")

import media_urls  # noqa: E402
from streaming import transcode  # noqa: E402
from tests.test_dlna_backend import dsf_bytes  # noqa: E402
from tests.test_library_reread_db import _flac, _scan, pytestmark, template  # noqa: E402,F401
from tests.test_scan_unreachable import cur, library  # noqa: E402,F401
from tests.test_tag_names_db import APE, ape_bytes, ape_tagged  # noqa: E402
from tests.test_wavpack import AUDIO  # noqa: E402


def _ffmpeg(source: Path, *args) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(source), *args], check=True)


def _pcm(source, *args) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), *args, "-f", "s16le", "-"],
                          check=True, capture_output=True).stdout


def _stream(data: bytes, tmp_path: Path) -> dict:
    (tmp_path / "got").write_bytes(data)
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name,sample_rate,channels,bits_per_raw_sample:format=duration", "-of", "json",
                          str(tmp_path / "got")], check=True, capture_output=True, text=True).stdout
    said = json.loads(out)
    return {**said["streams"][0], "duration": float(said["format"]["duration"])}


@pytest.fixture
def tab(cur, library, template, tmp_path, monkeypatch):  # noqa: F811
    """A library of one track a format, and what a tab gets of each."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.media as media
    lp = library / "Aurora" / "LP"
    tags = ["-metadata", "title=One", "-metadata", "artist=Aurora", "-metadata", "album=LP"]
    _flac(template, lp / "a.flac", "One", "Aurora", "LP")
    ape_tagged(lp / "b.wv", (AUDIO / "stereo.wv").read_bytes(), APE)
    ape_tagged(lp / "c.ape", ape_bytes(2), APE)
    (lp / "d.dsf").write_bytes(dsf_bytes(1.0))
    _ffmpeg(template, "-f", "aiff", "-write_id3v2", "1", *tags, str(lp / "e.aiff"))
    _ffmpeg(template, "-c:a", "alac", *tags, str(lp / "f.m4a"))
    shutil.copy(AUDIO / "tone.m4a", lp / "g.m4a")
    shutil.copy(AUDIO / "tone.mp3", lp / "h.mp3")
    _ffmpeg(template, "-c:a", "pcm_s16le", str(lp / "i.wav"))
    from mutagen.dsf import DSF
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import TIT2, TPE1
    from mutagen.mp4 import MP4
    from mutagen.wave import WAVE
    for name, kind in (("d.dsf", DSF), ("i.wav", WAVE)):
        f = kind(lp / name)
        f.add_tags()
        f.tags.add(TIT2(encoding=3, text=["One"]))
        f.tags.add(TPE1(encoding=3, text=["Aurora"]))
        f.save()
    m = MP4(lp / "g.m4a")
    m["\xa9nam"], m["\xa9ART"] = ["One"], ["Aurora"]
    m.save()
    mp3 = EasyID3()
    mp3["title"], mp3["artist"] = "One", "Aurora"
    mp3.save(lp / "h.mp3")
    assert _scan()["added"] == 9
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(media_urls, "secret", lambda: b"a key of the test's own")
    app = FastAPI()
    app.include_router(media.router)
    client = TestClient(app)

    def ask(name, quality=None, headers=None):
        cur.execute("SELECT id FROM media_files WHERE file_path LIKE %s", (f"%/{name}",))
        url = media_urls.signed_media_url("file", str(cur.fetchone()[0]))
        return client.get(url + (f"&q={quality}" if quality else ""), headers=headers or {})
    ask.folder = lp
    return ask


def test_a_format_no_browser_plays_comes_as_a_flac_of_the_whole_file(tab, tmp_path):
    for name, rate, seconds, bits in (("b.wv", "44100", 0.5, "16"), ("c.ape", "44100", 2.0, "16"),
                                      ("d.dsf", "88200", 1.0, "24"), ("e.aiff", "44100", 3.0, "16"),
                                      ("f.m4a", "44100", 3.0, "16")):
        r = tab(name)
        assert (r.status_code, r.headers["content-type"], r.headers["accept-ranges"]) == (200, "audio/flac", "bytes"), name
        got = _stream(r.content, tmp_path)
        assert (got["codec_name"], got["sample_rate"], got["bits_per_raw_sample"]) == ("flac", rate, bits), name
        assert abs(got["duration"] - seconds) < 0.01, name
        if name != "d.dsf":                                                     # every sample of it, none more
            assert _pcm(tmp_path / "got") == _pcm(tab.folder / name), name


def test_a_format_a_browser_plays_comes_as_it_is(tab):
    for name, mime in (("a.flac", "audio/flac"), ("g.m4a", "audio/mp4"), ("h.mp3", "audio/mpeg"), ("i.wav", "audio/wav")):
        r = tab(name)
        assert r.headers["content-type"] == mime and r.content == (tab.folder / name).read_bytes(), name


def test_a_seek_in_it_is_a_range_of_the_one_file(tab):
    whole = tab("b.wv").content
    r = tab("b.wv", headers={"Range": "bytes=100-299"})
    assert (r.status_code, r.headers["content-range"]) == (206, f"bytes 100-299/{len(whole)}")
    assert r.content == whole[100:300]
    assert tab("b.wv", headers={"Range": f"bytes={len(whole)}-"}).status_code == 416
    assert len(list(transcode._CACHE_DIR.rglob("*.flac"))) == 1                 # encoded once


def test_the_opus_settings_give_opus_of_it_and_a_flac_where_that_fails(tab, monkeypatch):
    assert tab("b.wv", "opus_96").headers["content-type"] == transcode.MIME

    def fails(*a, **k):
        raise RuntimeError("no encoder")
    monkeypatch.setattr(transcode, "opus_path_for_file", fails)
    assert tab("b.wv", "opus_96").headers["content-type"] == "audio/flac"
    assert tab("a.flac", "opus_96").content == (tab.folder / "a.flac").read_bytes()


def test_one_that_does_not_decode_or_is_gone_is_no_silent_original(tab):
    (tab.folder / "c.ape").write_bytes(b"MAC " + bytes(400))
    assert tab("c.ape").status_code == 500
    (tab.folder / "c.ape").unlink()
    assert tab("c.ape").status_code == 404
