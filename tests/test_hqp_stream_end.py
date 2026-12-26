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
import os
import shutil
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from streaming import from_second  # noqa: E402
from streaming.base import FetchedAudio, ProviderManifest, StreamProvider, TrackQuery  # noqa: E402
from streaming.proxy import (MIME_BY_FORMAT, MediaProxy, NoBegin, hqp_buffer, stream_url,  # noqa: E402
                             under_contract)

RATE = 44100


def _ffmpeg(*args, data=None) -> bytes:
    done = subprocess.run(["ffmpeg", "-v", "error", "-xerror", *args], input=data, capture_output=True)
    assert done.returncode == 0 and not done.stderr, done.stderr.decode(errors="replace")
    return done.stdout


def _pcm(audio: bytes, fmt: str = "flac") -> bytes:
    return _ffmpeg("-err_detect", "crccheck+explode", "-f", fmt, "-i", "pipe:0", "-f", "s16le", "pipe:1", data=audio)


@pytest.fixture(scope="module")
def music(tmp_path_factory):
    """Three files of 12 s of stereo noise — a FLAC, an MP3 and a WAV of the same audio; the MP3, which the
    node's ffmpeg cannot write, from the tree (tests/fixtures/audio, made of this FLAC)."""
    folder = tmp_path_factory.mktemp("music")
    _ffmpeg("-y", "-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:a=0.3:r=44100:seed=1",
            "-f", "lavfi", "-i", "anoisesrc=d=12:c=white:a=0.2:r=44100:seed=2",
            "-filter_complex", "[0:a][1:a]amerge=inputs=2", "-sample_fmt", "s16", "-c:a", "flac",
            str(folder / "a.flac"))
    shutil.copy(BACKEND.parent / "tests" / "fixtures" / "audio" / "noise.mp3", folder / "a.mp3")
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
        buffer = hqp_buffer(body[:4096])
        if buffer is not None and size < buffer:
            self.fed += body            # under its buffer it reads it whole (2026-12-01, three formats)
            return self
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


class _Buffered(StreamProvider):
    manifest = ProviderManifest(id="stub", name="Stub", kind="direct_url", lossless=True)

    def __init__(self, data: bytes, mime: str):
        self.data, self.mime = data, mime

    def fetch(self, query):
        return FetchedAudio(data=self.data, mime=self.mime, lossless=True)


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
    # the word is a part of the path, as the token is
    assert url.endswith(f"/stream/file/{tok}") and under_contract(url) and not under_contract(proxy.file_url(tok))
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
    # the HEAD before that opening names what its GET will be told: its rest, under HQPlayer's buffer — and spends
    # no word
    told = int(Reader()._ask(url, "HEAD")[1]["Content-Length"])
    assert told < 882000 and proxy._begin == {tok: 7.0}
    assert Reader()._ask(proxy.file_url(tok))[2] == source                           # a GET outside the contract
    status, headers, body = Reader()._ask(url)
    began = proxy.hits(tok)[-1]["begin"]
    # its rest, 5 s, is under HQPlayer's buffer (882 000 bytes at 16/44.1): told its length
    assert status == 200 and int(headers["Content-Length"]) == len(body) == told
    assert began <= 7 < began + 4608 / RATE
    assert _pcm(body) == whole[round(began * RATE) * 4:]        # the file's own samples from that frame
    assert Reader()._ask(url)[2] == source                      # the opening after it: from its top again
    proxy.begin_at(tok, 7)
    proxy.begin_at(tok, 0)                                      # cleared
    assert Reader()._ask(url)[2] == source


def test_a_stream_of_another_format_does_not_begin_at_a_second(proxy, music):
    """HQPlayer keeps the reader it picked for an entry at its add: an MP3 entry fed a FLAC of its decoded audio
    at a later opening ended in 8 ms ("MP3 stream format changed", the Pi's HQPlayer, 2026-11-30). So nothing is
    decoded for a start at a second: such a file is handed as a FLAC cut from its add on (as_handed, below)."""
    for name, mime in (("a.mp3", "audio/mpeg"), ("a.wav", "audio/wav")):
        tok = proxy.register_file(str(music / name), mime)
        url = stream_url(proxy.file_url(tok))
        assert Reader()._ask(url)[2] == (music / name).read_bytes()         # from its top: the file itself
        with pytest.raises(NoBegin):
            proxy.prepare_begin(tok, 7)
        proxy.begin_at(tok, 7)
        assert Reader()._ask(url, "HEAD")[1]["Content-Type"] == mime        # the entry's own type, always
        assert Reader()._ask(url)[0] == 500                                 # an opening no start should make
    buffered = proxy.mint(TrackQuery(artist="A", title="T", track_id="t2"),
                          [(_Buffered((music / "a.mp3").read_bytes(), "audio/mpeg"), None)])
    assert Reader().play(stream_url(proxy.url_for(buffered))).fed == (music / "a.mp3").read_bytes()
    with pytest.raises(NoBegin):
        proxy.prepare_begin(buffered, 7)


