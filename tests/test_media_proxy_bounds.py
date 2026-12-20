"""What the media proxy holds for a connection it does not know (streaming/
proxy.py, transcode.py): a request line and headers within a read timeout,
an answer that waits for its consumer as long as it takes, so many
connections at once, a record of requests for tokens it does not hold kept
apart and cut short, a span served from the buffer itself, so many encodes
at once with a fixed set of locks, and a token named in a log by its prefix."""

import hashlib
import logging
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from streaming import proxy as proxy_mod  # noqa: E402
from streaming import transcode  # noqa: E402
from streaming.base import FetchedAudio, ProviderManifest, StreamProvider, TrackQuery  # noqa: E402
from streaming.proxy import MediaProxy  # noqa: E402



def _mint_all(proxy, pairs):
    """Tokens for (query, chain) pairs, as the fetch lane's queue side mints
    them: nothing fetched until a slot wants it or a consumer waits on it."""
    return [proxy.mint(q, chain) for q, chain in pairs]

@pytest.fixture
def started():
    """A started proxy on loopback, and its port; shut down after."""
    servers = []

    def start():
        p = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k", bind_host="127.0.0.1")
        p.start()
        servers.append(p)
        return p, p._httpd.server_address[1]
    yield start
    for p in servers:
        p._httpd.shutdown()
        p._httpd.server_close()


def _idle(port: int) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", port))
    s.settimeout(3)
    return s


def _closed_within(s: socket.socket, seconds: float) -> bool:
    s.settimeout(seconds)
    try:
        return s.recv(1) == b""
    except (socket.timeout, TimeoutError):
        return False
    except ConnectionResetError:
        return True


def _closed(s: socket.socket) -> bool:
    """Closed by the proxy: the close is the event, the bound only a guard."""
    return _closed_within(s, 10)


@pytest.fixture
def held(monkeypatch):
    """The connections the proxy holds, by its own count (_BoundedServer's
    _by_address), waited for as its accept and its release move it — a
    connection is the proxy's once it says so, never after a sleep.
    `held(proxy, n, address)` returns once it holds n from that address
    (from all of them without one)."""
    moved = threading.Condition()
    server = proxy_mod._BoundedServer
    for name in ("process_request", "_release"):
        def said(self, *args, _real=getattr(server, name)):
            try:
                return _real(self, *args)
            finally:
                with moved:
                    moved.notify_all()
        monkeypatch.setattr(server, name, said)

    def until(proxy, n, address=None):
        def count():
            with proxy._httpd._lock:
                by = proxy._httpd._by_address
                return by.get(address, 0) if address else sum(by.values())
        with moved:
            assert moved.wait_for(lambda: count() == n, 10), f"the proxy holds {count()}, not {n}"
    return until


