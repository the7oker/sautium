"""What a node offers strangers is read in one place and asked at the port it
names (P2P-OFFER-1).

B-440: `node_hints.capabilities` over the sharing switches, the relay switch
and the dumps is the one source; the DHT's capability keys and the
directory's listing both read it (each runtime's `_offer`), on the launcher
(P2PManager + SyncServer) and on a Docker node (main) alike, and a switch's
move reaches both through the event that carries it — the launcher's LISTENs,
the Docker node's hooks. With sharing or passing on off, no dump is held in
the DHT and none is listed; relay follows its own switch.

B-441: the verdict keeps its port. The DHT's gate and the relay role ask
"reachable at the port named"; a verdict made at another port (a mapping
lost or moved since) counts there for nothing. The directory's half and the
chat client's relay need are checked in test_node_hints.py,
test_directory_volunteer_backend.py and test_relay_admit.py.

On a real PostgreSQL built from the migrations (skipped without a cluster):
the owner's moves are the route's own writes (routers/settings.put_sync_prefs)
with their NOTIFY; the dump is one row in each wire table and its marker.
libtorrent's session is a recorder of announces, the directory a recorder of
registrations (its own tests run the Worker's code)."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.pool  # noqa: E402

lt = pytest.importorskip("libtorrent")
ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")

from desktop.p2p import chat_client as cc, dht_service, master_node, mb_slice_queries, node_hints  # noqa: E402
from desktop.p2p.dht_service import DHTService, capability_infohash  # noqa: E402
from desktop.p2p.sync_server import SyncServer  # noqa: E402
from tests.p2p.test_dump_capability_db import VERSION, _fill  # noqa: E402

WAIT_S = 20
NAMED, ELSEWHERE = 24680, 28801
FULL = ["lbslices", "mbdump", "relay", "sync"]           # a dump node's slices are its dump's


class _Session:
    """libtorrent's session as the DHT's announces reach it."""

    def __init__(self):
        self.announced = []

    def status(self):
        return SimpleNamespace(dht_nodes=80)

    def dht_announce(self, sha1, port, flags):
        self.announced.append((str(sha1), port))


def _infohash(capability: str) -> str:
    return str(lt.sha1_hash(capability_infohash(capability)))


def _dht() -> DHTService:
    dht = DHTService(sharing_enabled=lambda: True, listen_port=0, http_port=NAMED)
    dht._session = _Session()
    return dht


def _verdict(status: str, port, named) -> cc.ChatClient:
    """The chat client's verdict, `status` at `port`, the client naming
    `named()` — what every consumer asks (reachable_at)."""
    client = cc.ChatClient(SimpleNamespace(), identity=lambda: None, announce_port=named)
    client.reachability, client.verdict_port = status, port
    return client


class _Seen:
    """What each reader of the offer did, in order: the DHT's keys after each
    hold (its capability set, as held — a stub around the real hold_offer),
    the directory's registrations (node_hints.register recorded). Awaited
    until the one a step expects — a read that came before it, or twice, is
    passed over."""

    def __init__(self, dht: DHTService, monkeypatch):
        self.held, self.listed, self._loop = None, None, None
        real = dht.hold_offer

        async def hold_offer(offer):
            await real(offer)
            self.held.put_nowait(sorted(dht._capabilities))
        dht.hold_offer = hold_offer

        def register(pubkey, sign, port, caps):
            self._loop.call_soon_threadsafe(self.listed.put_nowait, sorted(caps))
        monkeypatch.setattr(node_hints, "register", register)

    def start(self):
        self._loop = asyncio.get_running_loop()
        self.held, self.listed = asyncio.Queue(), asyncio.Queue()

    @staticmethod
    async def _until(queue: asyncio.Queue, want):
        passed = []

        async def first():
            while (got := await queue.get()) != want:
                passed.append(got)
        try:
            await asyncio.wait_for(first(), WAIT_S)
        except asyncio.TimeoutError:
            raise AssertionError(f"waited for {want}, saw {passed}") from None

    async def offered(self, *, held: list, listed: list = None):
        """The DHT holds `held` and, unless None, the directory lists `listed`."""
        await self._until(self.held, sorted(held))
        if listed is not None:
            await self._until(self.listed, sorted(listed))


@pytest.fixture
def db(scratch_dsn, monkeypatch, tmp_path):
    """The module's database as the backend's pool reads it: the switches at
    their defaults (sharing, passing on, relaying on), an MB dump loaded; an
    identity folder with no key (the route's answer reads it)."""
    import db_pool
    import p2p_identity
    from config import settings
    from routers import settings as settings_router, sync
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path / "identity"))
    monkeypatch.setattr(p2p_identity, "_served", (None, None))
    p2p_identity.forget_cached()
    pool = psycopg2.pool.ThreadedConnectionPool(1, 8, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(db_pool, "_lane_pools", {"chat": pool, "peer": pool})
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE " + ", ".join(mb_slice_queries.SLICE_TABLES))
        cur.execute("DELETE FROM user_settings WHERE key IN "
                    "('sync.p2p_enabled', 'sync.pass_on', 'p2p.relay_enabled', %s)",
                    (mb_slice_queries.DB_VERSION_KEY,))
        _fill(conn)
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s)",
                    (mb_slice_queries.DB_VERSION_KEY, f'"{VERSION}"'))
    monkeypatch.setattr(sync, "_switches_read", None)
    monkeypatch.setattr(sync, "sharing_hooks", [])
    monkeypatch.setattr(settings_router, "relay_hooks", [])
    monkeypatch.setattr(master_node, "_role", False)
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.0)
    key = ed25519.Ed25519PrivateKey.generate()
    yield SimpleNamespace(dsn=scratch_dsn, conn=conn, settings=settings_router, sync=sync,
                          identity=(key.public_key().public_bytes_raw().hex(), key.sign))
    conn.close()
    pool.closeall()


