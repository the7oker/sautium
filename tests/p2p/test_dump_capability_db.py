"""A MusicBrainz dump loaded while a node runs is served at once — /health,
the slice and search routes and the DHT's `mbdump` capability — with no
restart, on the launcher (P2PManager + SyncServer) and on the Docker runtime
(main + p2p_app) alike; its deletion withdraws it the same way (NODE-FIXES-2,
B-211). Until 2026-12-01 the launcher read the capability once, at its start:
the Mac's dump, loaded under a running launcher, stayed invisible to the
network until a restart.

On a real PostgreSQL built from the migrations. The dump job is the loader's
own (`mb_dump_load.download_and_load`, `delete_dump`) — its end and its
notification as they run on a node; the download and the archive's COPY are
stood in for by one row in each wire table. libtorrent's session is a
recorder: what the DHT asked it to announce."""

import asyncio
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")

lt = pytest.importorskip("libtorrent")

from desktop.p2p import birth_cert, dht_service, mb_slice_queries, sync_queries  # noqa: E402
from desktop.p2p.dht_service import DHTService, capability_infohash  # noqa: E402
from desktop.p2p.sync_server import SyncServer  # noqa: E402

VERSION = "20261128-002205"
WAIT_S = 20


def _value(data_type: str):
    return {"integer": 1, "smallint": 1, "bigint": 1, "boolean": False, "uuid": str(uuid.uuid4()),
            "timestamp with time zone": "2026-11-28T00:00:00Z", "date": "2026-11-28",
            "numeric": 1, "double precision": 1.0}.get(data_type, "x")


def _fill(conn) -> None:
    """What a full load's COPY leaves: a row in every wire table."""
    with conn.cursor() as cur:
        for table in mb_slice_queries.SLICE_TABLES:
            cur.execute("""SELECT column_name, data_type FROM information_schema.columns
                            WHERE table_schema = 'public' AND table_name = %s
                              AND is_nullable = 'NO' AND column_default IS NULL""", (table,))
            cols = cur.fetchall()
            if cols:
                cur.execute(f"INSERT INTO {table} ({', '.join(c for c, _ in cols)}) "
                            f"VALUES ({', '.join(['%s'] * len(cols))})", [_value(t) for _, t in cols])
            else:
                cur.execute(f"INSERT INTO {table} DEFAULT VALUES")


class _Session:
    """libtorrent's session as the DHT's announces reach it."""

    def __init__(self):
        self.announced = []

    def status(self):
        return SimpleNamespace(dht_nodes=80)

    def dht_announce(self, sha1, port, flags):
        self.announced.append(str(sha1))


def _infohash(capability: str) -> str:
    return str(lt.sha1_hash(capability_infohash(capability)))


@pytest.fixture
def node(scratch_dsn, monkeypatch, tmp_path):
    """A node with no dump, its pool on the scratch database, the loader's
    download and COPY stood in for; `dht` a DHTService whose holds are said
    on `holds` (an asyncio queue made in the scene's loop)."""
    import db_pool
    import mb_dump_load
    from canon import genres
    pool = db_pool.WaitedPool(1, 8, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(db_pool, "_lane_pools", {"chat": pool, "peer": pool})
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE " + ", ".join(mb_slice_queries.SLICE_TABLES))
        cur.execute("DELETE FROM user_settings WHERE key = %s", (mb_slice_queries.DB_VERSION_KEY,))
    monkeypatch.setattr(mb_dump_load, "latest_version", lambda: VERSION)
    monkeypatch.setattr(mb_dump_load, "loaded_version", lambda: None)
    monkeypatch.setattr(mb_dump_load, "expected_sha256", lambda version, archive: "")
    monkeypatch.setattr(mb_dump_load, "download", lambda version, archive, *a: str(
        (tmp_path / archive).touch() or tmp_path / archive))
    archives = mb_dump_load._archives()

    def stream_load(archive, version, cb, **kw):
        if archive == archives[0]:                 # the load's COPY, once for all its archives
            _fill(conn)
    monkeypatch.setattr(mb_dump_load, "_look", lambda *a: None)
    monkeypatch.setattr(mb_dump_load, "stream_load", stream_load)
    monkeypatch.setattr(mb_dump_load, "load_genre_list", lambda cb: 0)
    monkeypatch.setattr(genres, "refresh_album_mb_genres", lambda cb: None)
    monkeypatch.setattr(mb_dump_load, "_rename_composers", lambda why: None)
    monkeypatch.setattr(mb_dump_load, "_DATA", str(tmp_path))
    monkeypatch.setattr(mb_dump_load, "VERSION_PATH", str(tmp_path / "VERSION"))
    monkeypatch.setattr(birth_cert, "served_certificate", lambda *a: None)

    # A key's announce takes a turn on the lane (RELAY-ADMIT-1): the lane
    # runs on the scene's loop, at no spacing here.
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.0)
    dht = DHTService(sharing_enabled=lambda: True, listen_port=0, http_port=4242)
    dht._session = _Session()
    holds: list = []
    real = dht.hold_capability

    async def hold(capability, held):
        await real(capability, held)
        await holds[0].put((capability, held))
    dht.hold_capability = hold

    async def said() -> dict:
        """The next pass over the capability keys (what the node offers, read
        whole: dht_service.CAPABILITY_KEYS), as the DHT holds them."""
        out = {}
        while len(out) < len(dht_service.CAPABILITY_KEYS):
            capability, held = await asyncio.wait_for(holds[0].get(), WAIT_S)
            out[capability] = held
        return out

    yield SimpleNamespace(dsn=scratch_dsn, loader=mb_dump_load, dht=dht, said=said,
                          start=lambda: (holds.append(asyncio.Queue()), dht._lane.start()))
    conn.close()
    pool.closeall()


