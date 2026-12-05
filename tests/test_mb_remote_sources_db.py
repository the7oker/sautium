"""The remote MusicBrainz search and click-to-mint read a slice source through
the pinned peer client, as every peer read is (backend/mb_discovery.py;
BACKLOG B-147, B-257): the map the slice cycle writes (mb.search_sources)
names each source's node key beside its address, the read is signed for and
pinned to that key, a channel another key holds is no answer, and an entry
with no key is no source. A real TLS peer on loopback bound to its key;
PostgreSQL for the map, built from the migrations; skipped without a
cluster."""

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend", REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")
from aiohttp import web  # noqa: E402

import mb_fakes  # noqa: E402
from desktop.p2p import peer_auth  # noqa: E402
from tests.p2p.test_witness_launcher import Node, _tls_context  # noqa: E402

DUMP, ASKER, STRANGER = Node("dump"), Node("asker"), Node("stranger")


class Peer:
    """A dump node's peer surface: /health and /api/mb/search over TLS bound
    to DUMP's key, recording who signed each search."""

    def __init__(self):
        self.searches: list = []
        self.healths = 0
        self.loop = asyncio.new_event_loop()
        self.port = None
        ready = threading.Event()
        threading.Thread(target=self._serve, args=(ready,), daemon=True).start()
        assert ready.wait(10)

    async def _health(self, request):
        self.healths += 1
        return web.json_response({"type": "sautium-peer", "node_id": DUMP.pub, "mb_dump": True})

    async def _search(self, request):
        signer, error = peer_auth.verify_request(request.headers, DUMP.pub, "GET",
                                                 request.raw_path, b"")
        self.searches.append((request.query.get("q"), signer, error))
        return web.json_response({"artists": [{"gid": "g-1", "name": request.query.get("q")}]})

    def _serve(self, ready):
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/api/mb/search", self._search)
        self.runner = web.AppRunner(app)
        self.loop.run_until_complete(self.runner.setup())
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=_tls_context(DUMP))
        self.loop.run_until_complete(site.start())
        self.port = site._server.sockets[0].getsockname()[1]
        ready.set()
        self.loop.run_forever()

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def close(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture(scope="module")
def peer():
    p = Peer()
    yield p
    p.close()


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    conn, pool, engine = mb_fakes.slice_fed(scratch_dsn, monkeypatch)
    import mb_discovery
    import p2p_identity
    from routers import sync as sync_router
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('sync.p2p_enabled', 'true'::jsonb)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    sync_router.sharing_changed()
    monkeypatch.setattr(mb_discovery, "_remote_hits", {})
    monkeypatch.setattr(mb_discovery, "_remote_rr", 0)
    monkeypatch.setattr(mb_discovery, "_remote_clients", {})
    monkeypatch.setattr(p2p_identity, "peer_identity", lambda settings: peer_auth.PeerIdentity(
        pubkey=ASKER.pub, sign=ASKER.key.sign, cert_bundle=lambda: None))
    yield conn
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key IN ('sync.p2p_enabled', 'mb.search_sources')")
    sync_router.sharing_changed()
    conn.close()
    pool.closeall()
    engine.dispose()


def _list(conn, sources):
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('mb.search_sources', %s::jsonb)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (json.dumps(sources),))


def test_a_search_is_signed_for_and_pinned_to_the_listed_key(node, peer):
    """And the source's /health is asked once: the next search is one
    exchange on the client kept for it."""
    import mb_discovery
    peer.searches.clear()
    peer.healths = 0
    _list(node, [{"url": peer.url, "kind": "dump", "node": DUMP.pub}])
    out = mb_discovery.remote_search("tangerine dream")
    assert out == {"status": "ok", "artists": [{"gid": "g-1", "name": "tangerine dream"}],
                   "node": peer.url}
    assert mb_discovery.remote_search("klaus schulze")["status"] == "ok"
    assert peer.searches == [("tangerine dream", ASKER.pub, None), ("klaus schulze", ASKER.pub, None)]
    assert peer.healths == 1


