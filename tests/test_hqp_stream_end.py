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
import struct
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
from streaming.proxy import MIME_BY_FORMAT, MediaProxy, NoBegin, stream_url, under_contract  # noqa: E402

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
    assert proxy.prepare_begin(tok, 7) == 7.0                   # made before the opening, off HQPlayer's wait
    assert Reader()._ask(url, "HEAD")[1]["Content-Type"] == "audio/mpeg"
    proxy.begin_at(tok, 7)
    # the HEAD before that opening's GET names the type the GET will carry — and outside the contract, the file's
    assert Reader()._ask(url, "HEAD")[1]["Content-Type"] == "audio/flac"
    assert Reader()._ask(proxy.file_url(tok), "HEAD")[1]["Content-Type"] == "audio/mpeg"
    status, headers, body = Reader()._ask(url)
    assert status == 200 and headers["Content-Type"] == "audio/flac" and body[:4] == b"fLaC"
    assert proxy.hits(tok)[-1]["begin"] == 7.0
    assert len(_pcm(body)) == pytest.approx(5 * RATE * 4, abs=RATE * 4 * 0.2)       # the last five seconds
    wav = proxy.register_file(str(music / "a.wav"), "audio/wav")
    proxy.begin_at(wav, 7)
    lossless = Reader()._ask(stream_url(proxy.file_url(wav)))[2]
    assert _pcm(lossless) == _pcm((music / "a.flac").read_bytes())[7 * RATE * 4:]    # PCM: the same samples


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
    assert status == 200 and "Content-Length" not in headers and 2.5 - 4096 * 8 / rate < began <= 2.5
    assert body[92:] == source[92 + skipped * 8192:] and body[:4] == b"DSD "       # its own blocks from that one
    assert from_second.own_seconds(lambda o, n: body[o:o + n]) == pytest.approx(4 - began)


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


# ---- HqpBackend: a start at a second on a streamed slot -------------------------

pytest.importorskip("sqlalchemy")

from test_hqp_backend import (FakeHqp, _attach, _item, _listened, _queue_stays_in_memory,  # noqa: F401,E402
                              _read_on, _wait, fake, listens)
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
    assert b.seek(7)
    with fake._lock:
        fake.length = 5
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
    assert proxy._begin == {} and b._begun is None


def test_a_start_hqplayer_refuses_leaves_no_second_behind(streamed, fake, music):
    mgr, b, proxy = streamed
    fake.replies["SelectTrack"] = '<SelectTrack result="Error">Failed</SelectTrack>'
    assert not b.seek(7)
    assert proxy._begin == {} and b._begun is None


def test_a_seek_while_paused_on_a_stream_is_owed_to_the_play_that_resumes_it(streamed, fake, listens, music):
    """Nothing is sent while it rests paused — a Stop would end the listen: the take reads at the second sought,
    and the Play opens the entry anew there. One listen of the track."""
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
    assert b.play()
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {tok: 8.0} and b._owed is None
    with fake._lock:
        fake.length = 4
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "playing"
                    and mgr._latest_status.get("position", 0) >= 9)
    assert _read_on(fake, lambda: fake.track == 3)
    assert _wait(lambda: _listened(writes) != [])
    assert [track for track, _ in _listened(writes)] == ["track-2"]


def test_the_play_that_resumes_a_sought_pause_sends_no_stop_for_a_file_queued_twice(streamed, fake, music):
    """Paused, HQPlayer moves on to no other entry by itself: the Stop that guards a twin's opening would only end
    the listen."""
    mgr, b, proxy = streamed
    with fake._lock:
        fake.track = 1                                                  # slot 1: the file slot 4 holds too
    assert _read_on(fake, lambda: mgr._latest_status.get("track_index") == 1)
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    assert b.seek(7)
    n = len(fake.commands)
    assert b.play()
    assert _sent(fake, n) == ["SelectTrack", "Play"] and proxy._begin == {_token(proxy, music, "01"): 7.0}


def test_a_sought_pause_is_resumed_from_its_second_off_the_mirror_too(streamed, fake, music):
    """A playlist the queue's edits left no mirror: the Play is a press's — the entry opened anew all the same."""
    mgr, b, proxy = streamed
    assert b.pause() and _wait(lambda: fake.state == int(PlaybackState.PAUSED))
    assert _read_on(fake, lambda: mgr._latest_status.get("state") == "paused")
    assert b.seek(7)
    b._mirror = "drift"
    n = len(fake.commands)
    assert b.play()
    assert _sent(fake, n)[:2] == ["SelectTrack", "Play"] and proxy._begin == {_token(proxy, music, "02"): 7.0}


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