def _owner(db, **moved):
    """The owner's move as the route makes it: its writes and its NOTIFY."""
    db.settings.put_sync_prefs(db.settings.SyncPrefs(**moved))


async def _moves(db, seen: _Seen, after_sharing=None):
    """The owner's moves and what each must leave offered — the same in the
    DHT and the listing, on either runtime. `after_sharing`: what the runtime
    does at the sharing switches' NOTIFY where it does not LISTEN itself."""
    async def owner(**moved):
        await asyncio.to_thread(_owner, db, **moved)
        if after_sharing and {"p2p_enabled", "pass_on"} & moved.keys():
            await asyncio.to_thread(after_sharing)

    await seen.offered(held=["mbdump", "relay"], listed=FULL)
    await owner(pass_on=False)                     # nothing passed on: no dump, relay stays
    await seen.offered(held=["relay"], listed=["relay"])
    await owner(pass_on=True)
    await seen.offered(held=["mbdump", "relay"], listed=FULL)
    await owner(relay_enabled=False)               # relay on its own switch
    await seen.offered(held=["mbdump"], listed=["lbslices", "mbdump", "sync"])
    await owner(p2p_enabled=False)                 # sharing off: nothing at all (nothing listed)
    await seen.offered(held=[])
    await owner(relay_enabled=True)
    await seen.offered(held=["relay"], listed=["relay"])
    await owner(p2p_enabled=True)
    await seen.offered(held=["mbdump", "relay"], listed=FULL)


# ---------------------------------------------------------------------------
# The Docker node
# ---------------------------------------------------------------------------

@pytest.fixture
def docker(db, monkeypatch):
    monkeypatch.chdir(REPO / "backend")              # main mounts static/ from its folder
    import main
    import p2p_chat
    from config import settings
    dht = _dht()
    monkeypatch.setattr(main, "_dht_service", dht)
    monkeypatch.setattr(main, "_upnp", None)
    monkeypatch.setattr(main, "_volunteer", None)
    monkeypatch.setattr(settings, "p2p_sync_port", NAMED)
    monkeypatch.setattr(settings, "p2p_announce_port", 0)
    monkeypatch.setattr(p2p_chat, "_client", _verdict("reachable", NAMED, main._announce_port))
    monkeypatch.setattr(main, "_volunteer_identity", lambda: db.identity)
    monkeypatch.setattr(main, "_surface_answers", lambda: True)
    db.sync.sharing_changed()                        # the start's read, before anything serves
    seen = _Seen(dht, monkeypatch)
    return SimpleNamespace(main=main, dht=dht, seen=seen, client=p2p_chat._client)


def test_a_docker_nodes_dht_and_listing_follow_the_switches_through_their_events(db, docker, monkeypatch):
    """The lifespan's wiring: one hook on the sharing switches' listener and
    the relay switch's route (main._offer_follows) re-reads the offer for
    the DHT and wakes the listing; the DHT's start holds what it says."""
    main = docker.main

    async def scene():
        docker.seen.start()
        docker.dht._lane.start()
        hook = main._offer_follows(asyncio.get_running_loop())
        db.sync.sharing_hooks.append(hook)
        db.settings.relay_hooks.append(hook)
        monkeypatch.setattr(main, "_volunteer", main._build_volunteer())
        listing = asyncio.create_task(main._volunteer.run())
        await main._hold_offer()                            # the DHT's start (_dht_online)
        try:
            await _moves(db, docker.seen, after_sharing=db.sync.sharing_changed)
        finally:
            listing.cancel()
        return list(docker.dht._session.announced)
    announced = asyncio.run(scene())
    assert (_infohash("mbdump"), NAMED) in announced and (_infohash("relay"), NAMED) in announced
    assert _infohash("lbdump") not in {h for h, _ in announced}