def test_a_dsf_begins_at_a_second_by_its_own_blocks(proxy, tmp_path):
    rate, seconds, blocks = 2822400, 4, -(-4 * 2822400 // (4096 * 8))
    audio = b"".join(bytes([(b * 2 + c) % 251]) * 4096 for b in range(blocks) for c in range(2))
    source = (b"DSD " + struct.pack("<QQQ", 28, 92 + len(audio), 0)
              + b"fmt " + struct.pack("<QIIIIIIQII", 52, 1, 0, 2, 2, rate, 1, seconds * rate, 4096, 0)
              + b"data" + struct.pack("<Q", 12 + len(audio)) + audio)
    (tmp_path / "a.dsf").write_bytes(source)
    tok = proxy.register_file(str(tmp_path / "a.dsf"), MIME_BY_FORMAT["DSF"])
    url = stream_url(proxy.file_url(tok))
    assert Reader()._ask(url)[2] == source and proxy.own_seconds(tok) == 4.0
    proxy.begin_at(tok, 2.5)
    status, headers, body = Reader()._ask(url)
    began = proxy.hits(tok)[-1]["begin"]
    skipped = round(began * rate) // (4096 * 8)
    # 1.5 s of DSD64 is under HQPlayer's buffer for it (10 s of its bytes): told its length
    assert status == 200 and headers["Content-Length"] == str(len(body)) and 2.5 - 4096 * 8 / rate < began <= 2.5
    assert body[92:] == source[92 + skipped * 8192:] and body[:4] == b"DSD "       # its own blocks from that one
    assert from_second.own_seconds(lambda o, n: body[o:o + n]) == pytest.approx(4 - began)
    # the HEAD before such an opening names that opening's size (HQPlayer took a DSF's length from elsewhere than
    # the sample count the header was given: 30 s reported for a stream of 15, 2026-11-30) — and the file's after
    proxy.begin_at(tok, 2.5)
    assert Reader()._ask(url, "HEAD")[1]["Content-Length"] == str(len(body))
    assert Reader()._ask(proxy.file_url(tok), "HEAD")[1]["Content-Length"] == str(len(source))
    assert len(Reader()._ask(url)[2]) == len(body)
    assert Reader()._ask(url, "HEAD")[1]["Content-Length"] == str(len(source))


def _padded(source: Path, out: Path, size: int) -> Path:
    """`source`, a FLAC, made exactly `size` bytes by a PADDING block as its last metadata block."""
    data, at, blocks = source.read_bytes(), 4, []
    while True:
        head, length = data[at], int.from_bytes(data[at + 1:at + 4], "big")
        if head & 0x7F != 1:
            blocks.append(bytes([head & 0x7F]) + data[at + 1:at + 4 + length])
        at += 4 + length
        if head & 0x80:
            break
    frames = data[at:]
    room = size - (4 + sum(map(len, blocks)) + 4 + len(frames))
    out.write_bytes(b"fLaC" + b"".join(blocks) + bytes([0x81]) + room.to_bytes(3, "big") + bytes(room) + frames)
    assert out.stat().st_size == size
    return out


def test_a_stream_of_exactly_hqplayers_buffer_is_told_its_length(proxy, music, tmp_path):
    """The side at the line (2026-12-01's fourth evening, to the byte at 16/44.1): a stream of exactly HQPlayer's
    buffer plays only told its length, one over it only told none."""
    from streaming import proxy as proxy_mod
    short = tmp_path / "short.flac"
    _ffmpeg("-y", "-t", "4", "-i", str(music / "a.flac"), "-c:a", "flac", str(short))
    told = {}
    for size in (882000, 882001):
        path = _padded(short, tmp_path / f"{size}.flac", size)
        headers = Reader()._ask(stream_url(proxy.file_url(proxy.register_file(str(path), "audio/flac"))))[1]
        told[size] = headers.get("Content-Length")
    assert told == {882000: "882000", 882001: None}
    assert proxy_mod.carries_length(882000, 882000) and not proxy_mod.carries_length(882001, 882000)
    assert not proxy_mod.carries_length(None, 882000) and not proxy_mod.carries_length(1000, None)


def test_a_stream_is_told_its_length_only_when_it_is_shorter_than_hqplayers_buffer_for_it(proxy, music, tmp_path):
    """The length rule (2026-12-01's third evening): HQPlayer plays a stream shorter than its buffer for the
    format it decodes only when told its length, and a longer one only when told none — the buffer by its own
    log line: its FLAC reader 5 s of the PCM, its WAV reader 10 s, its DSF reader 10 s of the DSD bytes, its MP3
    reader 400 000 bytes. A format whose buffer was not read is told none."""
    from streaming import proxy as proxy_mod
    flac = (music / "a.flac").read_bytes()
    assert proxy_mod.hqp_buffer(flac[:64]) == 5 * RATE * 2 * 2 < len(flac)
    told = lambda name, mime: Reader()._ask(stream_url(proxy.file_url(proxy.register_file(name, mime))))[1]
    assert "Content-Length" not in told(str(music / "a.flac"), "audio/flac")                 # 1.7 MB: over
    short = tmp_path / "short.flac"
    _ffmpeg("-y", "-t", "4", "-i", str(music / "a.flac"), "-c:a", "flac", str(short))
    headers = told(str(short), "audio/flac")                                                  # 4 s: under
    assert headers["Content-Length"] == str(short.stat().st_size) and headers["Accept-Ranges"] == "bytes"
    tok = proxy.file_token(str(short))
    status, headers, body = Reader()._ask(stream_url(proxy.file_url(tok)), ranged="bytes=1000-")
    assert status == 206 and body == short.read_bytes()[1000:]                                # its ranges, served
    mp3 = (music / "a.mp3").read_bytes()
    assert proxy_mod.hqp_buffer(mp3[:64]) == 400_000 and len(mp3) < 400_000
    assert told(str(music / "a.mp3"), "audio/mpeg")["Content-Length"] == str(len(mp3))
    assert proxy_mod.hqp_buffer(b"OggS" + bytes(60)) is None
    odd = tmp_path / "a.ogg"
    odd.write_bytes(b"OggS" + bytes(1000))
    assert "Content-Length" not in told(str(odd), "audio/ogg")
    assert proxy_mod.hqp_buffer(from_second.wav_header(3, 2, RATE, 32, 0)) == 10 * RATE * 2 * 4


def test_an_opening_from_a_second_under_the_buffer_is_told_its_length_and_kept_for_its_ranges(proxy, music):
    """Its HEAD names the length its GET is told (no word spent); a range asked after the word was spent is
    served from that opening's bytes; the next opening, no word, is the whole stream again."""
    tok = proxy.register_file(str(music / "a.flac"), "audio/flac")
    url = stream_url(proxy.file_url(tok))
    proxy.begin_at(tok, 9)
    told = int(Reader()._ask(url, "HEAD")[1]["Content-Length"])
    assert proxy._begin == {tok: 9.0} and told < 882000
    status, headers, body = Reader()._ask(url)
    assert int(headers["Content-Length"]) == len(body) == told and proxy._begin == {}
    assert proxy.opened(tok) == (1, proxy.hits(tok)[-1]["begin"])
    status, headers, part = Reader()._ask(url, ranged="bytes=100000-")
    assert status == 206 and part == body[100000:] and proxy.opened(tok)[0] == 1       # no opening of its own
    status, headers, whole = Reader()._ask(url)
    assert whole == (music / "a.flac").read_bytes() and proxy.opened(tok) == (2, 0.0)


def test_a_range_with_no_word_rereads_the_newest_opening_and_is_no_opening(proxy, music, tmp_path):
    """The bytes kept of an opening from a second answer a range only while that opening is the newest: after an
    opening from the top, a range is of that one."""
    short = tmp_path / "short.flac"
    _ffmpeg("-y", "-t", "4", "-i", str(music / "a.flac"), "-c:a", "flac", str(short))
    tok = proxy.register_file(str(short), "audio/flac")
    url = stream_url(proxy.file_url(tok))
    proxy.begin_at(tok, 2)
    from_two = Reader()._ask(url)[2]
    assert len(from_two) < short.stat().st_size and proxy.opened(tok)[0] == 1
    status, _headers, part = Reader()._ask(url, ranged="bytes=1000-")
    assert status == 206 and part == from_two[1000:] and proxy.opened(tok)[0] == 1
    assert Reader()._ask(url)[2] == short.read_bytes() and proxy.opened(tok) == (2, 0.0)
    status, _headers, part = Reader()._ask(url, ranged="bytes=1000-")
    assert status == 206 and part == short.read_bytes()[1000:] and proxy.opened(tok) == (2, 0.0)


def test_a_dsd_file_that_is_no_dsf_does_not_begin_at_a_second(proxy, tmp_path):
    dff = tmp_path / "a.dff"
    dff.write_bytes(b"FRM8" + bytes(5000))
    tok = proxy.register_file(str(dff), "audio/x-dff")
    with pytest.raises(NoBegin):
        proxy.prepare_begin(tok, 5)
    proxy.prepare_begin(tok, 0)                                 # from its top it is the file, as any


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


# ---- HqpBackend: a start at a second on a streamed slot -------------------------

pytest.importorskip("sqlalchemy")

from test_hqp_backend import (FakeHqp, _attach, _item, _listened, _queue_stays_in_memory,  # noqa: F401,E402
                              _read_on, _streams_on_hqplayer, _wait, fake, listens)
from config import settings  # noqa: E402
from hqplayer_client import PlaybackState, TrackStatus  # noqa: E402
from playback import hqp_backend as hb  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback import tracker  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from streaming import service as streaming_service  # noqa: E402

_WORDS = ("Stop", "SelectTrack", "Seek", "Play", "Pause")


def _sent(fake, since: int) -> list:
    """The transport words the fake was sent from command `since` on."""
    return [c for c, _ in fake.commands[since:] if c in _WORDS]


def _opens(fake, n: int) -> bytes:
    """HQPlayer opening entry `n` as it does at a start: a GET of its URL, read whole (the fake plays no URL)."""
    return Reader()._ask(fake.playlist[n - 1])[2]


def _hqplayer_opens(fake) -> None:
    """The fake opening the entry it starts, as HQPlayer does at every start (read 2026-11-29): a GET of its URL,
    read whole, before its answer to the command that started it."""
    plain = fake._dispatch

    def dispatch(cmd, attrs):
        before = fake.track_serial
        reply = plain(cmd, attrs)
        if cmd in ("SelectTrack", "Play") and fake.track_serial != before and 1 <= fake.track <= len(fake.playlist):
            Reader()._ask(fake.playlist[fake.track - 1])
        return reply
    fake._dispatch = dispatch


def _builds_from_a_pause(fake, polls: int) -> None:
    """The fake as an HQPlayer that rests stopped while it builds a start made from a pause (a heavy filter):
    `polls` Status answers stopped on no entry, then playing."""
    plain = fake._dispatch

    def dispatch(cmd, attrs):
        if cmd == "SelectTrack" and fake.state == int(PlaybackState.PAUSED):
            with fake._lock:
                fake.state, fake.cuda_polls = int(PlaybackState.STOPPED), polls
        return plain(cmd, attrs)
    fake._dispatch = dispatch


@pytest.fixture
def streamed(fake, listens, monkeypatch, music, proxy):
    """An HQPlayer on another machine — every owned file a stream — attached as the output, the node's media
    proxy serving, and playing slot 2 of four at second 2: three files of 12 s and the first of them queued
    again."""
    from playback import manager as manager_mod
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(settings, "music_library_path", str(music))
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    fake.world.parked.add("media-proxy")                        # it serves for the test's whole length
    for name in ("01", "02", "03"):
        if not (music / f"{name}.flac").exists():
            (music / f"{name}.flac").write_bytes((music / "a.flac").read_bytes())
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/01.flac", 1), _item("E:/Music/02.flac", 2),
                       _item("E:/Music/03.flac", 3), _item("E:/Music/01.flac", 1)])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    fake.length = 12
    b = _attach(mgr)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 2, 2.0
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("track_index") == 2)
    yield mgr, b, proxy
    fake.world.settle()
    b.shutdown()