def test_a_channel_another_key_holds_is_no_answer(node, peer, monkeypatch):
    """Listed under STRANGER's key: the peer at that address is DUMP, so the
    pin refuses the handshake, no search is sent, and the sources are asked
    for again."""
    import mb_discovery
    peer.searches.clear()
    asked = []
    monkeypatch.setattr(mb_discovery, "db_execute", lambda sql, *a: asked.append(sql))
    _list(node, [{"url": peer.url, "kind": "dump", "node": STRANGER.pub}])
    assert mb_discovery.remote_search("tangerine dream") == {"status": "no_peers"}
    assert peer.searches == [] and asked == ["NOTIFY sautium_mb_sources_request"]
    assert mb_discovery._remote_clients == {}


def test_a_click_to_mints_slice_read_is_pinned_to_the_listed_key(node, peer, monkeypatch):
    import mb_discovery
    import desktop.api_client as api_client
    made = []
    real = api_client.BackendAPIClient

    def client(*args, **kwargs):
        made.append(kwargs.get("expected_pubkey"))
        return real(*args, **kwargs)

    monkeypatch.setattr(api_client, "BackendAPIClient", client)
    monkeypatch.setattr("desktop.mb_slice_client.MBSliceClient", lambda api, **kw: SimpleNamespace(
        run=lambda names: {"error": "test"}, close=lambda: None))
    _list(node, [{"url": peer.url, "kind": "replica", "node": STRANGER.pub},
                 {"url": peer.url, "kind": "dump", "node": DUMP.pub}])
    assert mb_discovery._fetch_remote_slice("Tangerine Dream") == {"ok": False, "retry_after": None}
    assert made == [STRANGER.pub, DUMP.pub]


def test_an_entry_with_no_key_is_no_source(node, monkeypatch):
    """A map written before the sources carried their keys: nothing is
    dialled, the chip says there is no source, until the cycle's next probe
    writes the map again."""
    import mb_discovery
    monkeypatch.setattr("desktop.api_client.BackendAPIClient",
                        lambda *a, **kw: pytest.fail("a source with no key was dialled"))
    monkeypatch.setattr(mb_discovery, "db_execute", lambda sql, *a: None)
    _list(node, [{"url": "https://198.51.100.9:8801", "kind": "dump"}])
    assert mb_discovery.remote_sources() == []
    assert not mb_discovery.remote_available()
    assert mb_discovery.state() == {"available": False, "remote": False, "state": "none"}
    assert mb_discovery.remote_search("sade") == {"status": "no_peers"}


def test_the_cycle_writes_each_sources_key_beside_its_address(monkeypatch):
    from desktop.p2p import mb_slice_cycle
    written = {}
    cycle = mb_slice_cycle.MbSliceCycle.__new__(mb_slice_cycle.MbSliceCycle)
    cycle.db_dsn = "postgresql://unused"

    async def find():
        return [(SimpleNamespace(base_url="https://192.0.2.1:8801", peer_pubkey=DUMP.pub), DUMP.pub,
                 {"mb_dump": True}),
                (SimpleNamespace(base_url="https://192.0.2.2:8801", peer_pubkey=ASKER.pub), ASKER.pub,
                 {"mb_dump": False})], True

    cycle._sources = SimpleNamespace(find=find)
    monkeypatch.setattr(mb_slice_cycle, "write_settings", lambda dsn, values: written.update(values))
    monkeypatch.setattr(mb_slice_cycle, "notify", lambda dsn, channel: None)
    asyncio.run(cycle.find_sources())
    assert written == {mb_slice_cycle.SOURCES_KEY: [
        {"url": "https://192.0.2.2:8801", "kind": "replica", "node": ASKER.pub},
        {"url": "https://192.0.2.1:8801", "kind": "dump", "node": DUMP.pub}]}
