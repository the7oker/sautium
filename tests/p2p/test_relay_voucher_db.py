"""The voucher book (RELAY-VOUCHER-1, B-460; chat_client._vouch, the table
relay_vouchers): a node never lets more peer relays hold a live voucher of
its key than a relay's count (relay_admit.MAX_OTHERS) lets carry it, so a
stranger announcing many relay keys — each taking the voucher a dial hands
it, refusing, and proving it to whoever counts — can never make an honest
relay let the node go. A place moves only when the stream renews its
voucher, after carrying the node a while: a relay that refuses, or lets one
dial in for a moment near the end, keeps its place only to its voucher's
end and an hour; one that carries the node keeps proving it to the senders
past the voucher it was first given.

On a real PostgreSQL built from the migrations (the book is SQL), the relays
real aiohttp surfaces over TLS bound to their keys (test_relay_admit's
harness: the launcher's sync server and the Docker node's route); the DHT is
faked as test_relay_admit fakes it. The hours of the product are seconds
here."""

import asyncio
import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest
from aiohttp import web

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop.p2p import chat_client as cc, relay_admit  # noqa: E402
from desktop.p2p.chat_service import ChatService  # noqa: E402
from tests.p2p.pinned_peer import Node  # noqa: E402
from tests.p2p.test_relay_admit import (  # noqa: E402,F401
    CLIENT, HOST, LauncherRelay, Surface, _checked, _free_port, _health, _ident, _query,
    loopback_is_the_internet, surface)

PLACES = relay_admit.MAX_OTHERS
AT = ("192.0.2.1", 24001)          # where a relay of the book's own tests was dialled