def test_a_request_that_does_not_arrive_is_let_go_and_an_answer_waits_for_its_reader(
        started, tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_REQUEST_READ_S", 0.3)
    monkeypatch.setattr(proxy_mod, "_REQUEST_HEAD_S", 0.5)
    proxy, port = started()
    assert _closed_within(_idle(port), 2.0)
    # once the request is in, the answer waits as long as its reader does —
    # past the head's deadline too
    track = tmp_path / "t.flac"
    track.write_bytes(b"y" * (4 << 20))
    tok = proxy.register_file(str(track), "audio/flac")
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/file/{tok}", timeout=5) as r:
        first = r.read(1024)
        time.sleep(1.0)
        assert len(first) + len(r.read()) == 4 << 20


def test_connections_past_the_cap_are_closed_as_they_arrive(started, held, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_CONNECTIONS", 3)
    monkeypatch.setattr(proxy_mod, "_REQUEST_READ_S", 5.0)
    proxy, port = started()
    idle = [_idle(port) for _ in range(3)]
    held(proxy, 3)
    assert _closed(_idle(port))
    for s in idle:
        s.close()
    held(proxy, 0)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/file/unknown", timeout=3)
    assert e.value.code == 404


def test_requests_for_tokens_the_proxy_does_not_hold_push_no_live_record_out(started, tmp_path):
    proxy, port = started()
    track = tmp_path / "t.flac"
    track.write_bytes(b"z" * 1000)
    tok = proxy.register_file(str(track), "audio/flac")
    urllib.request.urlopen(f"http://127.0.0.1:{port}/file/{tok}", timeout=5).read()
    for i in range(proxy_mod._HIT_TOKENS + 20):
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/file/stray{i}{'x' * 200}", timeout=5)
    assert [h["status"] for h in proxy.hits(tok)] == [200]
    assert len(proxy._stray_hits) <= proxy_mod._STRAY_TOKENS
    assert max(len(t) for t in proxy._stray_hits) <= proxy_mod._TOKEN_KEPT
    assert proxy.hits(f"stray{proxy_mod._HIT_TOKENS + 19}{'x' * 200}")[-1]["status"] == 404


class _Instant(StreamProvider):
    manifest = ProviderManifest(id="stub", name="Stub", kind="direct_url", lossless=True)

    def fetch(self, query):
        return FetchedAudio(data=bytes(range(256)) * 4096, mime="audio/flac", lossless=True)


def test_a_span_of_a_buffer_is_sent_from_the_buffer_itself(started):
    proxy, port = started()
    tok = _mint_all(proxy, [(TrackQuery(artist="A", title="t", album="B", duration=60.0,
                                           track_id="id-t"), [(_Instant(), None)])])[0]
    proxy.wait_ready(tok, timeout=5)
    handler = proxy._httpd.RequestHandlerClass
    written = []
    real = handler._write

    def recording(self, data):
        written.append(type(data))
        return real(self, data)
    handler._write = recording
    req = urllib.request.Request(f"http://127.0.0.1:{port}/preview/{tok}",
                                 headers={"Range": "bytes=1000-200999"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 206 and len(r.read()) == 200000
    assert written == [memoryview]


def test_encodes_run_so_many_at_once_with_a_fixed_set_of_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path)
    moved = threading.Condition()
    running, peak, turned_back, let_go = [0], [0], [0], [False]

    class Bound:
        """A family's bound as transcode holds it, saying when it turns an
        encode back: the bound reached, whatever the machine's pace."""
        def __init__(self, real):
            self.real = real

        def __enter__(self):
            if not self.real.acquire(blocking=False):
                with moved:
                    turned_back[0] += 1
                    moved.notify_all()
                self.real.acquire()

        def __exit__(self, *exc):
            self.real.release()
    monkeypatch.setattr(transcode, "_encodes", {f: Bound(s) for f, s in transcode._encodes.items()})

    def encode(args_in, out_args, out_path, stdin_bytes):
        # each held until one past the bound was turned back
        with moved:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            moved.notify_all()
            moved.wait_for(lambda: let_go[0], 10)
        out_path.write_bytes(b"opus")
        with moved:
            running[0] -= 1

    def at_most_so_many(threads):
        peak[0], turned_back[0], let_go[0] = 0, 0, False
        for t in threads:
            t.start()
        with moved:
            assert moved.wait_for(lambda: turned_back[0] and running[0] == transcode.ENCODES, 10), (
                running, turned_back)
            let_go[0] = True
            moved.notify_all()
        for t in threads:
            t.join(10)
        assert not any(t.is_alive() for t in threads) and peak[0] == transcode.ENCODES
    monkeypatch.setattr(transcode, "run_ffmpeg", encode)
    # one buffer at eight offsets a request names, as a token holder may ask
    at_most_so_many([threading.Thread(target=transcode.opus_path_for_bytes, args=("tok", b"pcm", "opus_96", ss))
                     for ss in range(8)])
    # and eight whole files asked for lossless, as the same holder may
    files = []
    for i in range(8):
        files.append(tmp_path / f"t{i}.dsf")
        files[-1].write_bytes(b"dsd")
    at_most_so_many([threading.Thread(target=transcode.flac_path_for_file, args=(str(f),)) for f in files])
    for i in range(200):
        for family in transcode._key_locks:
            transcode._key_lock(hashlib.sha1(f"track {i}".encode()).hexdigest(), family)
    assert {len(stripes) for stripes in transcode._key_locks.values()} == {transcode._KEY_STRIPES}


def test_a_lossless_cut_runs_beside_the_encodes_a_request_offset_names(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path)
    release, holding = threading.Event(), threading.Semaphore(0)

    def encode(args_in, out_args, out_path, stdin_bytes):
        if out_path.suffix == ".ogg":
            holding.release()
            release.wait()                     # the finally lets them go, whatever the cut did
        out_path.write_bytes(b"x")
    monkeypatch.setattr(transcode, "run_ffmpeg", encode)
    image = tmp_path / "image.flac"
    image.write_bytes(b"flac")
    held = [threading.Thread(target=transcode.opus_path_for_bytes, args=("tok", b"pcm", "opus_96", ss))
            for ss in range(transcode.ENCODES)]
    # a cut whose key falls in the same stripe as a held encode's: locks of
    # one family never hold the other's
    stripe = int(hashlib.sha1(b"tok|96|0").hexdigest()[:8], 16) % transcode._KEY_STRIPES
    mtime = int(os.path.getmtime(image))
    start = next(float(n) for n in range(100000)
                 if int(hashlib.sha1(f"{image}|{mtime}|slice|{float(n):.6f}|{float(n) + 10:.6f}"
                                     .encode()).hexdigest()[:8], 16) % transcode._KEY_STRIPES == stripe)
    cut = threading.Thread(target=transcode.flac_slice_path_for_file, args=(str(image), start, start + 10, {}))
    started = []
    try:
        for t in held:
            t.start()
            started.append(t)
        for _ in held:                         # each encode in its place, holding its locks
            assert holding.acquire(timeout=10)
        cut.start()
        started.append(cut)
        cut.join(10)
        assert not cut.is_alive()              # the CUE track's cut did not wait for the two encodes
    finally:
        release.set()
        for t in started:                      # a thread never started is no failure of its own
            t.join(10)


def test_a_cue_cut_runs_beside_the_lossless_copies_a_request_names(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(transcode, "_CACHE_DIR", tmp_path / "cache")
    release, holding = threading.Event(), threading.Semaphore(0)

    def encode(args_in, out_args, out_path, stdin_bytes):
        if "-ss" not in args_in:               # a whole file's copy, not a cut
            holding.release()
            release.wait()                     # the finally lets them go, whatever the cut did
        out_path.write_bytes(b"x")
    monkeypatch.setattr(transcode, "run_ffmpeg", encode)

    def stripe(path):
        key = f"{path}|{int(os.path.getmtime(path))}|{transcode.FLAC_TIER}"
        return int(hashlib.sha1(key.encode()).hexdigest()[:8], 16) % transcode._KEY_STRIPES
    # The copies' keys in stripes of their own: two in one stripe make one
    # copy, the other waiting for it (one encode a stripe) — 1 run in 64 by
    # the path and the second it was written in (B-422, mpg1 and cw1-full3)
    by_stripe, n = {}, 0
    while len(by_stripe) < transcode.ENCODES:
        f = tmp_path / f"t{n}.dsf"
        f.write_bytes(b"dsd")
        by_stripe.setdefault(stripe(f), f)
        n += 1
    files = list(by_stripe.values())
    held = [threading.Thread(target=transcode.flac_path_for_file, args=(str(f),)) for f in files]
    # a cut whose key falls in the same stripe as a held copy's
    image = tmp_path / "image.flac"
    image.write_bytes(b"flac")
    mtime = int(os.path.getmtime(image))
    start = next(float(n) for n in range(100000)
                 if int(hashlib.sha1(f"{image}|{mtime}|slice|{float(n):.6f}|{float(n) + 10:.6f}"
                                     .encode()).hexdigest()[:8], 16) % transcode._KEY_STRIPES == stripe(files[0]))
    cut = threading.Thread(target=transcode.flac_slice_path_for_file, args=(str(image), start, start + 10, {}))
    started = []
    try:
        for t in held:
            t.start()
            started.append(t)
        for _ in held:                         # each copy in its place, holding its locks
            assert holding.acquire(timeout=10)
        cut.start()
        started.append(cut)
        cut.join(10)
        assert not cut.is_alive()              # the CUE track's cut did not wait for the two copies
    finally:
        release.set()
        for t in started:                      # a thread never started is no failure of its own
            t.join(10)


def test_an_ffmpeg_that_does_not_finish_is_let_go(tmp_path, monkeypatch):
    import subprocess

    def run(cmd, **kw):
        (tmp_path / "out.flac.part").write_bytes(b"half")       # what ffmpeg wrote before it hung
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(transcode.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="did not finish"):
        transcode.run_ffmpeg(["-i", "in.flac"], ["-f", "flac"], tmp_path / "out.flac", None)
    assert not (tmp_path / "out.flac.part").exists()


def test_a_token_is_named_in_the_log_by_its_prefix(started, caplog):
    proxy, port = started()
    tok = proxy.register_file("/nowhere/at/all.flac", "audio/flac")
    caplog.set_level(logging.ERROR, logger=proxy_mod.__name__)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/file/{tok}", timeout=5)
    assert e.value.code == 500
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert proxy_mod.shown(tok) in logged and tok not in logged


def test_a_request_head_that_keeps_coming_slowly_is_let_go_at_its_deadline(started, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_REQUEST_READ_S", 0.5)
    monkeypatch.setattr(proxy_mod, "_REQUEST_HEAD_S", 0.6)
    _proxy, port = started()
    s = _idle(port)
    began, closed_at = time.monotonic(), None
    for byte in b"GET /file/xxxxxxxxxxxxxx":          # a byte every 0.15 s, within each read's wait
        try:
            s.sendall(bytes([byte]))
        except OSError:
            closed_at = time.monotonic()
            break
        if _closed_within(s, 0.15):
            closed_at = time.monotonic()
            break
    assert closed_at is not None and closed_at - began < 2.0


def test_one_address_holds_at_most_its_share_of_the_connections(started, held, monkeypatch):
    monkeypatch.setattr(proxy_mod, "_CONNECTIONS", 4)
    monkeypatch.setattr(proxy_mod, "_PER_ADDRESS", 2)
    monkeypatch.setattr(proxy_mod, "_REQUEST_READ_S", 5.0)
    proxy, port = started()
    idle = [_idle(port) for _ in range(2)]
    held(proxy, 2, "127.0.0.1")
    assert _closed(_idle(port))
    for s in idle:
        s.close()
    held(proxy, 0)
    # the share is given back as the connections end: the next two are held
    idle = [_idle(port) for _ in range(2)]
    held(proxy, 2, "127.0.0.1")
    other = socket.socket()
    try:
        other.bind(("127.0.0.2", 0))
    except OSError:
        for s in idle:
            s.close()
        pytest.skip("this host has no second loopback address")
    other.connect(("127.0.0.1", port))
    held(proxy, 1, "127.0.0.2")                  # another address has a share of its own
    for s in (*idle, other):
        s.close()

