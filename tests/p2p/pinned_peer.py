"""A peer surface over TLS pinned to a test node's key — what a peer client
checks on every handshake (desktop/p2p/peer_auth.py's binding), so a test
dials it as a node dials a peer:

- `Node`: a node's Ed25519 key, its invite code and its birth certificate
  under the test authority (tests/p2p/test_witness.py);
- `tls_context(node)`: a server context whose certificate carries the
  node's binding;
- `Served`: an aiohttp app — the launcher's surface — on a loop thread of
  its own;
- `DockerSurface`: an ASGI app — the Docker node's `p2p_app.app` — on
  uvicorn with the peer protocol (serving.peer_protocol), the TLS handshake
  the protocol's own, on a thread of its own.
"""

import asyncio
import datetime as dt
import ssl
import tempfile
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

from desktop import node_identity
from desktop.p2p import peer_auth
from tests.p2p.test_witness import certificate


class Node:
    def __init__(self, name: str):
        self.key = Ed25519PrivateKey.generate()
        raw = self.key.public_key().public_bytes_raw()
        self.pub = raw.hex()
        self.seed = self.key.private_bytes_raw()
        self.name = name
        self.invite = node_identity.make_invite_code(name, raw)
        self.cert = certificate(self.pub)


def tls_context(node) -> ssl.SSLContext:
    """A server context whose self-signed certificate carries `node`'s key
    binding — what a peer surface serves. `node`: anything with `key` (its
    Ed25519 private key) and `pub`."""
    tls_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pinned-peer-test")])
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    spki = tls_key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(tls_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.UnrecognizedExtension(
                x509.ObjectIdentifier(peer_auth.TLS_BINDING_OID),
                peer_auth.tls_binding_value(node.key.sign, node.pub, spki)), critical=False)
            .sign(tls_key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (Path(d) / "k.pem").write_bytes(tls_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        ctx.load_cert_chain(str(Path(d) / "c.pem"), str(Path(d) / "k.pem"))
    return ctx


class Served:
    """An aiohttp app on its own loop thread, over TLS on a free port."""

    def __init__(self, app, ssl_ctx: ssl.SSLContext):
        from aiohttp import web
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

        async def up():
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_ctx)
            await site.start()
            return runner, site._server.sockets[0].getsockname()[1]
        self.runner, self.port = asyncio.run_coroutine_threadsafe(up(), self.loop).result(10)
        self.url = f"https://127.0.0.1:{self.port}"

    def close(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


# The Docker surface's bounds, loose enough for any test that is not about them
BOUNDS = dict(head_s=10, head_max=65536, stall_s=10, max_connections=64, per_address=None)


class DockerSurface:
    """An ASGI app (the Docker node's peer surface: `p2p_app.app` unless
    another is given) on uvicorn with the peer protocol, over TLS from
    `ssl_ctx`, on its own loop thread. `census` counts its connections.
    Uvicorn's records go to the loggers as they are (no logging config of
    its own: a test's caplog sees them), and `p2p_app.app` starts with its
    request windows empty, as a node's start does, and stops as a node's
    stop does: its contact log's rows written — through the database the
    test bound — and its writer ended with it, never flushing later into
    another test's. Needs backend/ on sys.path."""

    def __init__(self, ssl_ctx: ssl.SSLContext, app=None, **bounds):
        import uvicorn
        from uvicorn.protocols.http.auto import AutoHTTPProtocol

        import serving
        self.serves_the_node = app is None
        if app is None:
            import p2p_app
            app = p2p_app.app
            for window in (p2p_app._hits, p2p_app._health_hits, p2p_app._search_hits,
                           p2p_app._search_global, *p2p_app._slice_global.values()):
                window.clear()
        http = serving.peer_protocol(AutoHTTPProtocol, tls=ssl_ctx, **{**BOUNDS, **bounds})
        self.census = http.census
        up = threading.Event()

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                try:
                    await super().startup(sockets=sockets)
                finally:
                    up.set()                     # listening, or its start failed

        self.server = Server(uvicorn.Config(
            app, host="127.0.0.1", port=0, http=http, lifespan="off", log_config=None,
            log_level="warning", timeout_keep_alive=1, timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        assert up.wait(15) and self.server.started, "the Docker peer surface did not start"
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"https://127.0.0.1:{self.port}"

    def close(self):
        self.server.should_exit = True
        self.thread.join(10)
        if self.serves_the_node:
            import p2p_app
            from desktop.p2p.contact_log import ContactLog
            # A test's own stand-in for the log (a recorder) is the test's to keep
            if isinstance(p2p_app._log, ContactLog):
                p2p_app.stop_contact_log()
