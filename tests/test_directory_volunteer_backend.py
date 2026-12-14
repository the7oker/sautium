"""A Docker node lists itself in the capability directory (B-430,
DOCKER-HINTS-1): backend/main._build_volunteer on the rule both runtimes
share (desktop/p2p/node_hints.Volunteer), with the node's own readers — its
identity folder, its database (the capabilities), its peer surface
(`p2p_app.app` served as a node serves it) — and the REAL Worker code
(tests/p2p/worker_harness.mjs) as the directory. Skipped without a cluster
or node.

Checked: a reachable node is listed at the port its verdict was made for,
with the capabilities its database gives, and served to a reader of
/node-hints at the address the edge saw — on the host's network, on a
bridge with a forward, on the host's network behind a front; a bridge node
behind a front is never listed (the front's port is the host's, out of the
container's sight); nor is a node with no identity, one whose peer surface
does not answer, one whose verdict is short of reachable (a bridge with no
forward), or the master. What it passes on is listed while the sharing
switches say it passes it on, relay with its own switch, nothing with both
off. The verdict, the identity's event and the owner's switches wake it.
The Worker's refusals reach it with their word."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("psycopg2")
pytest.importorskip("uvicorn")

import db_pool  # noqa: E402
import master_node as backend_master  # noqa: E402
import p2p_identity  # noqa: E402
from config import settings  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from desktop.p2p import email_verify, master_node, node_hints  # noqa: E402
from routers import settings as settings_router, sync  # noqa: E402
from tests.p2p.pinned_peer import DockerSurface, Node, tls_context  # noqa: E402
from tests.p2p.test_node_hints import _looks  # noqa: E402

HARNESS = Path(__file__).resolve().parent / "p2p" / "worker_harness.mjs"
EDGE = "203.0.113.7"                      # the address the harness's edge reports for every caller
NODE, MASTER = Node("pi"), Node("Sautium")
FORWARDED = 28801                         # a router's port, nothing behind it on this host


@pytest.fixture(scope="module")
def worker():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    proc = subprocess.Popen(["node", str(HARNESS), os.urandom(32).hex(), "test-email-pepper", "--serve",
                             "--master-seed", MASTER.key.private_bytes_raw().hex()],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    url = json.loads(proc.stdout.readline())["url"]
    req = urllib.request.Request(url + "/birth-certificate", method="POST", data=json.dumps({
        "pubkey_hex": NODE.pub, "signature": NODE.key.sign(f"birth:{NODE.pub}".encode()).hex()}).encode(),
        headers={"Content-Type": "application/json"})
    assert json.loads(urllib.request.urlopen(req, timeout=10).read())["pubkey"] == NODE.pub
    yield url
    proc.terminate()
    proc.wait(10)


def _place_identity(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "node_ed25519.key").write_bytes(NODE.key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / "node_info.json").write_text(json.dumps({
        "node_id": NODE.pub, "public_key_hex": NODE.pub, "username": NODE.name,
        "invite_code": NODE.invite}), encoding="utf-8")
    return folder


class _Verdict:
    """The chat client's verdict as its consumers ask it: reachable at the
    port it was made at — `at`, or by default the port the node names now
    (the probe's own, made where peers dial)."""

    def __init__(self, main):
        self._main, self.reachability, self.at = main, "reachable", None

    def reachable_at(self, port):
        return self.reachability == "reachable" and port == (self.at or self._main._announce_port())


@pytest.fixture
def node(worker, scratch_dsn, monkeypatch, tmp_path):
    """A Docker node on the module's database with its identity folder, its
    verdict `reachable` until a test says otherwise, the directory the
    harness; what it sends the Worker recorded (and sent)."""
    monkeypatch.chdir(BACKEND)                       # main mounts static/ from its folder
    import main
    import p2p_chat
    for mod in (master_node, backend_master):
        monkeypatch.setattr(mod, "MASTER_PUBKEY_HEX", MASTER.pub)
        monkeypatch.setattr(mod, "MASTER_INVITE_CODE", MASTER.invite)
    monkeypatch.setattr(master_node, "_role", False)
    monkeypatch.setattr(email_verify, "VERIFY_WORKER_URL", worker)
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    monkeypatch.setattr(settings, "p2p_identity_dir", str(_place_identity(tmp_path / "identity")))
    monkeypatch.setattr(p2p_identity, "_served", (None, None))
    p2p_identity.forget_cached()
    monkeypatch.setattr(settings, "p2p_announce_port", 0)
    monkeypatch.setattr(settings, "p2p_trusted_front", False)
    monkeypatch.setattr(settings, "sautium_host_network", True)
    monkeypatch.setattr(main, "_upnp", None)
    verdict = _Verdict(main)
    monkeypatch.setattr(p2p_chat, "_client", verdict)
    with db_pool.get_conn() as conn, conn.cursor() as cur:
        # their defaults: sharing, passing on and relaying on
        cur.execute("DELETE FROM user_settings WHERE key IN "
                    "('p2p.relay_enabled', 'sync.p2p_enabled', 'sync.pass_on')")
    monkeypatch.setattr(sync, "_switches_read", None)
    monkeypatch.setattr(sync, "sharing_hooks", [])
    monkeypatch.setattr(settings_router, "relay_hooks", [])
    sync.sharing_changed()                            # the start's read (the listener's after)
    sent, listed = [], threading.Semaphore(0)
    real = node_hints.register

    def register(pubkey, sign, port, caps):
        sent.append((pubkey, port, caps))
        try:
            return real(pubkey, sign, port, caps)
        finally:
            listed.release()
    monkeypatch.setattr(node_hints, "register", register)
    served = []

    def surface(tls=True):
        served.append(DockerSurface(tls_context(NODE) if tls else None))
        return served[-1].port
    try:
        yield SimpleNamespace(main=main, verdict=verdict, sent=sent, listed=listed, surface=surface,
                              tmp=tmp_path)
    finally:
        for s in served:
            s.close()
        p2p_identity.forget_cached()
        db_pool.close_pool()


def _listed(cap: str) -> list:
    return [n for n in node_hints.fetch(cap, force=True) if n[2] == NODE.pub]


def test_a_reachable_docker_node_is_listed_where_its_verdict_reached_it(node, monkeypatch):
    port = node.surface()
    monkeypatch.setattr(settings, "p2p_sync_port", port)
    assert asyncio.run(node.main._build_volunteer().step()) is True
    assert node.sent == [(NODE.pub, port, ["lbslices", "mbslices", "relay", "sync"])]
    for cap in ("sync", "mbslices", "lbslices", "relay"):
        assert _listed(cap) == [(EDGE, port, NODE.pub)], cap
    assert _listed("mbdump") == [] and _listed("lbdump") == []


def test_a_verdict_made_at_another_port_lists_nothing(node, monkeypatch):
    """B-441: the verdict counts at the port it was made at. One made at the
    router's old mapping, the node naming another port now, is no listing;
    a probe at the port named lists it there."""
    port = node.surface()
    monkeypatch.setattr(settings, "p2p_sync_port", port)
    node.verdict.at = FORWARDED                       # made where the router mapped, before it lost it
    assert asyncio.run(node.main._build_volunteer().step()) is False and node.sent == []
    node.verdict.at = port
    assert asyncio.run(node.main._build_volunteer().step()) is True
    assert node.sent[-1][1] == port


def test_a_bridge_node_with_a_forward_is_listed_at_the_forwarded_port(node, monkeypatch):
    """Its surface answers in the container; the router's port beyond it is
    what the verdict (the master's dial, pinned to this key) reached."""
    port = node.surface()
    monkeypatch.setattr(settings, "sautium_host_network", False)
    monkeypatch.setattr(settings, "p2p_sync_port", port)
    monkeypatch.setattr(settings, "p2p_announce_port", FORWARDED)
    assert asyncio.run(node.main._build_volunteer().step()) is True
    assert node.sent[-1][1] == FORWARDED and _listed("sync") == [(EDGE, FORWARDED, NODE.pub)]


def test_a_front_on_the_hosts_network_is_asked_and_its_port_listed(node, monkeypatch):
    front = node.surface()                           # the front answers TLS with this node's certificate
    monkeypatch.setattr(settings, "p2p_trusted_front", True)
    monkeypatch.setattr(settings, "p2p_sync_port", node.surface(tls=False))
    monkeypatch.setattr(settings, "p2p_announce_port", front)
    assert asyncio.run(node.main._build_volunteer().step()) is True
    assert node.sent[-1][1] == front


@pytest.mark.parametrize("announced", [0, FORWARDED])
def test_a_bridge_node_behind_a_front_is_never_listed(node, monkeypatch, announced):
    """The front's port is the host's: from the container only its own
    surface, plain HTTP behind the front, is in sight — no peer surface
    answers where it looks (the front's port, which in the container is
    nothing; or, with no port announced, the peer port, which is the plain
    upstream), so the node is not listed whatever its verdict says."""
    monkeypatch.setattr(settings, "sautium_host_network", False)
    monkeypatch.setattr(settings, "p2p_trusted_front", True)
    monkeypatch.setattr(settings, "p2p_sync_port", node.surface(tls=False))
    monkeypatch.setattr(settings, "p2p_announce_port", announced)
    assert asyncio.run(node.main._build_volunteer().step()) is False
    assert node.sent == []


def test_no_identity_no_answer_no_verdict_and_the_master_are_never_listed(node, monkeypatch):
    port = node.surface()
    monkeypatch.setattr(settings, "p2p_sync_port", port)

    def unlisted(why):
        assert asyncio.run(node.main._build_volunteer().step()) is False, why

    monkeypatch.setattr(settings, "p2p_identity_dir", str(node.tmp / "no-account-yet"))
    p2p_identity.forget_cached()
    unlisted("no identity")
    monkeypatch.setattr(settings, "p2p_identity_dir", str(node.tmp / "identity"))
    p2p_identity.forget_cached()
    for status in ("unreachable", "cgnat", "unknown"):           # a bridge with no forward, among others
        node.verdict.reachability = status
        unlisted(status)
    node.verdict.reachability = "reachable"
    monkeypatch.setattr(settings, "p2p_sync_port", FORWARDED)      # nothing answers there
    unlisted("no peer surface")
    monkeypatch.setattr(settings, "p2p_sync_port", port)
    monkeypatch.setattr(master_node, "_role", True)
    unlisted("the master")
    assert node.sent == []
    monkeypatch.setattr(master_node, "_role", False)
    assert asyncio.run(node.main._build_volunteer().step()) is True   # every gate open again


def test_the_verdict_and_the_identitys_event_wake_the_volunteer(node, monkeypatch):
    """A Docker node's wiring: the verdict's consumers and the identity's
    followers wake the one volunteer, which lists the node at once."""
    main = node.main
    monkeypatch.setattr(settings, "p2p_sync_port", node.surface())
    monkeypatch.setattr(main, "_dht_service", None)
    assert main._volunteer_follows_identity in main._IDENTITY_FOLLOWERS
    node.verdict.reachability = "unknown"

    async def scene():
        monkeypatch.setattr(main, "_volunteer", main._build_volunteer())
        look = _looks(main._volunteer)
        task = asyncio.create_task(main._volunteer.run())
        assert await look() is False and node.sent == []         # its first look: no verdict yet
        node.verdict.reachability = "reachable"
        await main._apply_reachability("reachable", "master probe connected", main._announce_port())
        assert await look() is True
        main._volunteer._listed = None                 # as a key the directory has not listed
        await main._volunteer_follows_identity()
        assert await look() is True and len(node.sent) == 2
        task.cancel()
    asyncio.run(scene())


def test_the_listing_follows_the_sharing_and_relay_switches(node, monkeypatch):
    """L3: what the node passes on is listed only while it passes it on —
    every sync, slice and dump route answers 403 otherwise — and relay on its
    own switch. With both off nothing is registered, and what was listed
    lapses at its entry's end (the directory has no withdrawal). The owner's
    moves wake the listing: the route's relay hook, the sharing listener's
    read (the hooks the lifespan registers)."""
    main = node.main
    port = node.surface()
    monkeypatch.setattr(settings, "p2p_sync_port", port)
    monkeypatch.setattr(main, "_dht_service", None)  # the DHT's half: tests/p2p/test_p2p_offer.py

    def owner(**moved):
        settings_router.put_sync_prefs(settings_router.SyncPrefs(**moved))
        if {"p2p_enabled", "pass_on"} & moved.keys():
            sync.sharing_changed()                     # what the listener does at its NOTIFY

    async def scene():
        hook = main._offer_follows(asyncio.get_running_loop())     # what the lifespan registers
        sync.sharing_hooks.append(hook)
        settings_router.relay_hooks.append(hook)
        monkeypatch.setattr(main, "_volunteer", main._build_volunteer())
        look = _looks(main._volunteer)
        task = asyncio.create_task(main._volunteer.run())
        assert await look() is True
        assert node.sent[-1][2] == ["lbslices", "mbslices", "relay", "sync"]
        await asyncio.to_thread(owner, pass_on=False)
        assert await look() is True and node.sent[-1][2] == ["relay"]
        assert _listed("sync") == [] and _listed("relay") == [(EDGE, port, NODE.pub)]
        await asyncio.to_thread(owner, relay_enabled=False)
        assert await look() is False and len(node.sent) == 2       # nothing to offer, nothing sent
        assert _listed("relay") == [(EDGE, port, NODE.pub)]         # lapses at its 2 h
        await asyncio.to_thread(owner, relay_enabled=True)
        assert await look() is False and len(node.sent) == 2       # the entry the Worker holds
        await asyncio.to_thread(owner, p2p_enabled=True, pass_on=True)
        assert await look() is True
        assert node.sent[-1][2] == ["lbslices", "mbslices", "relay", "sync"]
        task.cancel()
    asyncio.run(scene())


def test_the_workers_refusals_reach_the_volunteer_with_their_word(node):
    """The Worker's own answers (the harness runs its code): a key it issued
    no certificate to, and the master — each a Refused with its status and
    word, which the volunteer says and retries on (node_hints)."""
    stranger = Node("stranger")
    for who, word in ((stranger, "node has no certificate"),
                      (MASTER, "the master publishes /master-hint")):
        with pytest.raises(node_hints.Refused, match=f"HTTP 403: {word}"):
            node_hints.register(who.pub, who.key.sign, 28801, ["sync"])
