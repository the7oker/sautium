"""A stream handed to HQPlayer plays to its end and on (HQP-STREAM-END-1, B-191).

HQPlayer's HTTP reader, as its own requests showed it on Desktop 6.2.1 / engine 6.3.3 (two sittings with a
tracing proxy, 2026-11-29): told a stream's length, it drops what it has not yet decoded once it has read that
length, asks for the tail again by Range, counts that answer from zero and asks once more from the count — the
decoder is fed bytes of another place of the file after the true end. Told no length, it makes one request and
reads to the connection's end; it cannot seek in such a stream, and opens an entry's URL anew at every start.

So the media proxy hands HQPlayer its URLs under the stream contract (no length said), and a start at a second is
the proxy's word for the entry's next opening. `Reader` below is that reader, by those rules; the files are made
here by ffmpeg.
"""
import http.client
import logging
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from streaming import from_second  # noqa: E402
from streaming.base import FetchedAudio, ProviderManifest, StreamProvider, TrackQuery  # noqa: E402
from streaming.proxy import MediaProxy, NoBegin, stream_url  # noqa: E402

RATE = 44100


def _ffmpeg(*args, data=None) -> bytes:
    done = subprocess.run(["ffmpeg", "-v", "error", "-xerror", *args], input=data, capture_output=True)
    assert done.returncode == 0 and not done.stderr, done.stderr.decode(errors="replace")
    return done.stdout


def _pcm(audio: bytes, fmt: str = "flac") -> bytes:
    return _ffmpeg("-err_detect", "crccheck+explode", "-f", fmt, "-i", "pipe:0", "-f", "s16le", "pipe:1", data=audio)


@pytest.fixture(scope="module")
def music(tmp_path_factory):
    """Three files of 12 s of stereo noise — a FLAC, an MP3 and a WAV of the same audio."""
    folder = tmp_path_factory.mktemp("music")
    _ffmpeg("-y", "-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:a=0.3:r=44100:seed=1",
            "-f", "lavfi", "-i", "anoisesrc=d=12:c=white:a=0.2:r=44100:seed=2",
            "-filter_complex", "[0:a][1:a]amerge=inputs=2", "-sample_fmt", "s16", "-c:a", "flac",
            str(folder / "a.flac"))
    _ffmpeg("-y", "-i", str(folder / "a.flac"), "-c:a", "libmp3lame", "-b:a", "192k", str(folder / "a.mp3"))
    _ffmpeg("-y", "-i", str(folder / "a.flac"), "-c:a", "pcm_s16le", str(folder / "a.wav"))
    return folder


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    from streaming import transcode
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    p = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k", bind_host="127.0.0.1")
    p.start()
    p.port = p._httpd.server_address[1]
    yield p
    p._httpd.shutdown()
    p._httpd.server_close()


class Reader:
    """HQPlayer's HTTP reader (see the module's docstring). `fed`: every byte its decoder is handed, in order;
    `asked`: its requests as (method, Range)."""

    def __init__(self, unread: int = 100_000):
        self.unread = unread            # what it has read and not yet decoded when it reaches the length
        self.fed = bytearray()
        self.asked: list = []

    def _ask(self, url: str, method: str = "GET", ranged: str = None) -> tuple:
        at = urlsplit(url)
        conn = http.client.HTTPConnection(at.hostname, at.port, timeout=10)
        headers = {"Accept": "*/*", "Connection": "close", "User-Agent": "SignalystHQPlayer/6"}
        if ranged is not None:
            headers["Range"] = ranged
        conn.request(method, f"{at.path}?{at.query}" if at.query else at.path, headers=headers)
        answer = conn.getresponse()
        body = answer.read()
        conn.close()
        self.asked.append((method, ranged))
        return answer.status, dict(answer.getheaders()), body

    def add(self, url: str) -> int:
        """PlaylistAdd's probe."""
        return self._ask(url, "HEAD")[0]

    def play(self, url: str) -> "Reader":
        """The entry opened and read to its end."""
        self._ask(url, "HEAD")
        status, headers, body = self._ask(url)
        assert status == 200
        if "Content-Length" not in headers:
            self.fed += body            # told no length: one request, read to the connection's end
            return self
        size = int(headers["Content-Length"])
        at = max(size - self.unread, 0)
        self.fed += body[:at]           # the rest it had read is dropped, and asked for again
        if headers.get("Accept-Ranges") != "bytes":
            return self
        status, headers, tail = self._ask(url, ranged=f"bytes={at}-")
        self.fed += tail
        if status == 206 and len(tail) < at + int(headers["Content-Length"]):
            # counted from zero against offset + Content-Length: "terminated", and asked again from the count
            status, _headers, more = self._ask(url, ranged=f"bytes={len(tail)}-")
            if status == 206:
                self.fed += more
        return self


