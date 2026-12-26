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
from tests.p2p.pinned_peer import Node, tls_context  # noqa: E402

DUMP, ASKER, STRANGER = Node("dump"), Node("asker"), Node("stranger")


class Peer:
    """A dump node's peer surface: /health and /api/mb/search over TLS bound
    to DUMP's key, recording who signed each search — as the launcher's
    surface reads the request target (aiohttp's raw path) and as the Docker
    node's does (serving.request_target)."""

    def __init__(self):
        self.searches: list = []
        self.healths = 0
        self.loop = asyncio.new_event_loop()
        self.port = None
        ready = threading.Event()
        self.thread = threading.Thread(target=self._serve, args=(ready,), daemon=True)
        self.thread.start()
        assert ready.wait(10)

    async def _health(self, request):
        self.healths += 1
        return web.json_response({"type": "sautium-peer", "node_id": DUMP.pub, "mb_dump": True})

    async def _search(self, request):
        from serving import request_target
        path, _, query = request.raw_path.partition("?")
        signers = [peer_auth.verify_request(request.headers, DUMP.pub, "GET", target, b"")
                   for target in (request.raw_path, request_target(
                       {"raw_path": path.encode("latin-1"), "path": request.path,
                        "query_string": query.encode("latin-1")}))]
        assert signers[0] == signers[1]
        self.searches.append((request.query.get("q"), *signers[0]))
        return web.json_response({"artists": [{"gid": "g-1", "name": request.query.get("q")}]})

    def _serve(self, ready):
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/api/mb/search", self._search)
        self.runner = web.AppRunner(app)
        self.loop.run_until_complete(self.runner.setup())
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=tls_context(DUMP))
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
        self.thread.join(10)
        self.loop.close()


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
    exchange on the client kept for it. A search beside one in flight takes a
    client of its own, which asks its own /health."""
    import mb_discovery
    peer.searches.clear()
    peer.healths = 0
    asked = "Björk & Sigur Rós/~?"
    _list(node, [{"url": peer.url, "kind": "dump", "node": DUMP.pub}])
    out = mb_discovery.remote_search(asked)
    assert out == {"status": "ok", "artists": [{"gid": "g-1", "name": asked}], "node": peer.url}
    assert mb_discovery.remote_search("klaus schulze")["status"] == "ok"
    assert peer.healths == 1
    (kept, in_use), = mb_discovery._remote_clients.values()
    assert kept.connect_timeout == mb_discovery.REMOTE_CONNECT_S    # an address that answers nothing
    with in_use:
        assert mb_discovery.remote_search("ash ra tempel")["status"] == "ok"
    assert peer.healths == 2
    assert peer.searches == [(q, ASKER.pub, None) for q in (asked, "klaus schulze", "ash ra tempel")]


class Sources:
    """Several nodes with the dump, each with its answer and what it takes to
    give it, on a clock the test holds: the pinned peer client's stand-in, for
    what a search asks whom."""

    def __init__(self, monkeypatch, answers: dict):
        import mb_discovery
        import desktop.api_client as api_client
        self.answers, self.now, self.asked = answers, 1000.0, []
        sources = self

        class Client:
            def __init__(self, url, **kwargs):
                self.url, self.peer_pubkey, self.seen_pubkey = url, "k", None
                self.last_http_error = self.connect_timeout = self.session_deadline = None

            def mb_search(self, q):
                names, takes = sources.answers[self.url]
                sources.asked.append((self.url, round(self.session_deadline - sources.now, 1)))
                sources.now += min(takes, self.session_deadline - sources.now)
                if names is None or takes > 5:
                    return None
                return {"artists": [{"name": n} for n in names]}
        monkeypatch.setattr(api_client, "BackendAPIClient", Client)
        monkeypatch.setattr(mb_discovery, "time", SimpleNamespace(monotonic=lambda: self.now))


def test_an_empty_answer_of_one_node_is_not_the_last_word(node, monkeypatch):
    """Another is asked, in what is left of the empty one's own time; a third
    is not; and one node's empty answer stands where no other has another."""
    import mb_discovery

    def ask(answers):
        monkeypatch.setattr(mb_discovery, "_remote_hits", {})
        monkeypatch.setattr(mb_discovery, "_remote_rr", 0)
        monkeypatch.setattr(mb_discovery, "_remote_clients", {})
        _list(node, [{"url": u, "kind": "dump", "node": "k"} for u in answers])
        sources = Sources(monkeypatch, answers)
        out = mb_discovery.remote_search("nina vale")
        return [a["name"] for a in out.get("artists", [])], out["status"], out.get("node"), sources.asked

    assert ask({"a": ([], 0.5), "b": (["Nina Vale"], 0.5)}) == (["Nina Vale"], "ok", "b", [("a", 5.0), ("b", 4.5)])
    assert ask({"a": (["Nina Vale"], 0.5), "b": ([], 0.5)}) == (["Nina Vale"], "ok", "a", [("a", 5.0)])
    assert ask({"a": ([], 1), "b": ([], 1), "c": (["Nina Vale"], 1)}) == ([], "ok", "b", [("a", 5.0), ("b", 4.0)])
    assert ask({"a": ([], 1)}) == ([], "ok", "a", [("a", 5.0)])
    # the second fails: the next is asked in what is left, and nobody waits past the five seconds
    assert ask({"a": ([], 1), "b": (None, 1), "c": (["Nina Vale"], 1)}) == (
        ["Nina Vale"], "ok", "c", [("a", 5.0), ("b", 4.0), ("c", 3.0)])
    assert ask({"a": ([], 1), "b": (None, 9), "c": (["Nina Vale"], 1)}) == ([], "ok", "a", [("a", 5.0), ("b", 4.0)])
    # too short to reach another: not asked, and it spends nothing of its own
    assert ask({"a": ([], 4), "b": (["Nina Vale"], 0.5)}) == ([], "ok", "a", [("a", 5.0)])
    # a node that did not answer first costs its own time, as it did
    assert ask({"a": (None, 9), "b": ([], 1), "c": (["Nina Vale"], 1)}) == (
        ["Nina Vale"], "ok", "c", [("a", 5.0), ("b", 5.0), ("c", 4.0)])