@pytest.fixture
def book(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE relay_vouchers")
    yield conn
    conn.close()


@pytest.fixture
def seconds(monkeypatch):
    """The book's hours as seconds, in the product's proportions: a first
    voucher of 4, renewed 2 before its end after 2 carried, a full one of 6,
    a place kept 2 past its voucher."""
    monkeypatch.setattr(cc.ChatClient, "FIRST_VOUCHER_S", 4)
    monkeypatch.setattr(cc.ChatClient, "RENEW_BEFORE_S", 2)
    monkeypatch.setattr(cc.ChatClient, "MIN_CARRY_S", 2)
    monkeypatch.setattr(cc, "VOUCHER_TTL", 6)
    monkeypatch.setattr(ChatService, "VOUCHER_PLACE_SLACK_S", 2)


def _rows(conn, who: Node = CLIENT) -> dict:
    """relay -> its place's end (epoch seconds)."""
    with conn.cursor() as cur:
        cur.execute("SELECT encode(relay_key, 'hex'), extract(epoch FROM until)::bigint "
                    "FROM relay_vouchers WHERE client_key = %s", (bytes.fromhex(who.pub),))
        return dict(cur.fetchall())


class _Wall:
    """The voucher book's clock as the test says it (ChatClient's `clock`):
    a voucher's age is the test's to set, never the host's wall — a WSL2
    time-sync set moves it by seconds under load (B-525) — nor the real
    seconds a loaded loop takes to get somewhere (B-524)."""

    def __init__(self):
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def _node_client(dsn: str, who: Node = CLIENT, clock=time.time):
    """A node behind carrier NAT on the test's database, its own store."""
    store = ChatService(dsn, who.seed, who.pub)
    port = _free_port()
    client = cc.ChatClient(store, identity=lambda: _ident(who), announce_port=lambda: port, clock=clock)
    client.running, client.reachability = True, "cgnat"
    return client


def _with_dht(client, found: list):
    """`client`, its DHT naming `found` as the relays there are."""
    async def lookup(capability):
        return list(found)
    client.dht = SimpleNamespace(lookup_capability=lookup)
    return client


async def _recruiting_passes(client, n: int) -> None:
    """`n` of the manager's looks, each to the end of the dials it made."""
    for _ in range(n):
        await client._relay_pass()
        await asyncio.wait_for(asyncio.gather(*client._peer_relay_subs.values()), 20)


class _Refuser:
    """A stranger's relay key: it answers a voucher's dial with a refusal
    (retry after `retry_after`), keeps the voucher, and proves it to whoever
    counts — a relay that never carried the client. `untils`: the vouchers'
    ends it was handed, dial by dial."""

    def __init__(self, i: int, retry_after: int = relay_admit.REFUSAL_TTL):
        self.node, self.kept, self.untils = Node(f"stranger{i}"), None, []

        async def wake(request):
            q = request.query
            self.kept = {"client_pubkey": q["pubkey"], "invite_code": q["invite"],
                         "relay_pubkey": self.node.pub, "until": int(q["voucher_until"]),
                         "signature": q["voucher_sig"]}
            self.untils.append(self.kept["until"])
            body = dict(relay_admit.refusal(relay_admit.TOO_MANY, relays=9), retry_after=retry_after)
            return web.json_response(body, status=409)

        async def voucher(request):
            if self.kept is None or request.query.get("pubkey") != self.kept["client_pubkey"]:
                return web.json_response({"error": "no such client"}, status=404)
            return web.json_response(self.kept)
        self.surface = Surface(self.node, [("GET", "/health", _health(self.node.pub)),
                                           ("GET", "/api/relay/wake-stream", wake),
                                           ("GET", "/api/relay/voucher", voucher)])


# ---------------------------------------------------------------------------
# The harvest
# ---------------------------------------------------------------------------

def test_a_strangers_relay_keys_never_make_an_honest_relay_refuse_the_node(surface, scratch_dsn, book):
    """B-460: a stranger announcing many relay keys answers every dial of a
    node that needs a relay with a refusal and keeps the voucher. Four
    recruiting passes later — and four more after the node restarts — the
    honest relay carrying the node counts the stranger's keys among those
    that prove its voucher, and still carries it: no more than MAX_OTHERS of
    them were ever given one, each a short one."""
    async def scene():
        strangers = [_Refuser(i) for i in range(8)]
        async with surface() as relay:
            for s in strangers:
                await s.surface.__aenter__()
            try:
                stream = await relay.dial(_query(CLIENT))        # the honest relay carries the node
                assert await stream.event() == ": connected"
                ends = [("127.0.0.1", s.surface.port) for s in strangers]
                started = int(time.time())
                await _recruiting_passes(_with_dht(_node_client(scratch_dsn), ends), 4)
                first = sum(1 for s in strangers if s.kept)
                await _recruiting_passes(_with_dht(_node_client(scratch_dsn), ends), 4)  # a restart
                harvested = {s.node.pub for s in strangers if s.kept}
                lives = [s.kept["until"] - started for s in strangers if s.kept]
                relay.admissions.announced(CLIENT.pub, ends)     # the stranger announces the node's key
                await _checked(relay.admissions)
                refused = relay.admissions.refused(CLIENT.pub)
                await stream.close()
                return first, harvested, lives, refused
            finally:
                for s in strangers:
                    await s.surface.__aexit__()
    first, harvested, lives, refused = asyncio.run(scene())
    assert refused is None
    assert first == len(harvested) == PLACES
    assert set(_rows(book)) == harvested
    assert all(life <= cc.ChatClient.FIRST_VOUCHER_S + 1 for life in lives)


def test_a_relay_that_refuses_every_dial_never_moves_its_place_and_loses_it(scratch_dsn, book, seconds):
    """A stranger's relay refuses every dial with a retry of a minute, the
    shortest a client waits, so the node dials it at every look while its
    voucher lives: each dial is handed the voucher it already holds, its
    place never moves, and it is gone at the voucher's end and the place's
    slack (an hour in the product): the look at that instant takes a new
    one. The book's clock is the test's, half a second on at each look."""
    slack = ChatService.VOUCHER_PLACE_SLACK_S
    wall = _Wall()

    async def scene():
        refuser = _Refuser(0, retry_after=60)
        await refuser.surface.__aenter__()
        try:
            client = _with_dht(_node_client(scratch_dsn, clock=wall), [("127.0.0.1", refuser.surface.port)])
            rows = []
            await _recruiting_passes(client, 1)
            end = refuser.untils[0] + slack
            while wall.now + 0.5 < end:
                wall.now += 0.5
                client._relay_refused_until.clear()             # the minute it asked for, gone by
                await _recruiting_passes(client, 1)
                rows.append(_rows(book)[refuser.node.pub])
            held = list(refuser.untils)
            wall.now = end
            client._relay_refused_until.clear()
            await _recruiting_passes(client, 1)
            return held, rows, refuser.untils[len(held):], _rows(book)
        finally:
            await refuser.surface.__aexit__()
    held, rows, after, place = asyncio.run(asyncio.wait_for(scene(), 30))
    assert len(held) >= 4 and set(held) == {held[0]}             # dialled at its looks, never moved
    assert set(rows) == {held[0] + slack}
    # gone at its end and the slack: a new voucher, a new place
    anew = held[0] + slack + cc.ChatClient.FIRST_VOUCHER_S
    assert after == [anew] and list(place.values()) == [anew + slack]


# ---------------------------------------------------------------------------
# The book
# ---------------------------------------------------------------------------

def test_a_relay_keeps_its_place_and_a_new_one_takes_a_free_one(scratch_dsn, book):
    """Three relays take the places; a fourth has none, after a restart too.
    A relay in the book is handed the voucher it holds, whatever it asks but
    a renewal, and nothing is written; a renewal moves its place."""
    relays = [Node(f"r{i}").pub for i in range(PLACES + 1)]

    async def take(client):
        return [await client._vouch(r, "take", AT) for r in relays]
    started = int(time.time())
    placed = asyncio.run(take(_node_client(scratch_dsn)))
    assert placed[PLACES] is None
    assert all(started + cc.ChatClient.FIRST_VOUCHER_S <= u <= started + cc.ChatClient.FIRST_VOUCHER_S + 1
               for u in placed[:PLACES])
    rows = _rows(book)
    assert rows == {r: placed[i] + ChatService.VOUCHER_PLACE_SLACK_S
                    for i, r in enumerate(relays[:PLACES])}

    async def again(client):
        return ([await client._vouch(relays[0], how, AT) for how in ("take", "keep")],
                await client._vouch(relays[PLACES], "take", AT), await client._vouch(relays[PLACES], "keep", AT))
    kept, fourth, unheld = asyncio.run(again(_node_client(scratch_dsn)))      # a restart
    assert kept == [placed[0], placed[0]] and fourth is None and unheld is None
    assert _rows(book) == rows

    async def renew(client):
        return await client._vouch(relays[1], "renew", AT), await client._vouch(relays[PLACES], "renew", AT)
    renewed, stranger = asyncio.run(renew(_node_client(scratch_dsn)))
    assert renewed >= started + cc.VOUCHER_TTL and stranger is None
    assert _rows(book) == {**rows, relays[1]: renewed + ChatService.VOUCHER_PLACE_SLACK_S}


def test_a_restart_dials_its_books_relays_where_the_dht_no_longer_names_them(scratch_dsn, book):
    """The DHT's reply is a sample: a restart whose lookup names none of the
    relays holding its places still dials them, at the address each was
    last dialled on — else the places they hold would keep it from relays
    for up to a day."""
    async def scene():
        kept, other = _Refuser(0, retry_after=60), _Refuser(1, retry_after=60)
        for r in (kept, other):
            await r.surface.__aenter__()
        try:
            await _recruiting_passes(
                _with_dht(_node_client(scratch_dsn), [("127.0.0.1", kept.surface.port)]), 1)
            await _recruiting_passes(
                _with_dht(_node_client(scratch_dsn), [("127.0.0.1", other.surface.port)]), 1)
            return kept.untils, other.untils
        finally:
            for r in (kept, other):
                await r.surface.__aexit__()
    kept, other = asyncio.run(scene())
    assert len(kept) == 2 and kept[0] == kept[1] and len(other) == 1


def test_a_lapsed_place_frees_and_another_key_keeps_a_book_of_its_own(scratch_dsn, book):
    """A place that lapsed is free again. A key the node signs with since
    (a rotation, another account) starts an empty book, and the first key's
    places stay until they lapse: switched back, it finds them."""
    relays = [Node(f"l{i}").pub for i in range(PLACES + 1)]

    async def fill(client):
        return [await client._vouch(r, "take", AT) for r in relays]
    assert asyncio.run(fill(_node_client(scratch_dsn)))[PLACES] is None
    with book.cursor() as cur:
        cur.execute("UPDATE relay_vouchers SET until = now() - interval '1 second' WHERE relay_key = %s",
                    (bytes.fromhex(relays[0]),))

    async def one(client, relay, how="take"):
        return await client._vouch(relay, how, AT)
    assert asyncio.run(one(_node_client(scratch_dsn), relays[0], "keep")) is None
    assert asyncio.run(one(_node_client(scratch_dsn), relays[PLACES])) is not None
    assert set(_rows(book)) == set(relays[1:])

    other = Node("other")
    assert asyncio.run(one(_node_client(scratch_dsn, other), relays[0])) is not None
    assert set(_rows(book, other)) == {relays[0]} and set(_rows(book)) == set(relays[1:])
    assert asyncio.run(one(_node_client(scratch_dsn), relays[1], "keep")) is not None   # back
    assert asyncio.run(one(_node_client(scratch_dsn), relays[0])) is None               # still full


def test_a_peer_stream_without_a_place_ends_without_a_dial(scratch_dsn, book):
    """A task that retried a dead relay past its place's life, another relay
    holding the place since: it ends, and no voucher leaves for it."""
    others = [Node(f"o{i}").pub for i in range(PLACES)]
    resolved = []

    async def scene():
        client = _node_client(scratch_dsn)
        for r in others:
            assert await client._vouch(r, "take", AT) is not None

        async def resolve():
            resolved.append(1)
            return None, ("127.0.0.1", _free_port())
        await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, is_master=False), 10)
    asyncio.run(scene())
    assert resolved == [1] and set(_rows(book)) == set(others)