def _token(proxy, music, name: str) -> str:
    return proxy.file_token(str(music / f"{name}.flac"))


def test_hqplayer_is_handed_every_stream_under_the_contract(streamed, fake, music):
    mgr, b, proxy = streamed
    assert fake.playlist == [stream_url(proxy.file_url(_token(proxy, music, n))) for n in ("01", "02", "03", "01")]
    assert all(hb._under_contract(uri) for uri in fake.playlist)


def test_a_seek_on_a_stream_is_the_entry_started_again_from_that_second(streamed, fake, music):
    mgr, b, proxy = streamed
    tok, n = _token(proxy, music, "02"), len(fake.commands)
    assert b.seek(7)
    assert _sent(fake, n) == ["SelectTrack", "Play"]                    # no Seek: HQPlayer cannot, in a stream
    assert [a for c, a in fake.commands[n:] if c == "SelectTrack"] == [{"index": "2"}]
    assert proxy._begin == {tok: 7.0}                                   # the second waits for the entry's opening
    whole = _pcm((music / "02.flac").read_bytes())
    body = Reader()._ask(fake.playlist[1])[2]                           # HQPlayer opens the entry anew
    began = proxy.hits(tok)[-1]["begin"]
    assert _pcm(body) == whole[round(began * RATE) * 4:] and proxy._begin == {}
    with fake._lock:
        fake.length = 5                                                 # what that stream's header says is left
    # HQPlayer counts the take from the stream's first sample: the node reads the track's own second
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and 8 <= mgr._latest_status.get("position", 0) < 12
                    # ...from the frame its stream truly begins at, under a block before the second asked
                    and mgr._latest_status["length"] == pytest.approx(12, abs=4608 / RATE))
    assert fake.position < 5
    # every reader of a status reads it so — a DSP change takes the second it resumes at from one of its own
    now = b._link.client.get_status()
    assert now.position >= 8 and now.length == pytest.approx(12, abs=4608 / RATE)


def test_a_later_take_of_hqplayers_own_is_read_as_it_stands(streamed, fake, listens, music):
    mgr, b, proxy = streamed
    writes, _ = listens
    assert _wait(lambda: tracker._play_session is not None and tracker._play_session.track_id == "track-2")
    _hqplayer_opens(fake)
    with fake._lock:
        fake.length = 5
    assert b.seek(7)
    assert _read_on(fake, lambda: mgr._latest_status.get("position", 0) >= 8)
    assert _read_on(fake, lambda: fake.track == 3)                      # the take ran out: HQPlayer's own Next
    with fake._lock:
        fake.length = 12
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 3
                    and mgr._latest_status.get("state") == "playing" and mgr._latest_status["length"] == 12)
    assert mgr._latest_status["position"] < 5 and b._begun is None
    # ...and the track sought in was one listen, heard to its end
    assert _wait(lambda: _listened(writes) != [])
    assert [track for track, _ in _listened(writes)] == ["track-2"] and _listened(writes)[0][1] >= 90


def test_a_resume_at_a_spot_and_a_dsp_changes_resume_send_no_seek_on_a_stream(streamed, fake, music):
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "03")
    assert b.stop() and _wait(lambda: fake.state == int(PlaybackState.STOPPED))
    b._set_spot(mgr.queue.item_at(3), 5)                                # where an output switch left the queue
    n = len(fake.commands)
    assert b.play()
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {tok: 5.0}
    _opens(fake, 3)                                                     # stopped, HQPlayer opens at the Play's turn
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 3
                    and mgr._latest_status.get("position", 0) >= 6)
    # the resume after a build that left HQPlayer stopped, at the second the change began at
    with fake._lock:
        fake.state = int(PlaybackState.STOPPED)
    n = len(fake.commands)
    item = b._link.item("resume", b._link.accept("transport"), queue=mgr.queue, generation=mgr.queue.generation)
    assert b.resume_after_rebuild(item, mgr.queue.item_at(3), 9)
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {tok: 9.0}


def test_a_start_from_the_top_clears_a_second_set_before(streamed, fake, music):
    mgr, b, proxy = streamed
    assert b.seek(7) and proxy._begin
    n = len(fake.commands)
    assert b.select(2, mgr.queue.item_at(2).track_id)                   # a tap on the same slot: from its top
    assert _wait(lambda: _sent(fake, n)[-2:] == ["SelectTrack", "Play"])
    # ...and the take the seek made is over at the first reading of the new one
    assert proxy._begin == {} and _read_on(fake, lambda: b._begun is None)
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and mgr._latest_status.get("position", 99) < 6)


def test_on_hqplayer_5_a_start_from_the_top_of_the_stream_it_plays_ends_the_take_a_seek_made(
        streamed, fake, music):
    """HQPlayer 5 names no take: nothing in its answers tells the new take of the same stream from the one a
    seek made — that one is over with the start itself, never read on at the old second (review round 2)."""
    mgr, b, proxy = streamed
    with fake._lock:
        fake.track_serial = None
    assert b.seek(7)
    _opens(fake, 2)
    assert _read_on(fake, lambda: mgr._latest_status.get("position", 0) >= 8)
    assert b._begun is not None and b._begun.bound and b._begun.take is None
    n = len(fake.commands)
    assert b.select(2, mgr.queue.item_at(2).track_id)
    assert _wait(lambda: _sent(fake, n)[-2:] == ["SelectTrack", "Play"])
    assert b._begun is None and proxy._begin == {}
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and mgr._latest_status.get("position", 99) < 6)


def test_a_start_hqplayer_refuses_leaves_no_second_behind(streamed, fake, music):
    mgr, b, proxy = streamed
    fake.replies["SelectTrack"] = '<SelectTrack result="Error">Failed</SelectTrack>'
    assert not b.seek(7)
    assert proxy._begin == {} and b._begun is None


def test_a_seek_while_paused_on_a_stream_is_owed_to_the_play_that_resumes_it(streamed, fake, listens, music):
    """Nothing is sent while it rests paused: the take reads at the second sought, and the Play opens the entry
    anew there. One listen of the track."""
    mgr, b, proxy = streamed
    writes, _ = listens
    tok = _token(proxy, music, "02")
    assert _wait(lambda: tracker._play_session is not None and tracker._play_session.track_id == "track-2")
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    n = len(fake.commands)
    assert b.seek(7)
    assert _sent(fake, n) == [] and proxy._begin == {} and b._spot_at() is None
    assert _read_on(fake, lambda: mgr._latest_status.get("position") == 7.0
                    and mgr._latest_status.get("state") == "paused")
    assert b.seek(8) and _read_on(fake, lambda: mgr._latest_status.get("position") == 8.0)      # moved again
    n = len(fake.commands)
    with fake._lock:
        fake.length = 4                                                 # what the stream from 0:08 says it is
    _hqplayer_opens(fake)
    assert b.play()
    assert _sent(fake, n) == ["SelectTrack", "Play"] and b._owed is None
    assert proxy._begin == {} and proxy.opened(tok)[1] == pytest.approx(8, abs=4608 / RATE)   # the word, spent
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("position", 0) >= 9)
    assert _read_on(fake, lambda: fake.track == 3)
    assert _wait(lambda: _listened(writes) != [])
    assert [track for track, _ in _listened(writes)] == ["track-2"]


def test_a_stop_inside_a_sought_pauses_resume_is_no_end_of_the_listen(streamed, fake, listens, music):
    """HQPlayer builds the start for a while, resting stopped (a heavy filter): the poller reads it so. Inside the
    node's own start that is the slot loading at its second — the listen goes on, one row."""
    mgr, b, proxy = streamed
    writes, _ = listens
    said = []
    push = mgr._push_status
    mgr._push_status = lambda data: (said.append((data.get("state"), data.get("track_index"),
                                                  data.get("position"))), push(data))[1]
    assert _wait(lambda: tracker._play_session is not None and tracker._play_session.track_id == "track-2")
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    assert b.seek(7)
    _builds_from_a_pause(fake, 4)
    _hqplayer_opens(fake)
    del said[:]
    assert b.play()
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("position", 0) >= 8)
    assert ("loading", 2, 7.0) in said and not [state for state, _, _ in said if state == "stopped"], said
    session = tracker._play_session
    assert session is not None and session.track_id == "track-2" and _listened(writes) == []
    with fake._lock:
        fake.length = 5
    assert _read_on(fake, lambda: fake.track == 3)
    assert _wait(lambda: _listened(writes) != [])
    assert [track for track, _ in _listened(writes)] == ["track-2"]