@pytest.mark.parametrize("status", [400, 422])
def test_a_node_that_refuses_one_character_is_still_a_source(node, monkeypatch, status):
    """The nodes up to 0.3.23, the launcher's surface and the Docker node's:
    another is asked, its client stays, no new probe is called for, and where
    no other answers the person hears that two characters are needed."""
    import mb_discovery
    from fastapi import HTTPException
    from routers import discovery
    calls, answers = [], {"old": status, "new": [{"name": "椎名林檎"}]}

    class Client:
        def __init__(self, url, **kwargs):
            self.url, self.peer_pubkey, self.seen_pubkey, self.last_http_error = url, "k", "k", None

        def mb_search(self, q):
            calls.append((self.url, q))
            answer = answers[self.url]
            self.last_http_error = answer if isinstance(answer, int) else None
            return None if isinstance(answer, int) else {"artists": answer}
    import desktop.api_client as api_client
    monkeypatch.setattr(api_client, "BackendAPIClient", Client)
    monkeypatch.setattr(mb_discovery, "_ask_for_sources", lambda: pytest.fail("the sources were asked for again"))
    _list(node, [{"url": u, "kind": "dump", "node": "k"} for u in ("old", "new")])
    assert mb_discovery.remote_search("椎") == {"status": "ok", "artists": [{"name": "椎名林檎"}], "node": "new"}
    assert calls == [("old", "椎"), ("new", "椎")]
    _list(node, [{"url": "old", "kind": "dump", "node": "k"}])
    with pytest.raises(HTTPException) as refused:
        discovery.mb_search(q="椎", limit=5)
    assert refused.value.status_code == 422 and "two characters" in refused.value.detail
    assert [url for url, *_ in mb_discovery._remote_clients] == ["old"]