def test_the_masters_voucher_takes_no_place(scratch_dsn, book, monkeypatch):
    """The book full, a node behind NAT still hands the master its voucher —
    relay #0's place is its own, outside the book."""
    import aiohttp
    others = [Node(f"m{i}").pub for i in range(PLACES)]
    urls = []
    client = _node_client(scratch_dsn)

    class Resp:
        status, headers = 503, {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, allow_redirects=True):
            urls.append(url)
            client.running = False
            return Resp()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **k: None)
    monkeypatch.setattr(cc, "pinned_ssl_context", lambda *a: None)

    async def scene():
        for r in others:
            assert await client._vouch(r, "take", AT) is not None

        async def resolve():
            return {"id": 1}, ("192.0.2.9", 8801)
        await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, is_master=True), 10)
    asyncio.run(scene())
    assert len(urls) == 1 and "&voucher_sig=" in urls[0]
    assert set(_rows(book)) == set(others)


# ---------------------------------------------------------------------------
# The renewal (F3)
# ---------------------------------------------------------------------------

def _heard_relay(monkeypatch, signed: list) -> LauncherRelay:
    """A launcher relay that carries strangers and answers who it is, the end
    of each dial's voucher noted in `signed`."""
    relay = LauncherRelay(monkeypatch, friend=False)

    async def heard(request):
        signed.append(int(request.query["voucher_until"]))
        return await relay.srv.handle_wake_stream(request)
    relay.surface = Surface(HOST, [("GET", "/health", _health(HOST.pub)),
                                   ("GET", "/api/relay/wake-stream", heard),
                                   ("GET", "/api/relay/voucher", relay.srv.handle_relay_voucher)])
    return relay