def test_a_docker_node_reachable_only_at_another_port_holds_no_relay_and_announces_nothing(db, docker):
    """B-441 on a Docker node: a verdict made at a port it no longer names
    is not reachable there — no relay role, no relay key, every announce
    held — until a verdict at the port named."""
    main = docker.main

    async def scene():
        docker.seen.start()
        docker.dht._lane.start()
        steps = []
        for status, port in (("reachable", NAMED), ("reachable", ELSEWHERE), ("unknown", None),
                             ("cgnat", NAMED), ("reachable", NAMED)):
            docker.client.reachability, docker.client.verdict_port = status, port
            await main._apply_reachability(status, "", port)
            steps.append((main._relays(), docker.dht._announces_enabled, await docker.seen.held.get()))
        return steps
    assert asyncio.run(scene()) == [
        (True, True, ["mbdump", "relay"]),
        (False, False, ["mbdump"]),        # dumps held, every announce suppressed
        (False, True, ["mbdump"]),         # not yet checked: its best guess announced, no relay
        (False, False, ["mbdump"]),
        (True, True, ["mbdump", "relay"]),
    ]


# ---------------------------------------------------------------------------
# The launcher
# ---------------------------------------------------------------------------

@pytest.fixture
def launcher(db, monkeypatch):
    """A P2PManager over a real SyncServer on the module's database, its
    LISTENs its own; its verdict reachable at the port it names."""
    from desktop.p2p import p2p_manager
    from desktop.backend_serve import LoopsStopped
    server = SyncServer(db.dsn, node_id="ab" * 32)
    dht = _dht()
    manager = p2p_manager.P2PManager(db.dsn, {}, LoopsStopped(lambda: db.dsn))
    manager._running = True
    manager._sync_server, manager._dht_service = server, dht
    manager._http_port, manager._upnp = NAMED, None
    manager._chat_client = _verdict("reachable", NAMED, manager._announce_port)
    manager._chat_service = SimpleNamespace(db_conn=lambda: db.conn)   # the settings it reads
    manager._lan_discovery = SimpleNamespace(set_beaconing=lambda on: None)
    manager._walk = SimpleNamespace(request=lambda why: None)
    manager._mb_cycle = SimpleNamespace(request=lambda why: None)

    async def nothing():
        return None
    manager._lb_cycle = SimpleNamespace(request=lambda why: None, pages_waiting=nothing)
    manager._lock_follower = SimpleNamespace(check=lambda: None)
    manager._quiet_hours = SimpleNamespace(changed=lambda: None)
    manager._no_listener, manager._sharing_read = False, None
    manager._volunteer_identity = lambda: db.identity
    server.sharing_changed()                         # the start's reads (its listener's, later)
    server.read_dumps()
    seen = _Seen(dht, monkeypatch)
    return SimpleNamespace(manager=manager, dht=dht, seen=seen, server=server)


def test_a_launchers_dht_and_listing_follow_the_switches_through_their_notifies(db, launcher):
    """The launcher hears the owner's moves as it runs: NOTIFY sautium_sharing
    (_sharing_changed) and sautium_relay_on/off (_db_notes) — each re-reads
    the one offer for the DHT and wakes the listing."""
    manager = launcher.manager

    async def scene():
        launcher.seen.start()
        launcher.dht._lane.start()
        manager._sharing_lock, manager._offer_lock = asyncio.Lock(), asyncio.Lock()
        manager._volunteer = manager._build_volunteer()
        listing = asyncio.create_task(manager._volunteer.run())
        listeners = [asyncio.create_task(manager._sync_notification_listener()),
                     asyncio.create_task(manager._listen_for_db_notifications())]
        try:
            await _moves(db, launcher.seen)
        finally:
            manager._running = False
            for task in [listing, *listeners]:
                task.cancel()
            await asyncio.gather(listing, *listeners, return_exceptions=True)
        return list(launcher.dht._session.announced)
    announced = asyncio.run(scene())
    assert (_infohash("mbdump"), NAMED) in announced and (_infohash("relay"), NAMED) in announced


def test_a_launcher_reachable_only_at_another_port_holds_no_relay_and_announces_nothing(db, launcher):
    """B-441 on the launcher: the relay role, the relay key and the DHT's
    gate ask the verdict at the port it names — a mapping lost leaves the
    verdict at the old port, and that is no relay and no announce."""
    manager = launcher.manager
    closed = []
    launcher.server._relay_clients["cd" * 32] = object()
    launcher.server._wake.close = closed.append

    async def scene():
        launcher.seen.start()
        launcher.dht._lane.start()
        manager._offer_lock = asyncio.Lock()
        steps = []
        for status, port in (("reachable", NAMED), ("reachable", ELSEWHERE), ("reachable", NAMED)):
            manager._chat_client.reachability, manager._chat_client.verdict_port = status, port
            await manager._apply_reachability(status, "", port)
            steps.append((manager._relays(), launcher.dht._announces_enabled,
                          await launcher.seen.held.get(), list(closed)))
        return steps
    assert asyncio.run(scene()) == [
        (True, True, ["mbdump", "relay"], []),
        (False, False, ["mbdump"], ["cd" * 32]),    # the strangers it carried let go
        (True, True, ["mbdump", "relay"], ["cd" * 32]),
    ]


