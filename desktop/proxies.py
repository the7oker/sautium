"""Which addresses the node's clients take through the system's proxy.

A work or a school machine often names one: in the environment, in Windows'
settings, in macOS'. Python's clients take it for every address, the loopback
among them: urllib heeds the "not for local addresses" of Windows' settings
and of no other, httpx and requests none but NO_PROXY's. A launcher there
asked the proxy for its own backend, was refused, and never saw it start; the
assistant's tools had no backend either (until 2026-12-26).

So the rule: an address of this machine or of its network (`near`) never goes
through a proxy, one on the internet goes as the system says. urllib's
clients take `opener`, those of the node's own backend `BACKEND`; an httpx or
a requests one, which decides once for every address, is told by `trust_env`:
False where it asks near addresses alone, `not near(...)` where the address is
the owner's word. aiohttp reads no proxy by itself, and git the environment's
alone: the updater tells it (`for_child`). `tests/test_proxies.py` holds every
client in the tree to it.
"""

import ipaddress
import urllib.parse
import urllib.request
from typing import List

from desktop.p2p.addrs import canon_host, is_internet_vantage

# Names no public DNS answers for (RFC 6762, 8375, ICANN's `internal`, what
# home routers use), Docker's own name of its host among them, and a
# tailnet's.
_NEAR_NAMES = (".localhost", ".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".ts.net")


def near(host: str) -> bool:
    """Whether a URL's host is this machine, one of its network or of the
    owner's tailnet: by its address, or by a name only they have (one with no
    dot, one of _NEAR_NAMES). Asks no DNS."""
    name = canon_host(host).rstrip(".")
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return "." not in name or name.endswith(_NEAR_NAMES)
    return not is_internet_vantage(name)


class SystemProxies(urllib.request.ProxyHandler):
    """The system's proxies, for an address past `near` alone."""

    def proxy_open(self, req, proxy, type):
        if near(urllib.parse.urlsplit(req.full_url).hostname or ""):
            return None
        return super().proxy_open(req, proxy, type)


def opener(*handlers) -> urllib.request.OpenerDirector:
    """urllib's opener with that rule and `handlers` (an HTTPSHandler with
    the client's context)."""
    return urllib.request.build_opener(SystemProxies(), *handlers)


def _plain_http() -> urllib.request.OpenerDirector:
    made = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPHandler, urllib.request.HTTPDefaultErrorHandler,
                    urllib.request.HTTPRedirectHandler, urllib.request.HTTPErrorProcessor):
        made.add_handler(handler())
    return made


# The node's own backend is asked by one opener a process, past every proxy
# and with no TLS handler: `opener` makes one with each call's, and its context
# reads the machine's certificate store (39 ms a call on Windows, 2026-12-25)
BACKEND = _plain_http()


def for_child(url: str) -> List[dict]:
    """The roads to `url` of a program that reads the environment and not the
    system's settings (git), each as what to put there, in the order to try
    them: as the node's own clients go, and where that is by a proxy the
    program would not have found by itself, without it."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if near(host):
        return [{"no_proxy": "*"}]
    named = {} if urllib.request.proxy_bypass(host) else urllib.request.getproxies()
    proxy = named.get(parts.scheme) or named.get("all")
    if not proxy:
        return [{}]
    by_proxy = {f"{parts.scheme}_proxy": proxy}
    return [by_proxy] if urllib.request.getproxies_environment() else [by_proxy, {}]