def test_a_channel_another_key_holds_is_no_answer(node, peer, monkeypatch, caplog):
    """Listed under STRANGER's key: the peer at that address is DUMP, so the
    pin refuses the handshake, no search is sent, the log says which node
    answered, and the sources are asked for again."""
    import logging

    import mb_discovery
    peer.searches.clear()
    asked = []
    monkeypatch.setattr(mb_discovery, "db_execute", lambda sql, *a: asked.append(sql))
    _list(node, [{"url": peer.url, "kind": "dump", "node": STRANGER.pub}])
    with caplog.at_level(logging.INFO, logger=mb_discovery.__name__):
        assert mb_discovery.remote_search("tangerine dream") == {"status": "no_peers"}
    assert peer.searches == [] and asked == ["NOTIFY sautium_mb_sources_request"]
    assert mb_discovery._remote_clients == {}
    assert [r.getMessage() for r in caplog.records if r.name == mb_discovery.__name__] == [
        f"MB remote search via {peer.url} failed: another node answers there "
        f"({DUMP.pub[:16]}…, listed {STRANGER.pub[:16]}…)"]


def test_a_click_to_mints_slice_read_is_pinned_to_the_listed_key(node, peer, monkeypatch):
    import mb_discovery
    from desktop.api_client import BackendAPIClient
    from desktop.mb_slice_client import MBSliceClient
    made = []
    real = BackendAPIClient.__init__

    def client(self, *args, **kwargs):
        made.append(kwargs.get("expected_pubkey"))
        real(self, *args, **kwargs)

    # The classes' own methods, never the modules' names: a module first
    # imported here (sync_walk, slice_sources, the cycles) would keep a
    # stand-in under the name for the rest of the process
    monkeypatch.setattr(BackendAPIClient, "__init__", client)
    monkeypatch.setattr(MBSliceClient, "run", lambda self, names: {"error": "test"})
    _list(node, [{"url": peer.url, "kind": "replica", "node": STRANGER.pub},
                 {"url": peer.url, "kind": "dump", "node": DUMP.pub}])
    assert mb_discovery._fetch_remote_slice("Tangerine Dream") == {"ok": False, "retry_after": None}
    assert made == [STRANGER.pub, DUMP.pub]


def test_a_map_with_no_keys_is_no_map_yet(node, monkeypatch):
    """A map written before the sources carried their keys: nothing is
    dialled, the chip says the sources are being looked for, and a search
    asks the cycle for the probe that writes the map again."""
    import mb_discovery
    from desktop.api_client import BackendAPIClient
    monkeypatch.setattr(BackendAPIClient, "__init__",
                        lambda *a, **kw: pytest.fail("a source with no key was dialled"))
    asked = []
    monkeypatch.setattr(mb_discovery, "db_execute", lambda sql, *a: asked.append(sql))
    _list(node, [{"url": "https://198.51.100.9:8801", "kind": "dump"},
                 {"url": "https://198.51.100.10:8801", "kind": "replica"}])
    assert mb_discovery.remote_sources() == []
    assert not mb_discovery.remote_available()
    assert mb_discovery.state() == {"available": False, "remote": False, "state": "searching"}
    assert mb_discovery.remote_search("sade") == {"status": "no_peers"}
    assert asked == ["NOTIFY sautium_mb_sources_request"]
    _list(node, [])
    assert mb_discovery.state() == {"available": False, "remote": False, "state": "none"}


def test_the_cycle_writes_each_sources_key_beside_its_address(monkeypatch):
    from desktop.p2p import mb_slice_cycle
    written = {}
    cycle = mb_slice_cycle.MbSliceCycle.__new__(mb_slice_cycle.MbSliceCycle)
    cycle.db_dsn = "postgresql://unused"
    cycle._dropped = set()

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
