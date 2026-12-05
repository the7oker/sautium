"""Every HTTPS call of the node verifies through the operating system's own
trust (desktop/tls_trust.py, B-250): a fresh Windows refused the seed bundle's
certificate because Python's default context trusts only the roots the
machine's store had cached, while the OS's own chain engine fetches a missing
one at the handshake.

Here, on Linux, "the OS's view" is the system store as OpenSSL reads it at
each handshake (SSL_CERT_FILE names it): a throwaway CA put there after a
default context was made is the root Windows had not fetched when the
process started. On Windows the live check is a fresh install's first start.
"""

import ast
import asyncio
import datetime
import http.server
import ipaddress
import logging
import ssl
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from desktop import tls_trust

REPO = Path(__file__).resolve().parent.parent

on_linux = pytest.mark.skipif(sys.platform != "linux",
                              reason="the OS's view is SSL_CERT_FILE on Linux alone")


# -- a throwaway CA and a server it vouches for ------------------------------

def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _cert(subject: str, key, issuer: str, issuer_key, *, ca: bool, sans=()) -> x509.Certificate:
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(_name(subject)).issuer_name(_name(issuer))
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(minutes=5))
               .not_valid_after(now + datetime.timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                          content_commitment=False, key_encipherment=False,
                          data_encipherment=False, key_agreement=False,
                          encipher_only=False, decipher_only=False), critical=True)
    else:
        builder = builder.add_extension(x509.SubjectAlternativeName(list(sans)), critical=False)
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


def _pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