def test_a_relay_that_carries_the_node_renews_and_keeps_proving_it_past_its_first_voucher(
        scratch_dsn, book, monkeypatch, seconds):
    """F3: a voucher lapses under a live stream unless renewed, and the
    senders' test (voucher_holder) then finds nothing at a relay that still
    carries the node. A relay that carried the node long enough is dialled
    again before its voucher's end, with a full one — and past the first
    voucher's end it still proves the node's to the senders. The book's clock
    stands, so both ends are known; the full voucher's is an hour, as the
    relay and the senders judge a voucher by the real one."""
    monkeypatch.setattr(cc, "VOUCHER_TTL", 3600)
    signed = []
    relay = _heard_relay(monkeypatch, signed)
    wall = _Wall()
    full = int(wall.now) + cc.VOUCHER_TTL

    async def scene():
        async with relay:
            client = _node_client(scratch_dsn, clock=wall)
            first = await client._vouch(HOST.pub, "take", ("127.0.0.1", relay.port))  # the recruiter's

            async def resolve():
                return None, ("127.0.0.1", relay.port)
            task = asyncio.create_task(client._relay_subscription_loop(HOST.pub, resolve, is_master=False))
            try:
                async with asyncio.timeout(20):
                    while relay.clients().get(CLIENT.pub, {}).get("until") != full:
                        await asyncio.sleep(0.01)
                while (left := first - time.time()) >= 0:            # past the first voucher's end
                    await asyncio.sleep(left + 0.01)
                proven = await relay_admit.proven_relays([("127.0.0.1", relay.port)], CLIENT.pub,
                                                         invite=CLIENT.invite)
                return first, proven, task.done()
            finally:
                client.running = False
                task.cancel()
    first, proven, ended = asyncio.run(scene())
    assert [pk for pk, _ in proven] == [HOST.pub] and not ended
    # the first dial's voucher is the recruiter's short one, the renewal's a full one
    assert signed == [first, full]
    assert _rows(book)[HOST.pub] == full + ChatService.VOUCHER_PLACE_SLACK_S