# ---------------------------------------------------------------------------
# Both runtimes: the events' safety net
# ---------------------------------------------------------------------------

def _fails_once(read):
    """What the node offers, read as `read` does — but the read the next
    event makes (once `armed`) is one the database did not answer."""
    async def offer():
        if offer.armed:
            offer.armed = False
            raise psycopg2.OperationalError("the server closed the connection unexpectedly")
        return await read()
    offer.armed = False
    return offer


@pytest.mark.parametrize("runtime", ["docker", "launcher"])
def test_a_switchs_move_whose_read_failed_is_held_at_the_next_cap_step(db, runtime, request, monkeypatch):
    """The read at a switch's move can fail (the database); the DHT then
    holds what it held, and nothing else may come to move it — a reconnect
    of the sharing listener tells only a change. The relay cap step, every
    REANNOUNCE_INTERVAL on both runtimes and whatever the relay switch says,
    reads the offer again: the key withdrawn there lapses at the DHT's
    expiry instead of being re-announced for as long as no other event
    comes (P2P-OFFER-1's review F3)."""
    node = request.getfixturevalue(runtime)
    monkeypatch.setattr(dht_service, "REANNOUNCE_INTERVAL", 0)
    if runtime == "docker":
        owner = node.main
        offer = _fails_once(owner._offer)
        monkeypatch.setattr(owner, "_offer", offer)
    else:
        owner = node.manager
        offer = owner._offer = _fails_once(owner._offer)

    async def scene():
        node.seen.start()
        node.dht._lane.start()
        if runtime == "launcher":
            owner._offer_lock = asyncio.Lock()
        await owner._hold_offer()
        await node.seen.offered(held=["mbdump", "relay"])
        await asyncio.to_thread(_owner, db, relay_enabled=False)
        offer.armed = True
        await owner._hold_offer()                         # the move's read, unanswered
        kept = sorted(node.dht._capabilities)
        steps = asyncio.create_task(owner._relay_cap_loop())
        try:
            await node.seen.offered(held=["mbdump"])
        finally:
            if runtime == "launcher":
                owner._running = False
            steps.cancel()
            await asyncio.gather(steps, return_exceptions=True)
        return kept
    assert asyncio.run(scene()) == ["mbdump", "relay"]


# ---------------------------------------------------------------------------
# The DHT's own half
# ---------------------------------------------------------------------------

def test_the_dhts_gate_is_the_verdict_at_the_port_announced():
    """Every announce goes out while the verdict is unknown or reachable at
    the port announced; a move of that port asks the gate again, so a
    verdict made at the old one holds them."""
    dht = _dht()
    seen = []
    for step in (lambda: dht.set_verdict("reachable", NAMED),
                 lambda: dht.set_announce_port(ELSEWHERE),      # the mapping moved: no verdict there
                 lambda: dht.set_verdict("reachable", ELSEWHERE),
                 lambda: dht.set_verdict("unreachable", None),
                 lambda: dht.set_verdict("unknown", None),
                 lambda: dht.set_verdict("cgnat", ELSEWHERE),
                 lambda: dht.set_verdict("reachable", NAMED),     # a verdict at a port not announced
                 lambda: dht.set_announce_port(NAMED)):
        step()
        seen.append(dht._announces_enabled)
    assert seen == [True, False, True, False, True, False, False, True]


def test_a_capability_held_is_announced_once_and_a_suppressed_one_waits_for_the_cycle(monkeypatch):
    """hold_offer runs at every event that may move the offer: a key it
    already holds is not announced again (the re-announce cycle keeps it),
    one it newly holds is, and one held while announces are suppressed is
    kept for the cycle, never sent."""
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.0)
    dht = _dht()

    async def scene():
        dht._lane.start()
        await dht.hold_offer({"mbdump", "sync"})
        await dht.hold_offer({"mbdump", "relay"})
        first = list(dht._session.announced)
        dht.set_verdict("cgnat", NAMED)
        await dht.hold_offer({"mbdump", "lbdump"})
        return first, list(dht._session.announced), sorted(dht._capabilities)
    first, after, held = asyncio.run(scene())
    assert first == [(_infohash("mbdump"), NAMED), (_infohash("relay"), NAMED)]
    assert after == first and held == ["lbdump", "mbdump"]
