"""Nothing of this machine or of the LAN is asked of a proxy (desktop/proxies.py).

At work and at school the system names one, and Python's clients take it for
the loopback too: the launcher asked it for its own backend, was refused and
said for good that the backend did not start; the assistant's tools had none
either (2026-12-25, a container with the proxy in its environment).

The proxy here is a server on the loopback that refuses everybody and keeps
who asked; the environment names it, as Windows' and macOS' settings do for
the same `urllib.request.getproxies`."""

import ast
import contextlib
import http.server
import importlib.util
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO / "backend", REPO / "mcp"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop import api_client, proxies  # noqa: E402
from tests.test_tls_trust import (_OWN_CONTEXTS, _aliases, _client_kind, _dotted, _names_the_policy,  # noqa: E402
                                  _sources, _TLS_ARGS)


@pytest.mark.parametrize("host, is_near", [
    ("127.0.0.1", True), ("::1", True), ("[::1]", True), ("localhost", True), ("192.168.1.20", True),
    ("10.4.4.4", True), ("172.20.0.1", True), ("169.254.3.4", True), ("100.101.102.103", True),
    ("fe80::1%eth0", True), ("fd12:3456::1", True), ("::ffff:192.168.1.20", True),
    ("nas", True), ("HQPlayer.local", True), ("host.docker.internal", True), ("pi.fritz.home.arpa.", True),
    ("8.8.8.8", False), ("172.32.0.1", False), ("2606:4700::1111", False),
    ("api.openai.com", False), ("sautium.net", False), ("local.example.com", False),
])
def test_which_addresses_are_near(host, is_near):
    assert proxies.near(host) is is_near


class _Server:
    def __init__(self, answer):
        self.asked = asked = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def _any(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                asked.append(self.path)
                status, body = answer(self.path)
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = do_CONNECT = _any

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _answer(path):
    if path == "/stream":
        return 200, b"data: {}\n\n"
    if path.endswith("/chat/completions"):
        return 200, json.dumps({"id": "1", "object": "chat.completion", "created": 0, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hello"}}]}).encode()
    return 200, json.dumps({"path": path}).encode()


@pytest.fixture
def server():
    s = _Server(_answer)
    yield s
    s.close()


@pytest.fixture
def proxy(monkeypatch):
    s = _Server(lambda path: (403, b"no"))
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, s.url)
        monkeypatch.setenv(name.upper(), s.url)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    # urlopen keeps the opener of its first call, whatever the proxies were then
    monkeypatch.setattr(urllib.request, "_opener", None)
    yield s
    s.close()


def _module(folder: str, name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_past_a_proxy", REPO / folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _asks_with_no_tls(monkeypatch):
    """A TLS handler of its own at each call read the machine's certificates
    each time, 39 ms on Windows (Python 3.12, 2026-12-25)."""
    monkeypatch.setattr(urllib.request.HTTPSHandler, "__init__", lambda *a, **k: pytest.fail("a TLS handler is made"))


def test_the_launcher_reads_its_own_backend(server, proxy, monkeypatch):
    _asks_with_no_tls(monkeypatch)
    client = api_client.BackendAPIClient(server.url, secret=b"s" * 32)
    assert client.get_health() == {"path": "/health"}
    stream = client.stream("/stream")
    unanswered = threading.Timer(5, client.close_streams)       # it dials again for as long as it is read
    unanswered.start()
    try:
        assert next(stream, "ended") is None                    # one wake
    finally:
        unanswered.cancel()
        stream.close()
    assert proxy.asked == []


def test_a_peer_of_the_lan_is_dialled_and_one_past_it_goes_as_the_system_says(server, proxy):
    exchange = api_client._Exchange(10)
    try:
        opener = api_client._peer_opener(None, exchange)
        assert json.loads(opener.open(f"{server.url}/health", timeout=5).read())["path"] == "/health"
        assert proxy.asked == []
        with pytest.raises(urllib.error.HTTPError):
            opener.open("http://8.8.8.8:8801/health", timeout=5)
        assert proxy.asked == ["http://8.8.8.8:8801/health"]
    finally:
        exchange.close()
    with pytest.raises(urllib.error.HTTPError):
        proxies.opener().open("http://sautium.example.com/", timeout=5)
    assert proxy.asked[-1] == "http://sautium.example.com/"


def test_the_assistants_tools_reach_the_node(server, proxy, monkeypatch):
    for name, calls in (("assistant_server", (lambda m: m._backend_get("/a", {}), lambda m: m._backend_post("/a", {}))),
                        ("support_desk", (lambda m: m.backend_get("/a"), lambda m: m.backend_post("/a"),
                                          lambda m: m.backend_delete("/a")))):
        module = _module("mcp", name)
        monkeypatch.setattr(module, "BACKEND_URL", server.url)
        monkeypatch.setattr(module, "_API_SECRET", b"s" * 32)
        for call in calls:
            assert call(module) == {"path": "/a"}
    assert proxy.asked == []


def test_the_command_line_the_ports_own_look_and_hqplayers_log_go_past_it(server, proxy, monkeypatch, tmp_path):
    import auth_hmac
    import cli
    from desktop.p2p import upnp_service
    from playback import hqp_diagnostics
    (tmp_path / ".api_secret").write_text("s" * 32)
    monkeypatch.setattr(auth_hmac, "secret_path", lambda: tmp_path / ".api_secret")
    monkeypatch.setenv("UVICORN_PORT", str(server.port))
    with monkeypatch.context() as during:
        _asks_with_no_tls(during)
        assert cli._backend("GET", "/scan/status") == {"path": "/scan/status"}
    assert hqp_diagnostics._read_web(f"{server.url}/log") == ['{"path": "/log"}']
    assert upnp_service.answers_as_peer_surface(server.port) is False       # plain HTTP: no peer surface
    assert proxy.asked == []


def test_the_updaters_git_goes_as_the_nodes_clients_do(server, proxy, monkeypatch, tmp_path):
    """git reads the environment and none of the system's settings: behind an
    office's proxy no release was ever fetched, and the first start left the
    bundled copy (until 2026-12-26)."""
    from desktop import updater
    commands = []
    popen = subprocess.Popen

    def ls_remote(origin):
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "config", "remote.origin.url", origin], check=True)
        monkeypatch.setattr(updater.subprocess, "Popen", lambda cmd, **kw: commands.append(cmd) or popen(cmd, **kw))
        with contextlib.suppress(updater.UpdateError):  # neither server is a git's
            updater._remote_releases(str(tmp_path))
        monkeypatch.setattr(updater.subprocess, "Popen", popen)
    ls_remote(f"{server.url}/x.git")                    # the environment names the proxy
    assert proxy.asked == [] and server.asked[0].startswith("/x.git/info/refs?")
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name)
        monkeypatch.delenv(name.upper())
    named = proxy.url.replace("http://", "http://me:a-password@")
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": named, "https": named})      # the settings do
    monkeypatch.setattr(updater, "_answered", None)
    ls_remote("http://updates.example.com/x.git")
    assert proxy.asked[0].startswith("http://updates.example.com/x.git/info/refs?")
    assert "a-password" not in str(commands)            # which every account of the machine can read


