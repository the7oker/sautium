"""close_streams() ends a blocked SSE read at once (desktop/api_client.py).

The launcher calls it on the Tk thread when quitting and before an update
relaunch. Closing the response from there waited for the server's next
keepalive — up to 20 s of a frozen window (2026-09-25) — so it shuts the
reader's socket down instead. A real HTTP server on loopback whose next
keepalive is 30 s away."""

import http.server
import threading
import time

import pytest

from desktop import api_client
from desktop.api_client import BackendAPIClient
from tests.conftest import REPO_ROOT

KEEPALIVE_S = 30


class _Events(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"data: {}\n\n")
        self.wfile.flush()
        self.server.gone.wait(KEEPALIVE_S)

    def log_message(self, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(api_client, "_cached_secret", b"test-secret")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Events)
    srv.gone = threading.Event()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.gone.set()
    srv.shutdown()
    srv.server_close()


def test_close_streams_ends_a_blocked_read_at_once(server):
    client = BackendAPIClient(base_url=f"http://127.0.0.1:{server.server_port}")
    first_event = threading.Event()

    def read():
        for _ in client.stream("/api/events"):
            first_event.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    # The reader has its event; its next step is the read that blocks.
    assert first_event.wait(5)

    started = time.monotonic()
    client.close_streams()
    call_took = time.monotonic() - started
    reader.join(5)

    assert call_took < 1
    assert not reader.is_alive()
    assert time.monotonic() - started < 2
    assert client._streams == []


class _PageEvents(http.server.BaseHTTPRequestHandler):
    """/api/events as the node says it: the page's messages, the Library's
    words among them."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'data: {"t": "hello"}\n\n'
                         b'data: {"t": "status", "d": {"state": "playing"}}\n\n'
                         b'data: {"t": "library", "d": {"event": "wake", "data": null}}\n\n'
                         b'data: {"t": "library", "d": {"event": "stream", "data": {"id": "00"}}}\n\n'
                         b'data: {"t": "library", "d": {"event": "guidance", "data": {"tasks": []}}}\n\n'
                         b": keepalive\n\n"
                         b'data: {"t": "notice", "d": {}}\n\n'
                         b'data: {"t": "library", "d": {"event": "load", "data": {"load": {}}}}\n\n'
                         b'data: {"t": "library", "d": {"event": "wake", "data": null}}\n\n')
        self.wfile.flush()
        self.server.gone.wait(KEEPALIVE_S)

    def log_message(self, *args):
        pass


def test_the_launcher_hears_the_librarys_wakes_alone_on_the_pages_stream(monkeypatch):
    """The Library's words ride /api/events since B-224; the launcher's
    reader moves its scan line on the Library's wakes alone — a status, a
    notice, the trail or a load event every two seconds would have asked for
    the scan's state each time."""
    monkeypatch.setattr(api_client, "_cached_secret", b"test-secret")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PageEvents)
    srv.gone = threading.Event()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = BackendAPIClient(base_url=f"http://127.0.0.1:{srv.server_port}")
    wakes, second = [], threading.Event()

    def read():
        for _ in client.stream("/api/events", wake=api_client.library_wake):
            wakes.append(time.monotonic())
            if len(wakes) == 2:
                second.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        assert second.wait(5)
        client.close_streams()
        reader.join(5)
        assert len(wakes) == 2
    finally:
        srv.gone.set()
        srv.shutdown()
        srv.server_close()


def test_the_launcher_reads_the_pages_stream():
    """Its one reader, and the predicate it hands the client."""
    source = (REPO_ROOT / "desktop" / "launcher.py").read_text(encoding="utf-8")
    assert 'args=("/api/events", self._on_library_event, library_wake)' in source
    assert "/api/settings/library/stream" not in source