def test_a_sought_pause_is_resumed_from_its_second_off_the_mirror_too(streamed, fake, music):
    """A playlist the queue's edits left no mirror: the Play is a press's — the entry opened anew all the same."""
    mgr, b, proxy = streamed
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    assert b.seek(7)
    b._mirror = "drift"
    _builds_from_a_pause(fake, 4)                                       # HQPlayer builds, resting stopped
    said = []
    push = mgr._push_status
    mgr._push_status = lambda data: (said.append(data.get("state")), push(data))[1]
    with fake.world.stepping():
        n = len(fake.commands)
        assert b.play()
        asked = [c for c, _ in fake.commands[n:]]
    assert _sent(fake, n)[:2] == ["SelectTrack", "Play"]
    # ...one Status answers for the stop and for the seek owed; the other is the start's own
    assert asked[:asked.index("SelectTrack")].count("Status") == 2, asked
    assert proxy._begin == {_token(proxy, music, "02"): 7.0}
    # ...a start an attempt watches: the slot loads inside it, the listen is not ended
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
    assert "loading" in said and "stopped" not in said, said


def test_a_sought_pause_whose_bytes_are_away_is_resumed_by_one_start_once_they_land(
        fake, listens, monkeypatch):
    """The parked resume, which review round 3 named: paused on a stream and sought, its bytes dropped by the
    RAM budget meanwhile. The Play waits for them in the node — nothing sent, the slot loading at the second
    sought — and once they land the entry is opened anew from that second by one start, no Stop where the stream
    is queued twice too (paused, HQPlayer advances onto nothing), and never the end of the listen."""
    mgr, b, prov, toks = _streams_on_hqplayer(fake, monkeypatch, dropped=4)
    proxy = streaming_service.get_proxy()
    # the stub's bytes are no audio: nothing to make of them for the second
    monkeypatch.setattr(proxy, "prepare_begin", lambda token, second: float(second))
    try:
        assert mgr.append([replace(mgr.queue.item_at(3))]) == 1         # the same stream, queued again
        assert fake.playlist[4] == fake.playlist[2]
        assert b.select(3, "stream-3")
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                        and mgr._latest_status.get("track_index") == 3)
        assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
        assert b.seek(120)
        prov.go.clear()                                                 # the refetch, held
        proxy.enforce_budget({toks[2]}, [toks[3]], 0)
        assert proxy.bytes_away(toks[3])
        said = []
        push = mgr._push_status
        mgr._push_status = lambda data: (said.append(data.get("state")), push(data))[1]
        n = len(fake.commands)
        assert b.play() and _sent(fake, n) == []
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 3
                     and mgr._latest_status.get("position") == 120.0), mgr._latest_status
        assert _sent(fake, n) == [] and proxy._begin == {}
        _builds_from_a_pause(fake, 4)                                   # HQPlayer builds, resting stopped
        prov.go.set()
        assert _wait(lambda: _sent(fake, n) == ["SelectTrack", "Play"]), _sent(fake, n)
        assert [a for c, a in fake.commands[n:] if c == "SelectTrack"] == [{"index": "3"}]
        assert proxy._begin == {toks[3]: 120.0}
        proxy._begin.pop(toks[3])
        proxy._count(toks[3], 120.0)                                    # HQPlayer's opening of it (the stub's bytes are no audio)
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                        and mgr._latest_status.get("track_index") == 3
                        and mgr._latest_status.get("position", 0) >= 121), mgr._latest_status
        assert "loading" in said and "stopped" not in said, said
    finally:
        prov.go.set()
        b.shutdown()


def test_a_pause_resumed_with_no_seek_made_is_a_plain_play(streamed, fake, music):
    mgr, b, proxy = streamed
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    n = len(fake.commands)
    assert b.play() and _sent(fake, n) == ["Play"]


def test_a_seek_on_an_entry_handed_before_the_contract_is_hqplayers_own(streamed, fake, music):
    """A playlist kept from an earlier release, still playing: that entry's length HQPlayer was told, and its
    own Seek works there — nothing is opened anew, no second waits at the proxy."""
    mgr, b, proxy = streamed
    with fake._lock:
        fake.playlist[1] = proxy.file_url(_token(proxy, music, "02"))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
    n = len(fake.commands)
    assert b.seek(7)
    assert _sent(fake, n) == ["Seek"] and proxy._begin == {} and b._begun is None


def test_a_start_that_never_reached_hqplayer_leaves_no_second_and_the_take_before_is_read_on(
        streamed, fake, music, monkeypatch):
    """A start superseded as its turn came (Dropped before its SelectTrack): the second it set waits for no later
    opening of that entry, and the take a seek made before it is read from its second still."""
    mgr, b, proxy = streamed
    assert b.seek(7)
    assert Reader()._ask(fake.playlist[1])[0] == 200                    # HQPlayer's opening spends the word
    assert _read_on(fake, lambda: mgr._latest_status.get("position", 0) >= 8)
    playing = b._begun
    assert playing is not None and playing.bound and proxy._begin == {}

    def dropped(h, entry):
        raise hl.Dropped("a newer word")
    monkeypatch.setattr(hb, "_select", dropped)
    with pytest.raises(hl.Dropped):
        b._start_at(3, 5, fallback=False)
    assert proxy._begin == {} and b._begun is playing
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and mgr._latest_status.get("position", 0) >= 9)


def test_a_start_that_never_went_is_not_judged_by_the_silence_of_the_request_before_it(
        streamed, fake, music, monkeypatch):
    """Whether HQPlayer kept silent is the SelectTrack's own to say (review round 2). The Stop before the start
    of a file queued twice left unanswered, the SelectTrack is not sent: that silence is no word of a start
    that never went — its second waits at the proxy for no later opening of the entry."""
    mgr, b, proxy = streamed
    with fake._lock:
        fake.track = 1
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 1)
    n = len(fake.commands)
    release = fake.hold("Stop")
    try:
        with monkeypatch.context() as m:
            m.setitem(b._link.client.waits, "Stop", 0.0)            # unanswered for as long as the node waits
            with pytest.raises(hl.NotAnswering):
                b.seek(7)
    finally:
        release()
    assert _wait(lambda: _sent(fake, n))                                # HQPlayer carries it out once let go
    assert _wait(lambda: b._link.silent_since is None)                  # its next answer ends the silence
    assert _sent(fake, n) == ["Stop"]
    assert proxy._begin == {} and b._begun is None


def test_a_start_at_a_second_hqplayer_went_elsewhere_from_is_over(streamed, fake, music):
    """Its SelectTrack answered, its take never read: once HQPlayer plays another entry by a newer take, the
    second waits at the proxy for nothing."""
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "03")
    made = b._begins(tok, hb.Entry(3), 5)
    b._begins_over(tok, made, True)
    assert proxy._begin == {tok: 5.0} and b._begun is made
    with fake._lock:
        fake.track, fake.position, fake.track_serial = 1, 0.0, (fake.track_serial or 0) + 1
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 1)
    assert proxy._begin == {} and b._begun is None


def test_a_start_given_up_on_takes_back_only_its_own_second(streamed, fake, music):
    """Left unanswered past the build limit and judged not taken at HQPlayer's next answer, with a newer start
    of the same stream made in between: the second at the proxy and the take awaited are that start's, and
    stay (review round 2)."""
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "03")
    with fake.world.stepping():                                         # no answer is read in between
        given_up = b._begins(tok, hb.Entry(3), 5)
        b._begins_over(tok, given_up, True)
        b._given_up(mgr.queue.item_at(3))
        newer = b._begins(tok, hb.Entry(3), 9)
        b._begins_over(tok, newer, True)
        fake.world.reads(1)                                             # it plays slot 2 still: not taken
    assert b._unjudged is None
    assert proxy._begin == {tok: 9.0} and b._begun is newer


def test_a_seek_while_hqplayer_still_opens_a_start_moves_the_second_it_begins_at(streamed, fake, music):
    """HQPlayer names no entry yet (PLAYING at track 0): its own Seek there would end a stream it has opened —
    the start goes again, from that second."""
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "03")
    with fake._lock:
        fake.opening = 10 ** 6
    assert b.select(3, mgr.queue.item_at(3).track_id)
    assert b._aim == (hb.Entry(3), tok, b._aim[2])
    n = len(fake.commands)
    assert b.seek(5)
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {tok: 5.0}
    assert [a for c, a in fake.commands[n:] if c == "SelectTrack"] == [{"index": "3"}]
    with fake._lock:
        fake.opening = 0
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 3
                    and mgr._latest_status.get("position", 0) >= 5)
    assert b._aim is None


