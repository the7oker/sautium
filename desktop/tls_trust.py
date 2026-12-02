"""The node's one trust policy for HTTPS: the operating system's own verification.

Python's ``ssl`` on Windows trusts only the roots already cached in the
machine's store, and Windows fetches a missing root for its own chain engine
alone (a browser, PowerShell), never for OpenSSL: a fresh install refused the
seed bundle's GitHub asset at its first start (B-250, 2026-12-02), and an hour
later, the root fetched by something else, the same call passed. ``truststore``
hands the decision to the OS — CryptoAPI's chain engine on Windows, which
fetches a missing root as a browser's would; the Security framework on macOS;
the system store on Linux. Where it cannot run (an interpreter it does not
support), certifi's bundle. The launcher's runtime gets both from the same
requirement lines, so one they have not reached yet raises at the call — it
fails closed: the verification itself is never off.

Every HTTPS client of the node takes ``context()``; ``tests/test_tls_trust.py``
holds every client in the tree to it. Peer TLS (pinned to the node key,
``desktop.p2p.peer_auth``) and loopback calls have contexts of their own and
never this one: a peer's certificate is self-signed by design, and the
loopback is plain HTTP.

A fresh context per client: truststore's holds its lock across a socket's
whole handshake, so one context shared by threads would queue every
handshake behind the slowest server.
"""

import logging
import ssl

logger = logging.getLogger(__name__)

try:
    import truststore
except ImportError as e:
    truststore = None
    _missing = str(e)

_said = False


def context() -> ssl.SSLContext:
    """A client context that verifies the server's chain and its name."""
    if truststore is not None:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    global _said
    if not _said:
        _said = True
        logger.warning("TLS: truststore cannot run here (%s) — servers are verified "
                       "against certifi's bundle, not the system's", _missing)
    import certifi
    return ssl.create_default_context(cafile=certifi.where())