def test_a_launcher_serves_a_dump_loaded_while_it_runs_and_withdraws_one_deleted(node, monkeypatch):
    from desktop.p2p import p2p_manager
    monkeypatch.setattr(sync_queries, "holdings_summary", lambda: None)
    server = SyncServer(node.dsn, node_id="ab" * 32)
    server._json_response = lambda request, body: body
    server._serving_enabled = lambda: True
    asked = []

    async def nothing():
        return None

    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager.db_dsn, manager._running = node.dsn, True
    manager._sync_server, manager._dht_service = server, node.dht
    manager._walk = SimpleNamespace(request=lambda why: None)
    manager._mb_cycle = SimpleNamespace(request=lambda why: asked.append(("mb", why)))
    manager._lb_cycle = SimpleNamespace(request=lambda why: asked.append(("lb", why)),
                                        pages_waiting=nothing)
    manager._lock_follower = SimpleNamespace(check=lambda: None)
    manager._quiet_hours = SimpleNamespace(changed=lambda: None)
    manager._sharing_changed = nothing
    manager._loops_stopped = SimpleNamespace(stopped=lambda name, channels, e: None, tell=lambda: None)
    manager.config, manager._chat_client, manager._volunteer = {}, None, None
    manager._http_port, manager._upnp = 4242, None
    manager._read_setting = lambda key: None           # relaying on, by its default

    async def scene():
        manager._offer_lock = asyncio.Lock()
        node.start()
        listening = asyncio.create_task(manager._sync_notification_listener())
        first = await node.said()                      # the LISTEN's own read
        before = await server.handle_health(None)
        await asyncio.to_thread(node.loader.download_and_load)
        loaded = await node.said()
        after = await server.handle_health(None), server.mb_dump_version()
        announced = list(node.dht._session.announced)
        await asyncio.to_thread(node.loader.delete_dump)
        deleted = await node.said()
        gone = await server.handle_health(None)
        manager._running = False
        listening.cancel()          # as the launcher's stop ends it: the wait ends with the cancel
        await asyncio.gather(listening, return_exceptions=True)
        return first, before, loaded, after, announced, deleted, gone

    first, before, loaded, after, announced, deleted, gone = asyncio.run(scene())
    # relay: on by its switch, but no verdict says this node is reachable
    assert first == {"mbdump": False, "lbdump": False, "relay": False} and before["mb_dump"] is None
    assert loaded == {"mbdump": True, "lbdump": False, "relay": False}
    assert after[0]["mb_dump"] == VERSION and after[1] == VERSION
    assert _infohash("mbdump") in announced and _infohash("lbdump") not in announced
    assert deleted == {"mbdump": False, "lbdump": False, "relay": False} and gone["mb_dump"] is None
    assert "mbdump" not in node.dht._capabilities         # not announced again by the cycle
    assert asked == [("mb", "sources"), ("mb", "sources")]


def test_a_launcher_that_serves_no_mb_slices_never_serves_its_dump(node):
    server = SyncServer(node.dsn, node_id="ab" * 32, mb_serve=False)
    _fill_and_mark(node)
    assert server.read_dumps() == (None, None) and server.mb_dump_version() is None
    assert SyncServer(node.dsn, node_id="ab" * 32).read_dumps() == (VERSION, None)