def test_a_seek_while_hqplayer_opens_an_entry_by_itself_is_never_its_own_seek(streamed, fake, music):
    """HQPlayer's own advance, the node's Next: it names the stream it opens and no place yet. The one entry that
    holds that stream is opened anew from the second; where two hold it nothing tells which — refused in words."""
    mgr, b, proxy = streamed
    with fake._lock:
        fake.opening, fake.track = 10 ** 6, 3
    b._aims(None)
    n = len(fake.commands)
    assert b.seek(5)
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {_token(proxy, music, "03"): 5.0}
    assert [a for c, a in fake.commands[n:] if c == "SelectTrack"] == [{"index": "3"}]
    with fake._lock:
        fake.track = 4                                                  # the file slot 1 holds too
    b._aims(None)
    n = len(fake.commands)
    assert not b.seek(6)
    assert _sent(fake, n) == [] and b.refusal() == "HQPlayer is opening a track"


def test_a_second_no_take_came_for_goes_with_the_backend(streamed, fake, music):
    """An output switched away with a start at a second still waiting for its take: the second at the media proxy
    is read by no one after it."""
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "03")
    b._begins_over(tok, b._begins(tok, hb.Entry(3), 5), True)
    assert proxy._begin == {tok: 5.0}
    b.shutdown()
    assert proxy._begin == {}


@pytest.fixture(scope="module")
def sources(music, tmp_path_factory):
    """The noise as each source a cut is made of: a float WAV, a 32-bit integer WAV (ffmpeg's own layout, LIST
    and all), and a WavPack whose first block says DSD (its header alone: what decides is read there)."""
    folder = tmp_path_factory.mktemp("sources")
    for name, codec in (("float.wav", "pcm_f32le"), ("int32.wav", "pcm_s32le")):
        _ffmpeg("-y", "-i", str(music / "a.flac"), "-c:a", codec, str(folder / name))
    dsd = bytearray(b"wvpk" + bytes(28))
    dsd[24:28] = (0x80000000).to_bytes(4, "little")
    (folder / "dsd.wv").write_bytes(bytes(dsd) + bytes(4096))
    return folder


def test_each_source_is_cut_for_hqplayer_as_its_samples_ask(music, sources, tmp_path, monkeypatch):
    """A 16- or 24-bit PCM source: a FLAC. A lossy or a float one: a plain WAV of float samples — the decoder's
    own, nothing clipped above full scale. A 32-bit integer one: a plain WAV of its integers, lossless (Ubuntu
    22.04's ffmpeg writes no 32-bit FLAC). The WAV is no file: it is served as ffmpeg decodes it, its header exact
    to the frame. A DSD WavPack: as it is. A CUE slice: its FLAC cut, as ever."""
    from streaming import transcode
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    kinds = {name: transcode._kind(str(path)).kind for name, path in (
        ("wav16", music / "a.wav"), ("mp3", music / "a.mp3"), ("float", sources / "float.wav"),
        ("int32", sources / "int32.wav"), ("dsd", sources / "dsd.wv"))}
    assert kinds == {"wav16": "flac", "mp3": "float", "float": "float", "int32": "int32", "dsd": "raw"}
    assert transcode.cut_mime(str(music / "a.mp3"), 2.0, 9.0) == "audio/flac"           # a slice
    for name, path in (("float", sources / "float.wav"), ("int32", sources / "int32.wav")):
        assert transcode.cut_path(str(path), 0.0, None, {}) is None
        with transcode.wav_stream(str(path), 0.0) as (at, size, pieces):
            body = b"".join(pieces)
        assert from_second.stream_format(body[:44]) == ("wav", RATE, 2, 32)
        assert body[20] == (3 if name == "float" else 1) and at == 0 and size == len(body) == 44 + 12 * RATE * 8
        assert _pcm(body, "wav") == _pcm(path.read_bytes(), "wav")                     # the samples, as they were
    assert not list((tmp_path / "cache").glob("*")) if (tmp_path / "cache").exists() else True   # kept nowhere
    assert transcode.cut_path(str(sources / "dsd.wv"), 0.0, None, {}) == str(sources / "dsd.wv")
    assert transcode.cut_mime(str(sources / "dsd.wv"), 0.0, None) is None


def test_only_the_lane_probes_a_cut_and_a_probe_that_fails_is_an_error_it_hands_the_whole_file_for(
        music, sources, tmp_path, monkeypatch):
    """Whether a cut is on disk, and whether it begins at a second, is told with no ffprobe: a cut of all of a file
    whose kind no probe of this process learnt is not cached — the lane asks. A probe's failure, whatever ffprobe
    did, is one RuntimeError, the error the lane hands the whole file for."""
    import subprocess
    from streaming import transcode
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(transcode, "_kinds", {})
    mp3 = str(music / "a.mp3")
    probes = []
    real = transcode._probe
    monkeypatch.setattr(transcode, "_probe", lambda path: (probes.append(path), real(path))[1])
    assert not transcode.cut_cached(mp3, 0.0, None) and probes == []
    assert transcode.cut_path(mp3, 0.0, None, {}) is None and probes == [mp3]          # its frames counted
    assert transcode.cut_cached(mp3, 0.0, None) and transcode.made_cut(mp3, 0.0, None) is None  # no file
    monkeypatch.setattr(transcode, "_kinds", {})                                # a backend restarted
    assert not transcode.cut_cached(mp3, 0.0, None)
    assert transcode.cut_path(mp3, 0.0, None, {}) is None and transcode.cut_cached(mp3, 0.0, None)
    assert transcode.is_dsd_wavpack(str(sources / "dsd.wv")) and not transcode.is_dsd_wavpack(mp3)

    def hung(*a, **k):
        raise subprocess.TimeoutExpired("ffprobe", 60)
    monkeypatch.setattr(transcode, "_probe", real)
    monkeypatch.setattr(transcode, "_kinds", {})
    monkeypatch.setattr(transcode.subprocess, "run", hung)
    with pytest.raises(RuntimeError, match="did not finish"):
        transcode.cut_path(mp3, 0.0, None, {})


def test_a_wav_cut_is_kept_nowhere_and_its_ffmpeg_goes_with_its_reader(music, tmp_path, monkeypatch):
    """The header is the cut's own size, ffmpeg not started for it; ffmpeg starts at the first samples asked and is
    stopped when the reader leaves. From a second: ffmpeg's seek before its input gives the frames after that one
    exactly — an MP3's first ~70 ms there its decoder starting, the rest the whole decode's samples."""
    from streaming import transcode
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    started = []
    real = transcode._Piped
    monkeypatch.setattr(transcode, "_Piped", lambda cmd: started.append(real(cmd)) or started[-1])
    mp3 = str(music / "a.mp3")
    frames = transcode._kind(mp3).frames
    started.clear()
    with transcode.wav_stream(mp3, 0.0) as (at, size, pieces):
        assert size == 44 + frames * 8 and from_second.stream_format(next(pieces)) == ("wav", RATE, 2, 32)
        assert started == []
        next(pieces)
        assert len(started) == 1 and started[0].proc.poll() is None           # decoding, its reader gone next
    assert started[0].proc.poll() is not None
    with transcode.wav_stream(mp3, 0.0) as (_at, _size, pieces):
        whole = b"".join(pieces)
    skip = round(7.3 * RATE)
    with transcode.wav_stream(mp3, 7.3) as (at, size, pieces):
        part = b"".join(pieces)
    assert at == skip / RATE and size == len(part) == 44 + (frames - skip) * 8 and len(whole) == 44 + frames * 8
    warm = 4096 * 8
    assert part[44 + warm:] == whole[44 + skip * 8 + warm:]
    assert not (tmp_path / "cache").exists() or not list((tmp_path / "cache").iterdir())


def test_a_wav_cuts_frames_are_counted_by_one_decode_whoever_asks_together(music, monkeypatch):
    """The lane, a HEAD and a GET of a backend just restarted ask one file together: one probe runs, the others
    wait for its answer."""
    import threading
    from streaming import transcode
    monkeypatch.setattr(transcode, "_kinds", {})
    gate, probes = threading.Event(), []
    real = transcode._probe

    def slow(path):
        probes.append(path)
        gate.wait(10)
        return real(path)
    monkeypatch.setattr(transcode, "_probe", slow)
    mp3 = str(music / "a.mp3")
    found = []
    askers = [threading.Thread(target=lambda: found.append(transcode._kind(mp3))) for _ in range(3)]
    for t in askers:
        t.start()
    assert _wait(lambda: len(probes) == 1)
    gate.set()
    for t in askers:
        t.join(30)
    assert probes == [mp3] and len(found) == 3 and len(set(found)) == 1 and found[0].kind == "float"