class _Server:
    """An HTTPS server on 127.0.0.1 presenting `chain` — no real network."""

    def __init__(self, tmp: Path, chain: list, key):
        (tmp / "server.pem").write_bytes(b"".join(_pem(c) for c in chain))
        (tmp / "server.key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        served.load_cert_chain(tmp / "server.pem", tmp / "server.key")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.socket = served.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


@pytest.fixture
def pki(tmp_path):
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("Sautium test root", ca_key, "Sautium test root", ca_key, ca=True)
    key = ec.generate_private_key(ec.SECP256R1())
    here = _cert("127.0.0.1", key, "Sautium test root", ca_key, ca=False,
                 sans=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    elsewhere = _cert("other.invalid", key, "Sautium test root", ca_key, ca=False,
                      sans=[x509.DNSName("other.invalid")])
    stranger_key = ec.generate_private_key(ec.SECP256R1())
    stranger = _cert("127.0.0.1", stranger_key, "127.0.0.1", stranger_key, ca=False,
                     sans=[x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    servers = []

    def serve(which: str) -> str:
        chain, k = {"here": ([here], key), "elsewhere": ([elsewhere], key),
                    "stranger": ([stranger], stranger_key)}[which]
        folder = tmp_path / which
        folder.mkdir()
        servers.append(_Server(folder, chain, k))
        return servers[-1].url

    # The system store with the throwaway root in it: what the OS's own
    # engine sees once it has the root, and the process's own copy has not.
    system = Path(ssl.get_default_verify_paths().openssl_cafile)
    store = tmp_path / "system-store.pem"
    store.write_bytes((system.read_bytes() if system.is_file() else b"") + _pem(ca))
    yield serve, store
    for s in servers:
        s.close()


def _get(url: str, ctx: ssl.SSLContext) -> bytes:
    with urllib.request.urlopen(url, timeout=10, context=ctx) as r:
        return r.read()


def _refused(url: str, ctx: ssl.SSLContext) -> ssl.SSLCertVerificationError:
    with pytest.raises(urllib.error.URLError) as caught:
        _get(url, ctx)
    assert isinstance(caught.value.reason, ssl.SSLCertVerificationError), caught.value.reason
    return caught.value.reason


# -- the policy ---------------------------------------------------------------

def test_the_node_runs_the_os_trust_and_not_the_fallback():
    # The suite's image installs backend/requirements.txt: truststore runs here
    assert tls_trust.truststore is not None
    ctx = tls_trust.context()
    assert isinstance(ctx, tls_trust.truststore.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_each_client_gets_a_context_of_its_own():
    # truststore holds a context's lock across a socket's whole handshake
    assert tls_trust.context() is not tls_trust.context()


@on_linux
def test_the_policy_asks_the_os_at_each_handshake_and_the_default_keeps_its_copy(
        pki, monkeypatch):
    """One context of each, made before the OS has the root: the default one
    keeps the copy it took (Windows' cached store), the policy's asks the OS
    again at the next handshake (Windows' engine, which fetches the root). On
    Linux both read the same store, so only their timing tells them apart; the
    Windows engine itself is the owner's live check."""
    serve, store = pki
    url = serve("here")
    default, policy = ssl.create_default_context(), tls_trust.context()
    _refused(url, default)
    _refused(url, policy)
    monkeypatch.setenv("SSL_CERT_FILE", str(store))   # the OS has the root now
    _refused(url, default)
    assert _get(url, policy) == b"ok"


@on_linux
def test_the_policy_still_refuses_a_name_the_certificate_does_not_carry(pki, monkeypatch):
    serve, store = pki
    url = serve("elsewhere")
    monkeypatch.setenv("SSL_CERT_FILE", str(store))
    reason = _refused(url, tls_trust.context())
    assert "127.0.0.1" in str(reason) or "match" in str(reason).lower()


@on_linux
def test_the_policy_still_refuses_a_certificate_no_trusted_root_vouches_for(pki, monkeypatch):
    serve, store = pki
    url = serve("stranger")
    monkeypatch.setenv("SSL_CERT_FILE", str(store))
    _refused(url, tls_trust.context())


@on_linux
def test_the_policy_refuses_a_root_the_os_does_not_hold(pki):
    serve, _ = pki
    _refused(serve("here"), tls_trust.context())


@on_linux
def test_httpx_and_aiohttp_verify_with_the_policy_too(pki, monkeypatch):
    import aiohttp
    import httpx
    serve, store = pki
    good, wrong = serve("here"), serve("elsewhere")
    monkeypatch.setenv("SSL_CERT_FILE", str(store))

    with httpx.Client(verify=tls_trust.context()) as client:
        assert client.get(good).text == "ok"
        with pytest.raises(httpx.ConnectError):
            client.get(wrong)

    async def fetch(url):
        async with aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=tls_trust.context())) as session:
            async with session.get(url) as r:
                return await r.text()

    assert asyncio.run(fetch(good)) == "ok"
    with pytest.raises(aiohttp.ClientConnectorCertificateError):
        asyncio.run(fetch(wrong))


def test_where_truststore_cannot_run_the_fallback_is_certifi_and_still_verifies(
        pki, monkeypatch, caplog):
    import certifi
    serve, store = pki
    url = serve("here")
    monkeypatch.setattr(tls_trust, "truststore", None)
    monkeypatch.setattr(tls_trust, "_missing", "truststore requires Python 3.10 or later",
                        raising=False)
    monkeypatch.setattr(tls_trust, "_said", False)
    monkeypatch.setenv("SSL_CERT_FILE", str(store))   # certifi's bundle is not the OS's
    with caplog.at_level(logging.WARNING, logger="desktop.tls_trust"):
        ctx = tls_trust.context()
        tls_trust.context()
    said = [r.getMessage() for r in caplog.records if r.name == "desktop.tls_trust"]
    assert len(said) == 1 and "certifi" in said[0]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    _refused(url, ctx)                                 # certifi's bundle has no test root
    monkeypatch.setattr(certifi, "where", lambda: str(store))
    assert _get(url, tls_trust.context()) == b"ok"     # and it is the bundle it reads


# -- every HTTPS client of the node takes the policy --------------------------

# What a node runs: the backend, the launcher, the CLIs and workers they
# spawn, the MCP servers, the console setup and the host agent. Not the
# maintainer's tools (scripts/release.py, the list generators, the installer
# builds), which no node runs.
_NODE_CODE = ("backend", "desktop", "mcp", "scripts/setup.py", "scripts/host_agent.py")
_MAINTAINERS = {"desktop/build_common.py", "desktop/build_windows.py", "desktop/build_macos.py"}

# Clients whose TLS is not the policy's, each for its reason: a peer's
# certificate is self-signed and pinned to its node key (peer_auth); the
# loopback and the LAN's UPnP devices speak plain HTTP.
_PINNED = "a peer: every request names a context pinned to the node key (peer_auth)"
_LOOPBACK = "the node's own backend on the loopback, plain HTTP"
_LAN_HTTP = "a LAN device's plain-HTTP surface"
_UNPINNED_PROBE = ("a peer's self-signed /health probed with no pin, nothing it says trusted: "
                   "the warm-up of a LAN address, the localhost sibling found — a peer found so is "
                   "read through the pinned client (TLS-TRUST-1 O1, BACKLOG B-257)")
_OWN_CONTEXTS = {
    ("desktop/p2p/chat_client.py", "ChatClient._do_resolve_pending"): _PINNED,
    ("desktop/p2p/chat_client.py", "ChatClient._recruit_peer_relays"): _PINNED,
    ("desktop/p2p/chat_client.py", "ChatClient._relay_forward"): _PINNED,
    ("desktop/p2p/relay_admit.py", "call_back"): _PINNED,
    ("desktop/p2p/relay_admit.py", "proven_relays"): _PINNED,
    ("desktop/api_client.py", "BackendAPIClient._open"):
        "pinned to the peer's key when remote, else " + _LOOPBACK,
    ("desktop/api_client.py", "BackendAPIClient.stream"):
        "pinned to the peer's key when remote, else " + _LOOPBACK,
    ("backend/cli.py", "_backend"): _LOOPBACK,
    ("backend/pairing.py", "main"): _LOOPBACK,
    ("desktop/p2p/sync_server.py", "SyncServer._wake_backend_sse"): _LOOPBACK,
    ("mcp/assistant_server.py", "_backend_get"): _LOOPBACK,
    ("mcp/assistant_server.py", "_backend_post"): _LOOPBACK,
    ("mcp/support_desk.py", "backend_get"): _LOOPBACK,
    ("mcp/support_desk.py", "backend_post"): _LOOPBACK,
    ("mcp/support_desk.py", "backend_delete"): _LOOPBACK,
    ("scripts/host_agent.py", "answer"): _LOOPBACK,
    ("scripts/setup.py", "signed_get"): _LOOPBACK,
    ("backend/playback/dlna_backend.py", "_BoundedRequester.async_http_request"): _LAN_HTTP,
    ("backend/routers/player.py", "_fetch_description"): _LAN_HTTP,
    ("backend/playback/hqp_diagnostics.py", "_read_web"): _LAN_HTTP,
    ("desktop/p2p/lan_discovery.py", "LANDiscovery._warmup_peer._probe"): _UNPINNED_PROBE,
    ("desktop/p2p/lan_discovery.py", "LANDiscovery._localhost_probe_loop"): _UNPINNED_PROBE,
    ("desktop/p2p/upnp_service.py", "answers_as_peer_surface"):
        "this machine's own peer surface told apart from another server on its port, "
        "nothing trusted from it",
}
# Where verification is switched off by hand (CERT_NONE, check_hostname off,
# verify=False): the pin's own context, whose _check_channel replaces the
# chain, and the unpinned probes above. Nowhere else, for any reason.
_UNVERIFIED_ALLOWED = {
    ("desktop/p2p/peer_auth.py", "pinned_ssl_context"),
    ("desktop/p2p/lan_discovery.py", "LANDiscovery._warmup_peer"),
    ("desktop/p2p/lan_discovery.py", "LANDiscovery._localhost_probe_loop"),
    ("desktop/p2p/upnp_service.py", "answers_as_peer_surface"),
}

_HTTPX = {"Client", "AsyncClient", "get", "post", "put", "patch", "delete", "head",
          "options", "request", "stream"}
_TLS_ARGS = ("context", "verify", "ssl", "connector", "http_client", "ssl_context")
_UNVERIFIED_NAMES = ("CERT_NONE", "_create_unverified_context")


def _sources():
    for part in _NODE_CODE:
        path = REPO / part
        for f in ([path] if path.suffix == ".py" else sorted(path.rglob("*.py"))):
            rel = f.relative_to(REPO).as_posix()
            if "/tests/" in rel or f.name.startswith("test_") or rel in _MAINTAINERS:
                continue
            yield rel, ast.parse(f.read_text(encoding="utf-8"), filename=rel)


def _aliases(tree) -> dict:
    """Every name a module binds to an import, at any depth: name → dotted origin."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for a in node.names:
                out[a.asname or a.name] = f"{node.module}.{a.name}"
    return out


def _dotted(node, aliases) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in aliases:
        return ""
    parts.append(aliases[node.id])
    return ".".join(reversed(parts))


def _client_kind(name: str) -> str:
    # _peer_opener: the opener whose connections the stop's watch ends
    # (api_client._Exchange), taken by a module beside api_client's own client
    if name in ("urllib.request.urlopen", "urllib.request.build_opener",
                "urllib.request.HTTPSHandler", "http.client.HTTPSConnection",
                "desktop.api_client._peer_opener"):
        return "urllib"
    head, _, last = name.rpartition(".")
    if head == "httpx" and last in _HTTPX | {"HTTPTransport", "AsyncHTTPTransport"}:
        return "httpx"
    if head == "requests":
        return "requests"
    if name in ("aiohttp.ClientSession", "aiohttp.request"):
        return "aiohttp"
    if name == "asyncio.open_connection":
        return "asyncio"
    if name in ("anthropic.Anthropic", "anthropic.AsyncAnthropic",
                "openai.OpenAI", "openai.AsyncOpenAI"):
        return "sdk"
    return ""


def _names_the_policy(expr) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "context" \
                    and isinstance(f.value, ast.Name) and f.value.id == "tls_trust":
                return True
            if (isinstance(f, ast.Name) and f.id == "pinned_ssl_context") or \
                    (isinstance(f, ast.Attribute) and f.attr == "pinned_ssl_context"):
                return True
    return False


class _Walk(ast.NodeVisitor):
    def __init__(self, rel, aliases):
        self.rel, self.aliases, self.stack = rel, aliases, []
        self.clients, self.unverified = [], []

    def _scope(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def where(self):
        return ".".join(self.stack) or "<module>"

    def visit_Call(self, node):
        kind = _client_kind(_dotted(node.func, self.aliases))
        if kind == "asyncio" and not any(k.arg == "ssl" for k in node.keywords):
            kind = ""                                  # a plain TCP stream, no TLS
        if kind:
            tls = [k.value for k in node.keywords if k.arg in _TLS_ARGS]
            self.clients.append((self.where(), node.lineno, kind,
                                 any(_names_the_policy(v) for v in tls)))
        for k in node.keywords:
            if k.arg in ("verify", "ssl", "verify_ssl") and any(
                    isinstance(c, ast.Constant) and c.value is False for c in ast.walk(k.value)):
                self.unverified.append((self.where(), node.lineno, f"{k.arg}: False"))
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr in _UNVERIFIED_NAMES:
            self.unverified.append((self.where(), node.lineno, node.attr))
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in _UNVERIFIED_NAMES:                # imported bare from ssl
            self.unverified.append((self.where(), node.lineno, node.id))

    def visit_Assign(self, node):
        for t in node.targets:
            if isinstance(t, ast.Attribute) and t.attr in ("check_hostname", "verify") \
                    and isinstance(node.value, ast.Constant) and node.value.value is False:
                self.unverified.append((self.where(), node.lineno, f"{t.attr} = False"))
        self.generic_visit(node)


def _walked():
    for rel, tree in _sources():
        w = _Walk(rel, _aliases(tree))
        w.visit(tree)
        yield rel, w


def test_every_https_client_of_the_node_verifies_with_the_policy_or_says_why_not():
    stray, used = [], set()
    for rel, w in _walked():
        for where, line, kind, policy in w.clients:
            if policy:
                continue
            key = (rel, where)
            if key in _OWN_CONTEXTS:
                used.add(key)
            else:
                stray.append(f"{rel}:{line} {where} ({kind})")
    assert stray == [], "give each client tls_trust.context() — or a reason in _OWN_CONTEXTS"
    assert sorted(set(_OWN_CONTEXTS) - used) == [], "a reason for a client that is gone"


def test_nothing_switches_verification_off_but_the_pin_and_the_named_peer_reads():
    stray, used = [], set()
    for rel, w in _walked():
        for where, line, what in w.unverified:
            key = next((k for k in _UNVERIFIED_ALLOWED
                        if k[0] == rel and (where == k[1] or where.startswith(k[1] + "."))),
                       None)
            if key:
                used.add(key)
            else:
                stray.append(f"{rel}:{line} {where}: {what}")
    assert stray == []
    assert sorted(_UNVERIFIED_ALLOWED - used) == []


def test_pylast_requests_carry_the_policy():
    """pylast builds each request's client from its module's SSL_CONTEXT,
    read at the call; the one module that makes a Last.fm network sets it."""
    tree = ast.parse((REPO / "backend" / "lastfm.py").read_text(encoding="utf-8"))
    set_at_import = [n for n in tree.body if isinstance(n, ast.Assign)
                     and any(ast.unparse(t) == "pylast.SSL_CONTEXT" for t in n.targets)]
    assert len(set_at_import) == 1 and _names_the_policy(set_at_import[0].value)
    others = [rel for rel, tree in _sources() if rel != "backend/lastfm.py"
              for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr in ("LastFMNetwork", "LibreFMNetwork")]
    assert others == [], "a Last.fm network is lastfm.lastfm_network's alone"