def test_a_relay_let_in_for_a_moment_near_its_vouchers_end_gets_no_renewal(
        scratch_dsn, book, monkeypatch, seconds, caplog):
    """A relay in the book refuses the node's dials until its voucher's
    last hour, then lets one in: however long it holds it from there, it has
    not carried the node MIN_CARRY_S by the end, so no renewal comes — the
    stream ends with the voucher and the place is never moved. The book's
    clock is the test's: the dial is in the voucher's last hour however long
    the loop takes to make it (B-524: a wall set or a stall of 1.5 s put the
    test's sleep past the end, and no dial came)."""
    caplog.set_level(logging.INFO, logger=cc.logger.name)
    signed = []
    relay = _heard_relay(monkeypatch, signed)
    wall = _Wall()

    async def scene():
        async with relay:
            client = _node_client(scratch_dsn, clock=wall)
            until = await client._vouch(HOST.pub, "take", ("127.0.0.1", relay.port))
            # its voucher's last "hour", less than MIN_CARRY_S before its end
            last = cc.ChatClient.MIN_CARRY_S - 0.5
            wall.now = until - last

            async def resolve():
                return None, ("127.0.0.1", relay.port)
            loop = asyncio.get_running_loop()
            began = loop.time()
            await asyncio.wait_for(
                client._relay_subscription_loop(HOST.pub, resolve, is_master=False), 10)
            return until, last, loop.time() - began
    until, last, held = asyncio.run(scene())
    assert len(signed) == 1                                          # one dial, no renewal
    assert held >= last - 0.1                                        # carried to its voucher's end...
    assert "its voucher lapsed before the stream carried us long enough" in caplog.text   # ...and let go there
    assert _rows(book) == {HOST.pub: until + ChatService.VOUCHER_PLACE_SLACK_S}


# ---------------------------------------------------------------------------
# The delta
# ---------------------------------------------------------------------------

def test_the_delta_drops_the_old_relay_list_and_runs_again_as_a_no_op(book):
    """126 on a node that ran the files before it: the table as 001 makes
    it (here already, the migrations ran), the settings key the book replaces
    gone; run again, it changes nothing."""
    sql = (REPO / "desktop/migrations/126_relay_vouchers.sql").read_text(encoding="utf-8")
    table = sql[sql.index("CREATE TABLE IF NOT EXISTS relay_vouchers"):]
    baseline = (REPO / "desktop/migrations/001_initial.sql").read_text(encoding="utf-8")
    assert table[:table.index(");") + 2] in baseline                  # 001's block, the same DDL
    relay = Node("kept").pub
    with book.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('p2p.relay_pubkeys', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (f'["{relay}"]',))
        cur.execute("INSERT INTO relay_vouchers VALUES (%s, %s, now() + interval '1 hour', %s, %s)",
                    (bytes.fromhex(CLIENT.pub), bytes.fromhex(relay)) + AT)
        cur.execute(sql)
        cur.execute("SELECT count(*) FROM user_settings WHERE key = 'p2p.relay_pubkeys'")
        assert cur.fetchone()[0] == 0
        cur.execute(sql)
    assert set(_rows(book)) == {relay}