def test_a_wav_cuts_ffmpeg_that_writes_nothing_is_stopped(tmp_path, monkeypatch):
    """A source that gives nothing (a stalled share; here a pipe nobody writes): the read of ffmpeg ends at the
    stall's deadline, ffmpeg stopped — a proxy thread is not held for good."""
    from streaming import transcode
    monkeypatch.setattr(transcode, "_STALL_S", 0.5)
    started = []
    real = transcode._Piped
    monkeypatch.setattr(transcode, "_Piped", lambda cmd: started.append(real(cmd)) or started[-1])
    fifo = tmp_path / "stalled.mp3"
    os.mkfifo(fifo)
    monkeypatch.setitem(transcode._kinds, (str(fifo), os.path.getmtime(fifo)),
                        transcode._Kind("float", RATE, 2, 2 * RATE))
    with transcode.wav_stream(str(fifo), 0.0) as (_at, _size, pieces):
        next(pieces)
        with pytest.raises(RuntimeError, match="wrote nothing"):
            next(pieces)
    assert started and started[0].proc.poll() is not None


def test_a_wav_cuts_shortfall_up_to_a_second_is_made_up_with_silence(music, monkeypatch, caplog):
    """ffmpeg giving fewer frames than the count (a decoder whose seek was not read): up to a second the stream is
    made up with silence to its header's size, said; past a second it is an error."""
    import logging
    from streaming import transcode
    caplog.set_level(logging.WARNING, logger="streaming.transcode")
    mp3 = str(music / "a.mp3")
    found = transcode._kind(mp3)
    key = (mp3, os.path.getmtime(mp3))
    monkeypatch.setitem(transcode._kinds, key, found._replace(frames=found.frames + 1000))
    with transcode.wav_stream(mp3, 0.0) as (_at, size, pieces):
        body = b"".join(pieces)
    assert len(body) == size == 44 + (found.frames + 1000) * 8 and body[-1000 * 8:] == bytes(1000 * 8)
    assert "1000 frames fewer" in caplog.text
    monkeypatch.setitem(transcode._kinds, key, found._replace(frames=found.frames + 2 * RATE))
    with transcode.wav_stream(mp3, 0.0) as (_at, _size, pieces):
        with pytest.raises(RuntimeError, match="the header names"):
            b"".join(pieces)


def test_one_files_probe_does_not_hold_anothers(music, sources, monkeypatch):
    """A probe in flight (a decode: tens of seconds an hour of MP3 on a Pi) holds the askers of that file alone."""
    import threading
    from streaming import transcode
    monkeypatch.setattr(transcode, "_kinds", {})
    gate = threading.Event()
    real = transcode._probe
    mp3 = str(music / "a.mp3")
    monkeypatch.setattr(transcode, "_probe", lambda path: (gate.wait(10) if path == mp3 else None, real(path))[1])
    held = threading.Thread(target=transcode._kind, args=(mp3,))
    held.start()
    assert _wait(lambda: (mp3, os.path.getmtime(mp3)) in transcode._probing)
    assert transcode._kind(str(sources / "float.wav")).kind == "float"         # not behind the held one
    gate.set()
    held.join(30)
    assert transcode._known_kind(mp3) == "float" and transcode._probing == {}


def test_a_lossy_file_too_long_for_a_wav_goes_as_it_is(proxy, music, monkeypatch):
    """Past what RIFF's sizes hold (~3.4 h of float stereo): the file itself goes, handed at once, and its seek is
    refused in words — it does not begin at a second."""
    from streaming import transcode
    monkeypatch.setattr(transcode, "_kinds", {})
    monkeypatch.setattr(transcode, "_WAV_DATA_MAX", 1000)
    mp3 = str(music / "a.mp3")
    assert transcode.cut_path(mp3, 0.0, None, {}) == mp3
    assert transcode.cut_cached(mp3, 0.0, None) and not transcode.cut_begins(mp3)
    assert proxy.begins(proxy.register_file(mp3, "audio/mpeg", start=0.0, end=None)) is False


def test_a_wav_cut_past_its_end_does_not_begin_and_a_gone_source_is_looked_for(proxy, music, tmp_path, monkeypatch):
    """A second at or past its last frame is no opening of it (NoBegin, as a WAV file's own); a source gone from
    disk sends the node to look at its folder, as a file's own opening does."""
    from streaming import proxy as proxy_mod
    mp3 = tmp_path / "gone.mp3"
    mp3.write_bytes((music / "a.mp3").read_bytes())
    tok = proxy.register_file(str(mp3), "audio/mpeg", start=0.0, end=None)
    with pytest.raises(NoBegin):
        proxy.prepare_begin(tok, 13)
    assert proxy.prepare_begin(tok, 11.5) == pytest.approx(11.5, abs=1 / RATE)
    looked = []
    monkeypatch.setattr(proxy_mod, "_library_file", lambda path, missing: looked.append((path, missing)))
    mp3.unlink()
    status, _headers, _body = Reader()._ask(stream_url(proxy.file_url(tok)))
    assert status == 500 and looked == [(str(mp3), True)]


def test_a_consumer_outside_the_stream_contract_gets_a_lossy_files_whole_cut_as_a_flac(proxy, music, tmp_path,
                                                                                      monkeypatch):
    """A renderer handed a lossy file's CUE image of one track — a cut [0, its end) asked outside the contract —
    gets the FLAC cut DLNA and the browser share, never the WAV served under the contract alone."""
    from streaming import transcode
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    tok = proxy.register_file(str(music / "a.mp3"), "audio/mpeg", start=0.0, end=None)
    path, mime, size = proxy.materialize_file(tok, None)
    assert mime == "audio/flac" and open(path, "rb").read(4) == b"fLaC" and size == os.path.getsize(path)


def test_a_file_that_is_no_flac_is_handed_to_an_hqplayer_elsewhere_as_its_cut_from_its_add(
        fake, listens, monkeypatch, music, proxy):
    """An MP3 and a WAV for an HQPlayer on another machine: the cut of all of the file — the MP3 a plain WAV of
    float samples, the 16-bit WAV a FLAC — at the add (its HEAD), from its top, and from a second by the cut's
    own bytes. A FLAC goes as it is."""
    from playback import manager as manager_mod
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(settings, "music_library_path", str(music))
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    fake.world.parked.add("media-proxy")
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/a.mp3", 1, fmt="MP3"), _item("E:/Music/a.wav", 2, fmt="WAV"),
                       _item("E:/Music/a.flac", 3)])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    fake.length = 12
    b = _attach(mgr)
    try:
        cut = proxy.file_token(str(music / "a.mp3"), 0.0, None)
        assert fake.playlist == [stream_url(proxy.file_url(cut)),
                                 stream_url(proxy.file_url(proxy.file_token(str(music / "a.wav"), 0.0, None))),
                                 stream_url(proxy.file_url(proxy.file_token(str(music / "a.flac"))))]
        assert Reader()._ask(fake.playlist[0], "HEAD")[1]["Content-Type"] == "audio/wav"
        whole = Reader().play(fake.playlist[0]).fed
        assert from_second.stream_format(whole[:44]) == ("wav", RATE, 2, 32)
        assert _pcm(Reader().play(fake.playlist[1]).fed) == _pcm((music / "a.flac").read_bytes())   # lossless
        assert Reader().play(fake.playlist[2]).fed == (music / "a.flac").read_bytes()
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 2.0
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
        n = len(fake.commands)
        assert b.seek(7)
        assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {cut: 7.0}
        status, headers, body = Reader()._ask(fake.playlist[0])
        assert headers["Content-Type"] == "audio/wav" and proxy.hits(cut)[-1]["begin"] == 7.0
        assert len(body) == len(whole) - 7 * RATE * 8                    # the cut's own frames, to the frame...
        assert body[44 + 4096 * 8:] == whole[44 + (7 * RATE + 4096) * 8:]    # ...past the MP3 decoder's start
    finally:
        fake.world.settle()
        b.shutdown()