def _fill_and_mark(node) -> None:
    conn = psycopg2.connect(node.dsn)
    conn.autocommit = True
    _fill(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s)",
                    (mb_slice_queries.DB_VERSION_KEY, f'"{VERSION}"'))
    conn.close()


def test_a_docker_node_serves_a_dump_loaded_while_it_runs_and_withdraws_one_deleted(node, monkeypatch):
    monkeypatch.chdir(REPO / "backend")              # main mounts static/ from its folder
    import main
    import p2p_app
    import p2p_identity
    from desktop.p2p import sync_walk
    from routers import sync
    asked = []
    monkeypatch.setattr(sync, "_switches_read", None)
    monkeypatch.setattr(sync, "sharing_hooks", [])
    sync.sharing_changed()       # the start's read: a dump is offered only while passed on (B-440)
    monkeypatch.setattr(main, "_dht_service", node.dht)
    monkeypatch.setattr(main, "_mb_cycle", SimpleNamespace(request=lambda why: asked.append(why)))
    monkeypatch.setattr(p2p_app, "_health_counts",
                        {"at": float("-inf"), "value": None, "refresh": None, "epoch": 0})
    monkeypatch.setattr(p2p_app, "node_pubkey_hex", lambda: "cd" * 32)
    monkeypatch.setattr(p2p_app, "serving_enabled", lambda: True)
    monkeypatch.setattr(p2p_app, "carry_queries", None)
    monkeypatch.setattr(p2p_identity, "served_certificate", lambda settings: None)
    running = [True]

    async def health() -> dict:
        answer = await p2p_app.health()
        if p2p_app._health_counts["refresh"] is not None:
            await p2p_app._health_counts["refresh"]
            answer = await p2p_app.health()
        return answer

    async def scene():
        node.start()
        listening = asyncio.create_task(sync_walk.listen_notifications(
            node.dsn, main._mb_cycle_wakes(), lambda: running[0],
            on_listening=lambda: asyncio.create_task(main._dumps_changed())))
        first = await node.said()
        before = await health()
        await asyncio.to_thread(node.loader.download_and_load)
        loaded = await node.said()
        after = await health()                      # within the counts' minute: read again all the same
        announced = list(node.dht._session.announced)
        await asyncio.to_thread(node.loader.delete_dump)
        deleted = await node.said()
        gone = await health()
        running[0] = False
        listening.cancel()          # as the backend's stop ends it: the wait ends with the cancel
        await asyncio.gather(listening, return_exceptions=True)
        return first, before, loaded, after, announced, deleted, gone

    first, before, loaded, after, announced, deleted, gone = asyncio.run(scene())
    assert first == {"mbdump": False, "lbdump": False, "relay": False} and before["mb_dump"] is None
    assert loaded == {"mbdump": True, "lbdump": False, "relay": False} and after["mb_dump"] == VERSION
    assert _infohash("mbdump") in announced
    assert deleted == {"mbdump": False, "lbdump": False, "relay": False} and gone["mb_dump"] is None
    assert asked == ["sources", "sources"]


def test_a_docker_health_refresh_in_flight_at_the_dump_event_is_read_again(monkeypatch):
    """A /health refresh that read the counts before a dump job's end does
    not keep them for the counts' minute: the next /health reads again."""
    import threading
    import p2p_app
    versions = iter(["old", "new"])
    started, release = threading.Event(), threading.Event()

    def counts():
        version = next(versions)
        if version == "old":
            started.set()
            release.wait(WAIT_S)
        return {"mb_dump": version}

    monkeypatch.setattr(p2p_app, "_health_counts",
                        {"at": float("-inf"), "value": None, "refresh": None, "epoch": 0})
    monkeypatch.setattr(p2p_app, "_dump_and_slice_counts", counts)

    async def scene():
        first = asyncio.ensure_future(p2p_app._counts())
        await asyncio.to_thread(started.wait, WAIT_S)
        p2p_app.dumps_changed()                    # the event, while the refresh reads
        release.set()
        stale = await first
        meanwhile = await p2p_app._counts()        # the last counts answer while it reads again
        await p2p_app._health_counts["refresh"]
        return stale, meanwhile, await p2p_app._counts()

    stale, meanwhile, fresh = asyncio.run(scene())
    assert stale == meanwhile == {"mb_dump": "old"} and fresh == {"mb_dump": "new"}
