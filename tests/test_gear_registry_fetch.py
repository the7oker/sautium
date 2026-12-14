"""The registry refresh names the application (B-448): spinorama.org's front
drops a library's default agent without an answer, so a refresh that sent
python-httpx's own name failed on every node. A real server on the loopback
behaves as that front does."""
import http.server
import json
import threading

import pytest

import gear_registry
from musicbrainz import USER_AGENT

_BODY = json.dumps({f"speaker {i}": {"brand": "b", "model": f"m{i}"} for i in range(4000)}).encode()


class _Front(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):
        agent = self.headers.get("User-Agent", "")
        type(self).seen.append(agent)
        if agent.startswith(("python-httpx", "curl", "python-requests")):
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(_BODY)))
        self.end_headers()
        self.wfile.write(_BODY)

    def log_message(self, *args):
        pass


@pytest.fixture
def front():
    _Front.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Front)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/json/metadata.json"
    server.shutdown()
    server.server_close()


def test_the_fetch_names_the_application(front):
    data = gear_registry.fetch_json(front)
    assert len(data) == 4000
    assert _Front.seen == [USER_AGENT]


def test_a_front_that_drops_library_agents_drops_the_default(front):
    import httpx
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.get(front, timeout=10)