def test_what_an_hqplayer_is_handed_of_a_file_by_its_format_and_where_it_runs(monkeypatch):
    mp3 = {"kind": "file", "path": "E:/Music/a.mp3", "format": "MP3"}
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    assert hb.as_handed(mp3) == {**mp3, "cue_start": 0.0, "cue_end": None}
    for fmt in ("WAV", "AIFF", "APE", "WV", "TTA", "OGG"):
        assert hb.as_handed({**mp3, "format": fmt})["cue_start"] == 0.0
    for fmt in ("FLAC", "DSF", "DFF", "M4A", None):                     # as they are; an m4a by its own road
        assert hb.as_handed({**mp3, "format": fmt}) == {**mp3, "format": fmt}
    slice_ = {**mp3, "cue_start": 12.5, "cue_end": 200.0}
    assert hb.as_handed(slice_) is slice_                               # a CUE slice is a cut already
    assert hb.as_handed({"kind": "proxy", "token": "t"}) == {"kind": "proxy", "token": "t"}
    monkeypatch.setattr(hb, "_stream_mode", lambda: False)
    assert hb.as_handed(mp3) is mp3                                     # on this machine it opens the file itself


def test_the_lane_makes_the_cut_before_such_a_file_is_handed(fake, monkeypatch, music, proxy):
    """Not known yet, the cut is the lane's — the slot is pending it, as a CUE slice's is, and the start of it
    waits as a start waits for bytes still to come; once its frames are counted, the file is handed at once."""
    from playback import substitute
    from streaming import transcode
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(settings, "music_library_path", str(music))
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    monkeypatch.setattr(transcode, "_kinds", {})                        # no probe of this process learnt it
    fake.world.parked.add("media-proxy")
    item = _item("E:/Music/a.mp3", 1, fmt="MP3")
    assert substitute._prepared(item, None) == {
        "kind": "pending", "prepare": "cut", "file": {**item.source, "cue_start": 0.0, "cue_end": None}}
    assert substitute._prepared(_item("E:/Music/a.flac", 3), None) is None
    transcode.cut_path(str(music / "a.mp3"), 0.0, None, {})
    assert substitute._prepared(item, None) is None                     # its frames counted: handed at once
    assert hb._way_in(item)["cue_start"] == 0.0
    monkeypatch.setattr(hb, "_stream_mode", lambda: False)
    assert substitute._prepared(_item("E:/Music/a.wav", 2, fmt="WAV"), None) is None


def test_a_seek_in_a_file_handed_as_it_is_where_its_cut_failed_is_refused_in_words(
        fake, listens, monkeypatch, music, proxy):
    """The cut could not be made: HQPlayer holds the MP3 itself, under the contract — a stream that does not
    begin at a second. No word is set for it (its opening would be answered an error): the seek is refused."""
    from playback import manager as manager_mod
    from streaming import transcode
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(settings, "music_library_path", str(music))
    monkeypatch.setattr(streaming_service, "_proxy", proxy)
    fake.world.parked.add("media-proxy")

    def no_cut(*a, **k):
        raise OSError("no cut")
    monkeypatch.setattr(transcode, "cut_path", no_cut)
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/a.mp3", 1, fmt="MP3")])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    fake.length = 12
    b = _attach(mgr)
    try:
        raw = proxy.file_token(str(music / "a.mp3"))
        assert fake.playlist == [stream_url(proxy.file_url(raw))] and proxy.begins(raw) is False
        # the slot is that stream to every word about it: the mirror stands, its token is the file's
        assert b._first_divergence([{"uri": fake.playlist[0]}], b._layout().handed) is None
        assert b._stream_token(mgr.queue.item_at(1)) == raw
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 2.0
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
        n = len(fake.commands)
        assert not b.seek(7)
        assert _sent(fake, n) == [] and proxy._begin == {} and "cannot be played from a second" in b.refusal()
        # ...and in the command sequence itself, of what HQPlayer holds — the road a seek takes while HQPlayer
        # still opens the node's start, too
        b._local.unsought = None
        assert b._begins_nowhere(raw, 7) and b._local.unsought == "this stream cannot be played from a second"
        b._aims(hb.Entry(1), raw, None)
        with fake._lock:
            fake.opening = 10 ** 6
        b._watch("play", slot=1)
        n = len(fake.commands)
        assert not b._cmd(lambda h: None if b._seek_on(h, 7) else "refused") is None
        assert _sent(fake, n) == [] and proxy._begin == {}
    finally:
        fake.world.settle()
        b.shutdown()


def test_the_loading_slot_is_the_newest_starts(streamed, fake, music):
    """A sought pause resumed while HQPlayer builds, then a tap on another track: the slot of the pause loads no
    more."""
    mgr, b, proxy = streamed
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    assert b.seek(7)
    _builds_from_a_pause(fake, 10 ** 6)                                 # it builds for as long as the test looks
    assert b.play() and b._restart == (mgr.queue.item_at(2), 7)
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "loading"
                    and mgr._latest_status.get("track_index") == 2)
    assert b.select(3, mgr.queue.item_at(3).track_id)
    assert b._restart is None                                           # HQPlayer rested stopped, not paused


def test_a_start_hqplayer_refuses_from_a_pause_leaves_no_slot_loading(streamed, fake, music):
    mgr, b, proxy = streamed
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    seen = []
    plain = fake._dispatch

    def answers(cmd, attrs):
        if cmd == "SelectTrack":
            seen.append(b._restart)
            return '<SelectTrack result="Error">Failed</SelectTrack>'
        return plain(cmd, attrs)
    fake._dispatch = answers
    assert not b.select(3, mgr.queue.item_at(3).track_id)
    assert seen == [(mgr.queue.item_at(3), 0)] and b._restart is None


def test_a_seek_while_hqplayer_builds_a_start_sends_no_second_stop(streamed, fake, music):
    """Resting stopped inside the node's own start (a build): the seek moves that start's second — SelectTrack
    and Play again, no Stop, which would end the start's attempt as the owner's word."""
    mgr, b, proxy = streamed
    assert b.stop() and _wait(lambda: fake.state == int(PlaybackState.STOPPED))
    with fake._lock:
        fake.cuda_polls = 10 ** 6
    assert b.select(3, mgr.queue.item_at(3).track_id)
    n = len(fake.commands)
    assert b.seek(5)
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {_token(proxy, music, "03"): 5.0}


def test_a_take_is_read_from_a_second_only_by_the_opening_that_carried_its_word(streamed, fake, music):
    """The word spent by an opening that failed, HQPlayer opens the entry again from its top (the start's own
    Play, read 2026-12-01): that take is the track's from its top, never read at the second."""
    mgr, b, proxy = streamed
    assert b.seek(7)
    assert b._begun is not None and b._begun.served(proxy.opened(b._begun.token)) is None
    with fake.world.stepping():                                         # no answer is read in between
        fake.world.rest()                                               # ...nor by the pass the start woke
        _opens(fake, 2)                                                 # the word's opening
        _opens(fake, 2)                                                 # ...and one from the top after it
    assert _read_on(fake, lambda: b._begun is None)
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and mgr._latest_status.get("position", 99) < 6)


def test_a_bound_take_is_not_ended_by_another_opening_of_its_url(streamed, fake, music):
    """The same file queued again (one URL): HQPlayer's probe of the new entry at its add opens the stream from its
    top while the take from a second plays — that take goes on at its second, ended by its own serial alone."""
    mgr, b, proxy = streamed
    mgr.queue.item_at(2).duration_seconds = 12.0
    _hqplayer_opens(fake)
    with fake._lock:
        fake.length = 5
    assert b.seek(7)
    assert _read_on(fake, lambda: b._begun is not None and b._begun.bound
                    and mgr._latest_status.get("position", 0) >= 8)
    _opens(fake, 2)                                                     # the twin's add: a GET from the top
    assert proxy.opened(_token(proxy, music, "02"))[1] == 0.0
    assert _read_on(fake, lambda: mgr._latest_status.get("position", 0) >= 9)
    assert b._begun is not None and mgr._latest_status["length"] == 12.0


def test_a_take_from_a_second_reads_its_slots_length(streamed, fake, music):
    """HQPlayer's length after an opening from a second is that stream's for a FLAC, but the entry's from its add
    for a DSF or a WAV (2026-11-30, 12-01): the take reads the track's own length, the slot's."""
    mgr, b, proxy = streamed
    slot = mgr.queue.item_at(2)
    slot.duration_seconds = 12.0
    _hqplayer_opens(fake)
    with fake._lock:
        fake.length = 12                                                # the entry's length from its add
    assert b.seek(7)
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                    and mgr._latest_status.get("position", 0) >= 8)
    assert mgr._latest_status["length"] == 12.0


def test_a_file_hqplayer_opens_by_path_is_sought_as_before(fake, listens, monkeypatch):
    from playback import manager as manager_mod
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2)])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 2.0
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
        n = len(fake.commands)
        assert b.seek(7)
        assert _sent(fake, n) == ["Seek"] and b._begun is None
    finally:
        fake.world.settle()
        b.shutdown()