def test_windows_git_takes_a_certificate_whose_revocation_nobody_answers_for(monkeypatch, tmp_path):
    from desktop import updater
    asked = []

    def popen(cmd, env=None, **kw):
        asked.append(cmd)
        raise OSError("no such git here")
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(updater.subprocess, "Popen", popen)
    for road in (None, {}):
        with pytest.raises(OSError):
            updater._git_bytes(["fetch"], str(tmp_path), road=road)
    assert asked[0] == ["git", "fetch"] and asked[1][-3:] == ["-c", "http.schannelCheckRevoke=best-effort", "fetch"]


def test_a_model_server_of_the_owners_own_is_asked_straight_and_a_public_one_by_the_proxy(server, proxy):
    import openai
    from providers.openai_compat import OpenAICompatProvider
    assert OpenAICompatProvider("k", f"{server.url}/v1", "m").complete("hi", "be brief") == "hello"
    assert proxy.asked == []
    far = OpenAICompatProvider("k", "http://models.example.com/v1", "m")
    with pytest.raises(openai.APIStatusError):
        far.complete("hi", "be brief")
    assert proxy.asked and all("models.example.com" in path for path in proxy.asked)


# -- every client of the node ------------------------------------------------

def _is_false(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _past_proxies(handler, aliases) -> bool:
    """`ProxyHandler({})`, or the rule's own handler where proxies.opener is made."""
    return isinstance(handler, ast.Call) and (
        isinstance(handler.func, ast.Name) and handler.func.id == "SystemProxies"
        or _dotted(handler.func, aliases) == "urllib.request.ProxyHandler" and bool(handler.args)
        and isinstance(handler.args[0], ast.Dict) and not handler.args[0].keys)


def _keeps_the_rule(kind: str, name: str, call: ast.Call, function, aliases) -> bool:
    if kind == "urllib":
        return (name in ("desktop.proxies.opener", "desktop.proxies.BACKEND.open", "desktop.api_client._peer_opener",
                         "urllib.request.HTTPSHandler")               # an opener's part, no client
                or name == "urllib.request.build_opener" and any(_past_proxies(a, aliases) for a in call.args))
    if kind == "httpx":
        return any(k.arg == "trust_env" and _is_false(k.value) for k in call.keywords)
    if kind == "requests":
        return name == "requests.Session" and any(
            isinstance(n, ast.Assign) and _is_false(n.value)
            and any(isinstance(t, ast.Attribute) and t.attr == "trust_env" for t in n.targets)
            for n in ast.walk(function))
    return kind in ("aiohttp", "asyncio")


def test_every_client_of_a_near_address_goes_past_the_proxy():
    """A client whose server is a public one by its name takes tls_trust's
    context and the system's proxy with it. Each of the others — the loopback,
    the LAN, a peer: test_tls_trust's _OWN_CONTEXTS — keeps this rule, and no
    aiohttp client is told to read the environment."""
    stray, seen = [], set()
    for rel, tree in _sources():
        aliases = _aliases(tree)

        def visit(node, stack, function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stack = [*stack, node.name]
                function = node
            if isinstance(node, ast.Call):
                name = _dotted(node.func, aliases)
                kind = _client_kind(name)
                public = any(k.arg in _TLS_ARGS and _names_the_policy(k.value) for k in node.keywords)
                where = f"{rel}:{node.lineno} {'.'.join(stack)} ({name})"
                if kind == "aiohttp" and any(k.arg == "trust_env" for k in node.keywords):
                    stray.append(where)
                elif kind and not public and (rel, ".".join(stack)) in _OWN_CONTEXTS:
                    seen.add((rel, ".".join(stack)))
                    if not _keeps_the_rule(kind, name, node, function, aliases):
                        stray.append(where)
            for child in ast.iter_child_nodes(node):
                visit(child, stack, function)
        visit(tree, [], tree)
    assert stray == [], "desktop/proxies.opener, trust_env=False, or a ProxyHandler of nothing"
    assert seen == set(_OWN_CONTEXTS)