# ---- the contract ----------------------------------------------------------------

def test_hqplayers_reader_is_fed_the_file_once_under_the_stream_contract(proxy, music):
    source = (music / "a.flac").read_bytes()
    url = stream_url(proxy.file_url(proxy.register_file(str(music / "a.flac"), "audio/flac")))
    reader = Reader()
    assert reader.add(url) == 200
    reader.play(url)
    assert bytes(reader.fed) == source                          # the file's bytes, in order, once
    assert reader.asked == [("HEAD", None), ("HEAD", None), ("GET", None)]      # and never a range


def test_the_same_reader_told_the_length_is_fed_another_place_of_the_file(proxy, music):
    """Why the contract: the same URL without its word — what a DLNA renderer is handed, and what HQPlayer was
    until 2026-11-29 — answered by HTTP's own rules, each answer right."""
    source = (music / "a.flac").read_bytes()
    url = proxy.file_url(proxy.register_file(str(music / "a.flac"), "audio/flac"))
    reader = Reader().play(url)
    tail = len(source) - 100_000
    assert reader.asked == [("HEAD", None), ("GET", None), ("GET", f"bytes={tail}-"), ("GET", "bytes=100000-")]
    assert bytes(reader.fed) == source + source[100_000:]       # the file, then its middle again


def test_a_get_under_the_contract_says_no_length_and_reads_no_range(proxy, music, caplog):
    source = (music / "a.flac").read_bytes()
    tok = proxy.register_file(str(music / "a.flac"), "audio/flac")
    url = stream_url(proxy.file_url(tok))
    status, headers, _ = Reader()._ask(url, "HEAD")
    assert (status, headers["Content-Length"], headers["Accept-Ranges"]) == (200, str(len(source)), "bytes")
    status, headers, body = Reader()._ask(url)
    assert status == 200 and body == source and headers["Content-Type"] == "audio/flac"
    assert not {"Content-Length", "Accept-Ranges", "Content-Range"} & set(headers)
    with caplog.at_level(logging.INFO, logger="streaming.proxy"):
        status, headers, body = Reader()._ask(url, ranged="bytes=1000-")
    # a range on a stream is not read — and is said: after the contract HQPlayer asks none
    assert status == 200 and body == source and "Content-Range" not in headers
    assert "asked a range (bytes=1000-) of the stream" in caplog.text
    hit = proxy.hits(tok)[-1]
    assert (hit["status"], hit["bytes"], hit["begin"]) == (200, len(source), 0.0)


def test_a_range_past_the_end_outside_the_contract_is_said(proxy, music, caplog):
    url = proxy.file_url(proxy.register_file(str(music / "a.flac"), "audio/flac"))
    with caplog.at_level(logging.INFO, logger="streaming.proxy"):
        status, headers, _ = Reader()._ask(url, ranged="bytes=99999999-")
    assert status == 416 and "416 to 127.0.0.1 for the range bytes=99999999-" in caplog.text


# ---- the second a stream begins at ---------------------------------------------

def test_the_second_is_spent_by_the_next_opening_and_by_nothing_else(proxy, music):
    source = (music / "a.flac").read_bytes()
    whole = _pcm(source)
    tok = proxy.register_file(str(music / "a.flac"), "audio/flac")
    url = stream_url(proxy.file_url(tok))
    proxy.begin_at(tok, 7)
    assert Reader()._ask(url, "HEAD")[1]["Content-Length"] == str(len(source))     # the HEAD: the file's, unspent
    assert Reader()._ask(proxy.file_url(tok))[2] == source                           # a GET outside the contract
    status, headers, body = Reader()._ask(url)
    began = proxy.hits(tok)[-1]["begin"]
    assert status == 200 and "Content-Length" not in headers
    assert began <= 7 < began + 4608 / RATE
    assert _pcm(body) == whole[round(began * RATE) * 4:]        # the file's own samples from that frame
    assert Reader()._ask(url)[2] == source                      # the opening after it: from its top again
    proxy.begin_at(tok, 7)
    proxy.begin_at(tok, 0)                                      # cleared
    assert Reader()._ask(url)[2] == source