def test_the_same_file_at_two_slots_the_second_is_spent_by_the_one_started(streamed, fake, music):
    """One URL at two entries of HQPlayer's playlist. HQPlayer's own advance onto the other, between the proxy's
    word and the start, would open that one from the second: there HQPlayer is stopped first — stopped, it opens
    nothing by itself — and its advance onto the other, after the take, plays it from its top."""
    mgr, b, proxy = streamed
    tok = _token(proxy, music, "01")
    assert fake.playlist[0] == fake.playlist[3]
    with fake._lock:
        fake.track = 1
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 1)
    n = len(fake.commands)
    assert b.seek(7)
    assert _sent(fake, n) == ["Stop", "SelectTrack", "Play"]
    assert [a for c, a in fake.commands[n:] if c == "SelectTrack"] == [{"index": "1"}]
    source = (music / "01.flac").read_bytes()
    started = Reader()._ask(fake.playlist[0])[2]                        # the started entry's own opening
    assert len(started) < len(source) and proxy.hits(tok)[-1]["begin"] > 6.8
    assert Reader().play(fake.playlist[3]).fed == source                # its twin, later: the whole file


def test_a_seek_on_a_slot_queued_once_sends_no_stop(streamed, fake, music):
    mgr, b, proxy = streamed
    n = len(fake.commands)
    assert b.seek(7) and "Stop" not in _sent(fake, n)


def test_an_entry_of_ours_handed_before_the_contract_is_a_divergence(streamed, fake, music):
    mgr, b, proxy = streamed
    layout = b._layout()
    kept = [{"uri": uri} for uri in fake.playlist]
    assert b._first_divergence(kept, layout.handed) is None
    kept[1] = {"uri": proxy.file_url(_token(proxy, music, "02"))}       # a playlist kept from an earlier release
    assert b._first_divergence(kept, layout.handed) == 2


def test_a_take_found_playing_at_an_attach_is_read_for_the_second_it_began_at(streamed, fake, music):
    """The node restarted under a take a start at a second had made: nothing of it is remembered — the stream's
    own header says 12 s from its top, HQPlayer says the stream it reads is 5 s long."""
    mgr, b, proxy = streamed
    b.shutdown()
    with proxy._lock:
        proxy._files.clear()                                            # a new process: nothing registered yet
    with fake._lock:
        fake.length, fake.position = 5, 1.0
    again = _attach(mgr)
    try:
        assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                        and mgr._latest_status.get("position", 0) >= 8)
        assert mgr._latest_status["length"] == 12 and again._begun.second == pytest.approx(7, abs=0.01)
    finally:
        fake.world.settle()
        again.shutdown()


def test_a_take_found_playing_from_its_top_is_read_as_it_stands(streamed, fake, music):
    mgr, b, proxy = streamed
    b.shutdown()
    again = _attach(mgr)
    try:
        assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 2
                        and mgr._latest_status.get("state") == "playing")
        assert mgr._latest_status["length"] == 12 and again._begun is None
    finally:
        fake.world.settle()
        again.shutdown()


def _status(state, track, uri, serial, position=1.0, length=5.0) -> TrackStatus:
    status = TrackStatus(state=state, track_index=track, track_id="", position=position, length=length, volume=0)
    status.uri, status.track_serial = uri, serial
    return status


def test_the_take_a_start_made_is_the_first_read_after_it_went_and_ends_with_the_take():
    mine, other = "http://h:1/stream/file/TOKEN", "http://h:1/stream/file/OTHER"
    playing, stopped = PlaybackState.PLAYING, PlaybackState.STOPPED
    begun = hb._Begun("TOKEN", 2, 7.0, after=4)
    assert begun.reads(_status(playing, 2, mine, 4)) is None            # the start has not gone
    begun.sent = True
    assert begun.reads(_status(playing, 2, mine, 4)) is None            # the take before it, still answering
    assert begun.reads(_status(stopped, 0, "", 4)) is None              # HQPlayer builds, on no entry
    assert begun.reads(_status(playing, 2, "http://h:1/file/TOKEN", 5)) is None     # opened with its length told
    assert begun.reads(_status(playing, 0, mine, 5, position=0.0, length=0.0)) is True      # its opening answer
    assert begun.reads(_status(PlaybackState.PAUSED, 2, mine, 5, position=3.0)) is True
    assert begun.reads(_status(stopped, 2, mine, 5, position=0.0)) is None          # stopped on it: nothing to add
    # HQPlayer's own Next: the next entry's URI and take over this take's index, length and position running on
    assert begun.reads(_status(playing, 2, other, 6, position=3.2)) is True
    assert begun.reads(_status(playing, 3, other, 6, position=0.0, length=9.0)) is False    # the next entry's own
    again = hb._Begun("TOKEN", 2, 7.0, after=4)
    again.sent = True
    assert again.reads(_status(playing, 2, mine, 5, position=3.0)) is True
    assert again.reads(_status(playing, 2, mine, 6, position=0.0)) is False         # the entry started again
    older = hb._Begun("TOKEN", 2, 7.0, after=None)                      # HQPlayer 5 names no take
    older.sent = True
    assert older.reads(_status(playing, 2, mine, None)) is True
    assert older.reads(_status(playing, 3, other, None)) is False


def test_the_take_is_told_in_transit_at_its_place_as_the_playlist_stands_now():
    """A slot removed before the playing one moves its entry up under the take: the answers in transit carry the
    index it has now, not the one it was started at."""
    mine, other = "http://h:1/stream/file/TOKEN", "http://h:1/stream/file/OTHER"
    begun = hb._Begun("TOKEN", 3, 120.0, after=4)
    begun.sent = True
    assert begun.reads(_status(PlaybackState.PLAYING, 3, mine, 5, position=10.0)) is True
    assert begun.reads(_status(PlaybackState.PLAYING, 2, mine, 5, position=11.0)) is True
    assert begun.reads(_status(PlaybackState.PLAYING, 2, other, 6, position=11.5)) is True
    assert begun.reads(_status(PlaybackState.PLAYING, 3, other, 6, position=0.5)) is False


def test_a_stream_urls_token_is_cut_in_what_is_logged_and_sent_for_support():
    from hqplayer_client import redact_uri
    from playback import hqp_diagnostics as diag
    url = stream_url("http://127.0.0.1:8830/file/AbCdEfGhIjKlMnOpQrSt")
    assert "GhIjKlMnOpQrSt" not in redact_uri(url) and redact_uri(url).startswith("http://127.0.0.1:8830/stream/file/")
    said = diag.redact_text(f'Failed to open "{url}"')
    assert "GhIjKlMnOpQrSt" not in said and "/stream/file/" in said
    assert redact_uri(url) != redact_uri(stream_url("http://127.0.0.1:8830/preview/AbCdEfGhIjKlMnOpQrSt"))


@pytest.mark.parametrize("position, length", [(0.0, 5.0), (0.0, 9.0), (4.0, 9.0)])
def test_another_take_at_the_same_place_is_no_reading_of_the_take_before(position, length):
    """The next take at the same index — another album's first track, an entry moved up by a removal, another
    controller's: only an answer that carries this take's own length, its position running on, is in transit."""
    begun = hb._Begun("TOKEN", 1, 7.0, after=4)
    begun.sent = True
    assert begun.reads(_status(PlaybackState.PLAYING, 1, "http://h:1/stream/file/TOKEN", 5, position=3.0)) is True
    nxt = _status(PlaybackState.PLAYING, 1, "file:///E:/Music/B/01.flac", 6, position=position, length=length)
    assert begun.reads(nxt) is False


def test_a_source_that_does_not_begin_at_a_second_is_not_sought(fake, listens, monkeypatch, tmp_path):
    from playback import manager as manager_mod
    monkeypatch.setattr(hb, "_stream_mode", lambda: True)
    monkeypatch.setattr(settings, "music_library_path", str(tmp_path))
    (tmp_path / "a.dff").write_bytes(b"FRM8" + bytes(5000))
    mgr = PlaybackManager()
    mgr.queue.replace([_item("E:/Music/a.dff", 1, fmt="DFF")])
    monkeypatch.setattr(manager_mod, "manager", mgr)
    b = _attach(mgr)
    try:
        with fake._lock:
            fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 2.0
        assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing")
        n = len(fake.commands)
        assert not b.seek(7) and _sent(fake, n) == []
        assert "cannot be played from a second" in b.refusal()
    finally:
        fake.world.settle()
        b.shutdown()