def test_a_file_that_is_no_flac_begins_at_a_second_as_a_flac_of_its_decoded_audio(proxy, music):
    tok = proxy.register_file(str(music / "a.mp3"), "audio/mpeg")
    url = stream_url(proxy.file_url(tok))
    assert Reader()._ask(url)[2] == (music / "a.mp3").read_bytes()      # from its top: the file itself
    proxy.prepare_begin(tok, 7)                                 # made before the opening, off HQPlayer's wait
    proxy.begin_at(tok, 7)
    status, headers, body = Reader()._ask(url)
    assert status == 200 and headers["Content-Type"] == "audio/flac" and body[:4] == b"fLaC"
    assert proxy.hits(tok)[-1]["begin"] == 7.0
    assert len(_pcm(body)) == pytest.approx(5 * RATE * 4, abs=RATE * 4 * 0.2)       # the last five seconds
    wav = proxy.register_file(str(music / "a.wav"), "audio/wav")
    proxy.begin_at(wav, 7)
    lossless = Reader()._ask(stream_url(proxy.file_url(wav)))[2]
    assert _pcm(lossless) == _pcm((music / "a.flac").read_bytes())[7 * RATE * 4:]    # PCM: the same samples


def test_a_dsd_file_that_is_no_dsf_does_not_begin_at_a_second(proxy, tmp_path):
    dff = tmp_path / "a.dff"
    dff.write_bytes(b"FRM8" + bytes(5000))
    tok = proxy.register_file(str(dff), "audio/x-dff")
    with pytest.raises(NoBegin):
        proxy.prepare_begin(tok, 5)
    proxy.prepare_begin(tok, 0)                                 # from its top it is the file, as any


class _Buffered(StreamProvider):
    manifest = ProviderManifest(id="stub", name="Stub", kind="direct_url", lossless=True)

    def __init__(self, data: bytes, mime: str):
        self.data, self.mime = data, mime

    def fetch(self, query):
        return FetchedAudio(data=self.data, mime=self.mime, lossless=True)


def test_a_buffer_begins_at_a_second_too(proxy, music):
    source = (music / "a.flac").read_bytes()
    tok = proxy.mint(TrackQuery(artist="A", title="T", track_id="t1"), [(_Buffered(source, "audio/flac"), None)])
    url = stream_url(proxy.url_for(tok))
    assert Reader().play(url).fed == source
    proxy.begin_at(tok, 3.3)
    body = Reader()._ask(url)[2]
    began = proxy.hits(tok)[-1]["begin"]
    assert _pcm(body) == _pcm(source)[round(began * RATE) * 4:] and began <= 3.3


def test_a_sources_own_length_is_read_from_its_header_and_makes_nothing(proxy, music, tmp_path):
    flac = proxy.register_file(str(music / "a.flac"), "audio/flac")
    mp3 = proxy.register_file(str(music / "a.mp3"), "audio/mpeg")
    cut = proxy.register_file(str(music / "a.flac"), "audio/flac", start=2.0, end=9.0)
    assert proxy.own_seconds(flac) == pytest.approx(12.0, abs=1 / RATE)
    assert proxy.own_seconds(mp3) is None                       # no header that says it to the sample
    assert proxy.own_seconds(cut) is None and not (tmp_path / "cache").exists()      # the cut is not made here
    proxy.materialize_file(cut, None)
    assert proxy.own_seconds(cut) == pytest.approx(7.0, abs=0.01)
    assert proxy.own_seconds("NotRegistered0000000") is None


def test_a_flac_this_proxy_cannot_cut_by_its_frames_is_decoded(proxy, music, tmp_path, caplog):
    source = bytearray((music / "a.flac").read_bytes())
    source[8:10] = (16).to_bytes(2, "big")                      # STREAMINFO names a variable block size
    odd = tmp_path / "odd.flac"
    odd.write_bytes(bytes(source))
    tok = proxy.register_file(str(odd), "audio/flac")
    with caplog.at_level(logging.INFO, logger="streaming.proxy"):
        proxy.begin_at(tok, 7)
        body = Reader()._ask(stream_url(proxy.file_url(tok)))[2]
    assert "not begun at 7.0 s by its own frames" in caplog.text
    assert _pcm(body) == _pcm((music / "a.flac").read_bytes())[7 * RATE * 4:]
    assert from_second.own_seconds(lambda o, n: body[o:o + n]) == pytest.approx(5.0, abs=0.01)
