"""The shared sync walk (desktop/p2p/sync_walk.py) — the pieces that need
neither network nor DB: the self-address guard, the request/bind handshake,
the dead-address backoff, and what a run reads of its gap set (the plan read
only for a peer that may hold something new, once a run; the note of a peer
that had nothing new — BACKGROUND-COST-1)."""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from desktop.p2p import sync_walk
from desktop.p2p.sync_walk import SyncWalk


class _Identity:
    pubkey = "AB" * 32


class _Client:
    """Stands in for BackendAPIClient: /health answers with a fixed node key
    per address, refuses with an HTTP status, or does not answer at all."""
    answers: dict = {}
    refusals: dict = {}

    def __init__(self, base_url, peer=None, expected_pubkey=None, remote=False):
        assert remote                   # a dial of the walk's is a peer's, whatever identity it holds
        self.base_url = base_url
        self.peer_pubkey = _Client.answers.get(base_url)
        self.last_http_error = None

    def get_health(self):
        self.last_http_error = _Client.refusals.get(self.base_url)
        return {"status": "ok"} if self.peer_pubkey and not self.last_http_error else None


def _walk():
    return SyncWalk("postgresql://unused", identity=lambda: _Identity(),
                    sharing_enabled=lambda: True)


def test_own_address_is_never_a_peer(monkeypatch):
    # A DHT lookup lists us too, and a Docker node has no external IP to
    # subtract itself with — the key /health returns is the guard.
    monkeypatch.setattr(sync_walk, "BackendAPIClient", _Client)
    monkeypatch.setattr(_Client, "refusals", {})
    monkeypatch.setattr(_Client, "answers", {
        "https://198.51.100.7:8801": "ab" * 32,                    # us, via the router
        "https://198.51.100.9:21766": "cd" * 32})                  # a peer
    walk = _walk()
    assert asyncio.run(walk.connect_peer("198.51.100.7:8801")) is None
    api = asyncio.run(walk.connect_peer("198.51.100.9:21766"))
    assert api is not None and api.peer_pubkey == "cd" * 32
    assert asyncio.run(walk.connect_peer("198.51.100.10:21766")) is None   # dead


def test_request_before_bind_is_delivered():
    walk = _walk()
    walk.request("lan-peer")             # the LAN beacon fires before the loop exists

    async def go():
        walk.bind()
        assert walk._notify.is_set() and walk._reasons == {"lan-peer"}
    asyncio.run(go())


def test_a_node_that_refuses_is_busy_not_dead(monkeypatch):
    # One 429 on the master's /health used to hide it from the walk and both
    # slice families for half an hour.
    monkeypatch.setattr(sync_walk, "BackendAPIClient", _Client)
    monkeypatch.setattr(_Client, "answers", {"https://198.51.100.7:8801": "ab" * 32,
                                             "https://198.51.100.11:21766": "cd" * 32})
    monkeypatch.setattr(_Client, "refusals", {"https://198.51.100.11:21766": 429})
    walk = _walk()
    for addr in ("198.51.100.11:21766",            # busy
                 "198.51.100.10:21766",            # nothing answers
                 "198.51.100.7:8801",              # us
                 "https://198.51.100.12:22000"):   # a manual or LAN peer
        assert asyncio.run(walk.connect_peer(addr)) is None
    assert not walk.dead.backing_off("198.51.100.11:21766")
    assert walk.dead.backing_off("198.51.100.10:21766")
    assert walk.dead.backing_off("198.51.100.7:8801")
    assert not walk.dead.backing_off("https://198.51.100.12:22000")


def test_dead_address_backs_off_doubling_to_a_day(monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(sync_walk, "time", SimpleNamespace(time=lambda: clock[0]))
    dead = _walk().dead
    addr = "198.51.100.7:8801"
    delays = []
    for _ in range(8):
        dead.failed(addr)
        dead.failed(addr)            # a probe of the same window (a slice cycle's)
        assert dead.backing_off(addr)
        retry_after, _ = dead._entries[addr]
        delays.append(retry_after - clock[0])
        clock[0] = retry_after
        assert not dead.backing_off(addr)
    base, cap = sync_walk.UNREACHABLE_BACKOFF_BASE, sync_walk.UNREACHABLE_BACKOFF_MAX
    assert delays == [min(base * 2 ** n, cap) for n in range(8)]
    dead.answered(addr)
    dead.failed(addr)
    assert dead._entries[addr][0] - clock[0] == base     # an answer resets the strikes


class _Walked:
    """A walk run with its stores and peers stood in for: one artist missing,
    the DHT and the directory naming the given addresses, the master hint
    naming the master, and only `answering` addresses answering /health."""

    MASTER = ("198.51.100.99", 8801)

    def __init__(self, monkeypatch, dht_nodes, volunteers, answering, empty_handed=()):
        self.probed, self.drained, self.hint_asked, self.expected = [], [], 0, {}
        walk = _walk()
        walk.dht = SimpleNamespace(is_available=True, tail_enabled=False,
                                   set_tail_enabled=lambda mode: None)
        walk._skip_addrs = None
        for addr in empty_handed:
            walk._empty_peers[addr] = sync_walk._EmptyNote("v1", datetime(2026, 11, 1, tzinfo=timezone.utc), 1e18)

        async def db(fn, *args):
            return {"incomplete_artist_uuids": ["a1"],
                    "core_and_bulk": (["t1"], [])}.get(fn.__name__, [])

        async def lookup():
            return list(dht_nodes)

        async def connect(addr, is_lan=False, expected_pubkey=None):
            self.probed.append(addr)
            self.expected[addr] = expected_pubkey
            return (SimpleNamespace(base_url=f"https://{addr}", peer_pubkey=None)
                    if addr in answering else None)

        async def pull(addr, plan, progress, progress_cb, peer_api=None, is_lan=False):
            self.drained.append(addr)
            return {}

        async def measure(reply_size, sample, directory_total):
            return False

        def hint():
            self.hint_asked += 1
            return self.MASTER

        walk.db, walk._lookup_nodes_safe, walk.connect_peer = db, lookup, connect
        walk._sync_from_peer, walk._measure_network = pull, measure
        monkeypatch.setattr(sync_walk.node_hints, "fetch", lambda cap: list(volunteers))
        monkeypatch.setattr(sync_walk.node_hints, "total", lambda cap: None)
        monkeypatch.setattr(sync_walk.master_hint, "fetch", hint)
        asyncio.run(walk.run())


def test_the_master_hint_is_asked_when_no_node_answered_and_only_then(monkeypatch):
    # A newcomer with a dead DHT sees only directory entries that do not
    # answer: seeing them is not reaching a node, and the master is asked.
    w = _Walked(monkeypatch, dht_nodes=[("198.51.100.20", 21000)],
                volunteers=[("198.51.100.21", 21001, "ab" * 32)], answering={"198.51.100.99:8801"})
    assert w.hint_asked == 1
    assert "198.51.100.99:8801" in w.probed
    assert w.drained == ["198.51.100.99:8801"]
    # The hint names an address, never a node: only the master's key may
    # answer there, while every other address is dialled with no expectation.
    from desktop.p2p.master_node import MASTER_PUBKEY_HEX
    assert w.expected["198.51.100.99:8801"] == MASTER_PUBKEY_HEX
    assert w.expected["198.51.100.20:21000"] is None
    # It stays the last tier: not when a node answered this run — one that
    # answered lately with nothing for us included: it is probed, for its
    # /health says whether what it holds changed.
    w = _Walked(monkeypatch, dht_nodes=[("198.51.100.20", 21000)], volunteers=[],
                answering={"198.51.100.20:21000"})
    assert w.hint_asked == 0 and w.drained == ["198.51.100.20:21000"]
    w = _Walked(monkeypatch, dht_nodes=[("198.51.100.20", 21000)], volunteers=[],
                answering={"198.51.100.20:21000"}, empty_handed={"198.51.100.20:21000"})
    assert w.hint_asked == 0 and w.probed == ["198.51.100.20:21000"]


def test_each_run_reads_this_nodes_holdings_afresh(monkeypatch):
    """What a run reads once of this node's holdings for all its peers (the
    run cache the peers' clients share) is read again by the next run."""
    walk = _walk()
    walk.manual_peers = ["https://198.51.100.5:21000"]
    seen = []

    async def db(fn, *args):
        return {"incomplete_artist_uuids": ["a1"],
                "core_and_bulk": (["t1"], [])}.get(fn.__name__, [])

    async def pull(addr, plan, progress, progress_cb, peer_api=None, is_lan=False):
        seen.append(dict(walk._run_cache))
        walk._run_cache["lacking_only_instruments"] = {"t1"}
        return {}

    async def measure(reply_size, sample, directory_total):
        return False

    walk.db, walk._sync_from_peer, walk._measure_network = db, pull, measure
    monkeypatch.setattr(sync_walk.node_hints, "fetch", lambda cap: [])
    monkeypatch.setattr(sync_walk.node_hints, "total", lambda cap: None)
    monkeypatch.setattr(sync_walk.master_hint, "fetch", lambda: None)
    for _ in range(2):
        asyncio.run(walk.run())
    assert seen == [{}, {}]


# ------------------------------------------- what a run reads of its gap set

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 11, 29, 13, 0, tzinfo=timezone.utc)


class _Peer:
    """A probed peer: its holdings filter is at `version` whatever its /health
    says (`announced`, by default the same), and it answers the holdings
    request as the peer surface does — a stub when `have` is its version."""

    def __init__(self, addr, version="v1", announced=None, capabilities=("segments", "holdings"),
                 health=None):
        from desktop.p2p.bloom import BloomFilter
        self.base_url = f"https://{addr}"
        self.peer_pubkey = "cd" * 32
        self.version = version
        self.last_health = health if health is not None else {
            "sharing": True, "capabilities": list(capabilities),
            "holdings": {"version": announced or version, "tracks": 1, "instruments": 0}}
        self.session_deadline = None
        self.holdings_asked = []
        self._filter = BloomFilter.sized(10).to_dict()

    def sync_holdings(self, have=None):
        self.holdings_asked.append(have)
        if have == self.version:
            return {"version": self.version, "unchanged": True}
        return {"version": self.version, "tracks": self._filter}


class _Run:
    """A walk run against stand-ins: `reachable` peers by address (the DHT
    names them), the gap set and the tracks written since as given, each pull
    answering what `imports[addr]` says it imported and caching the peer's
    filter as a pull through it does. Records every read of the gap set,
    what each peer was asked about, and every carry offer."""

    def __init__(self, monkeypatch, walk, reachable, gaps=(["t1"], ["b1"]), minted=([], []),
                 imports=None, clock=T0):
        self.reads, self.asked, self.since, self.carried = [], {}, [], []
        imports = imports or {}

        async def db(fn, *args):
            name = fn.__name__
            if name in ("incomplete_artist_uuids", "core_and_bulk"):
                self.reads.append(name)
            if name == "gaps_since":
                self.since.append(args[0])
                return minted
            return {"incomplete_artist_uuids": ["a1"], "core_and_bulk": gaps,
                    "gaps_at": clock, "peer_refused": False}.get(name, [])

        run = self

        class _Client:
            def __init__(self, api_client, holdings_cache, **_kw):
                self.api, self.cache = api_client, holdings_cache
                self.peer_capabilities = set()

            def run_sync(self, core, bulk):
                # SyncClient's way with the filter: the cached one while it is
                # fresh, else a download
                from desktop.sync_client import HOLDINGS_MAX_AGE_S, holdings_filters
                addr = self.api.base_url.split("//")[1]
                run.asked.setdefault(addr, []).append((list(core), list(bulk)))
                self.peer_capabilities = set(self.api.last_health.get("capabilities") or [])
                from desktop.sync_client import holdings_key
                key = holdings_key(self.api)
                cached = self.cache.get(key)
                if not cached or time.time() - cached["fetched_at"] >= HOLDINGS_MAX_AGE_S:
                    self.cache[key] = cached = holdings_filters(self.api.sync_holdings(None))
                self.tested_version = cached["version"]
                return {"segments": imports.get(addr, 0)}

        async def lookup():
            return [(h, int(p)) for h, p in (a.rsplit(":", 1) for a in reachable)]

        async def probe(addrs, expected_pubkey=None):
            return [(a, reachable[a]) for a in addrs if a in reachable]

        async def measure(reply_size, sample, directory_total):
            return False

        walk.dht = SimpleNamespace(is_available=True, tail_enabled=False,
                                   set_tail_enabled=lambda mode: None)
        walk._skip_addrs = None
        walk.db, walk._lookup_nodes_safe, walk._probe_candidates = db, lookup, probe
        walk._measure_network = measure
        walk._push_to_carrier = lambda api, capabilities, progress: self.carried.append(api.base_url)
        monkeypatch.setattr(sync_walk, "SyncClient", _Client)
        monkeypatch.setattr(sync_walk.node_hints, "fetch", lambda cap: [])
        monkeypatch.setattr(sync_walk.node_hints, "total", lambda cap: None)
        monkeypatch.setattr(sync_walk.master_hint, "fetch", lambda: None)
        self.stats = asyncio.run(walk.run())


ADDR = "198.51.100.20:21000"


def test_a_run_with_no_reachable_peer_reads_no_gap_set(monkeypatch):
    r = _Run(monkeypatch, _walk(), reachable={})
    assert r.reads == [] and r.asked == {}


def test_the_gap_set_is_read_once_for_peers_that_imported_nothing(monkeypatch):
    peers = {ADDR: _Peer(ADDR), "198.51.100.21:21000": _Peer("198.51.100.21:21000")}
    r = _Run(monkeypatch, _walk(), reachable=peers)
    assert r.reads == ["incomplete_artist_uuids", "core_and_bulk"]
    assert r.asked == {a: [(["t1"], ["b1"])] for a in peers}


def test_the_gap_set_is_read_again_after_a_peer_that_imported(monkeypatch):
    peers = {ADDR: _Peer(ADDR), "198.51.100.21:21000": _Peer("198.51.100.21:21000")}
    r = _Run(monkeypatch, _walk(), reachable=peers, imports={ADDR: 3})
    assert r.reads == ["incomplete_artist_uuids", "core_and_bulk"] * 2


def test_a_peer_with_nothing_new_is_asked_only_about_what_changed_here_since(monkeypatch):
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    note = walk._empty_peers[ADDR]
    assert (note.version, note.since) == ("v1", T0)

    # It holds the same, nothing changed here since: not asked, no gap set
    # read — and the note moves on to this run's instant.
    peer = _Peer(ADDR)
    r = _Run(monkeypatch, walk, reachable={ADDR: peer}, clock=T1)
    assert r.reads == [] and r.asked == {} and r.since == [T0]
    assert peer.holdings_asked == ["v1"] and walk._empty_peers[ADDR].since == T1

    # Tracks changed since: asked about those alone.
    r = _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)}, minted=(["t9"], []))
    assert r.reads == [] and r.asked == {ADDR: [(["t9"], [])]} and r.since == [T1]


def test_a_peer_whose_filter_moved_is_asked_in_full_though_its_health_says_the_same(monkeypatch):
    """/health announces what the peer's last holdings request built: a peer
    nobody asked keeps announcing its old version."""
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    moved = _Peer(ADDR, version="v2", announced="v1")
    r = _Run(monkeypatch, walk, reachable={ADDR: moved})
    assert r.reads == ["incomplete_artist_uuids", "core_and_bulk"]
    assert r.asked == {ADDR: [(["t1"], ["b1"])]}
    assert walk._empty_peers[ADDR].version == "v2"
    # One download: the filter the note's check fetched is the full ask's.
    assert moved.holdings_asked == ["v1"]


def test_a_note_lapses_into_the_full_ask(monkeypatch):
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    walk._empty_peers[ADDR].until = 0.0
    r = _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    assert r.reads == ["incomplete_artist_uuids", "core_and_bulk"]


def test_a_peer_with_no_filter_is_noted_by_the_lapse_alone(monkeypatch):
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR, capabilities=("segments",))})
    peer = _Peer(ADDR, capabilities=("segments",))
    r = _Run(monkeypatch, walk, reachable={ADDR: peer})
    assert r.reads == [] and r.asked == {} and peer.holdings_asked == []


def test_a_note_tested_against_no_filter_is_bounded_by_its_lapse_alone(monkeypatch):
    """The exact inventory (a small ask) names no filter: the peer is not made
    to send one only to name the note."""
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    walk._empty_peers[ADDR].version = None
    peer = _Peer(ADDR)
    r = _Run(monkeypatch, walk, reachable={ADDR: peer})
    assert peer.holdings_asked == [] and r.reads == [] and r.asked == {}


def test_a_peer_not_asked_is_still_offered_what_is_new_here(monkeypatch):
    walk = _walk()
    walk._passing_on = lambda: True
    caps = ("segments", "holdings", "carry")
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR, capabilities=caps)})
    r = _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR, capabilities=caps)})
    assert r.asked == {} and r.carried == [f"https://{ADDR}"]


def test_a_health_of_the_wrong_shape_ends_nothing(monkeypatch):
    """What a stranger's /health says is read as such: a run goes on past it."""
    walk = _walk()
    for health in ({"capabilities": 7, "holdings": "x"}, {"capabilities": ["carry", 3], "holdings": [1]},
                   {"holdings": {"version": 5}}):
        walk._empty_peers.clear()
        _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
        r = _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR, health=health),
                                                "198.51.100.21:21000": _Peer("198.51.100.21:21000")})
        assert "error" not in r.stats and "198.51.100.21:21000" in r.asked


def test_a_request_trigger_keeps_the_note(monkeypatch):
    """The enrichment pass's request used to wipe every note: the two peers
    that had nothing were asked about the whole catalogue on every pass."""
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    peer = _Peer(ADDR)
    reads = []
    walk_db = walk.db

    async def db(fn, *args):
        if fn.__name__ in ("incomplete_artist_uuids", "core_and_bulk"):
            reads.append(fn.__name__)
        return await walk_db(fn, *args)

    async def probe(addrs, expected_pubkey=None):
        return [(a, peer) for a in addrs if a == ADDR]

    async def go():
        walk.bind()
        await walk.run_once(trigger="request")

    walk.db, walk._probe_candidates = db, probe
    monkeypatch.setattr(sync_walk, "write_sync_status", lambda *a: None)
    asyncio.run(go())
    assert reads == [] and peer.holdings_asked == ["v1"]


def test_the_gap_set_waits_while_hqplayer_plays_here():
    import threading
    import time as _time
    from desktop.p2p import load_meter
    walk = _walk()
    read, stopped = [], []

    async def db(fn, *args):
        read.append(_time.monotonic())
        return {"incomplete_artist_uuids": [], "gaps_at": T0}.get(fn.__name__, [])

    walk.db = db

    def stop():
        _time.sleep(0.3)
        stopped.append(_time.monotonic())
        load_meter.listening.set(False)

    load_meter.listening.set(True)
    threading.Thread(target=stop, daemon=True).start()
    try:
        asyncio.run(sync_walk._Plan(walk, lambda m: None).full())
    finally:
        load_meter.listening.set(False)
    assert stopped and read and read[0] >= stopped[0]


def test_a_wait_for_the_music_before_the_gap_set_moves_the_runs_deadline():
    import threading
    from desktop.p2p import load_meter
    walk = _walk()

    async def db(fn, *args):
        return {"incomplete_artist_uuids": [], "gaps_at": T0}.get(fn.__name__, [])

    walk.db = db
    walk._run_deadline = time.monotonic() + 0.1         # less than the listen
    before = walk._run_deadline
    load_meter.listening.set(True)
    threading.Timer(0.3, lambda: load_meter.listening.set(False)).start()
    try:
        asyncio.run(sync_walk._Plan(walk, lambda m: None).full())
    finally:
        load_meter.listening.set(False)
    assert walk._run_deadline >= before + 0.25


def test_an_unchanged_answer_refreshes_a_stale_cached_filter_for_the_ask(monkeypatch):
    """A noted peer that holds the same, asked about tracks written since: its
    "unchanged" answer vouches for the filter cached long ago, which the ask
    then uses — no second download (round 3's O3)."""
    from desktop.sync_client import HOLDINGS_MAX_AGE_S
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    from desktop.sync_client import holdings_key
    walk._holdings_cache[holdings_key(_Peer(ADDR))]["fetched_at"] -= HOLDINGS_MAX_AGE_S + 1
    peer = _Peer(ADDR)
    r = _Run(monkeypatch, walk, reachable={ADDR: peer}, minted=(["t9"], []))
    assert r.asked == {ADDR: [(["t9"], [])]}
    assert peer.holdings_asked == ["v1"]


def test_a_peer_that_gives_no_word_on_its_holdings_keeps_its_note_and_is_not_asked(monkeypatch):
    """A refused, failed or unreadable holdings answer is no reason to read the
    whole gap set on the peer's account."""
    walk = _walk()
    _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR)})
    note = walk._empty_peers[ADDR]
    for answer in (None, {"detail": "HTTP 429", "retry_after": 30}, {"version": "v2", "tracks": "garbage"}):
        peer = _Peer(ADDR)
        peer.sync_holdings = lambda have, answer=answer: answer
        r = _Run(monkeypatch, walk, reachable={ADDR: peer})
        assert r.reads == [] and r.asked == {} and walk._empty_peers[ADDR] is note


def test_two_nodes_of_one_key_keep_their_filters_apart(monkeypatch):
    """Nodes of one account share a key and hold different things: each one's
    note is checked against its own filter."""
    walk = _walk()
    other = "198.51.100.21:21000"
    a, b = _Peer(ADDR, version="va"), _Peer(other, version="vb")
    _Run(monkeypatch, walk, reachable={ADDR: a, other: b})
    reads = []
    for _ in range(3):
        r = _Run(monkeypatch, walk, reachable={ADDR: _Peer(ADDR, version="va"),
                                                other: _Peer(other, version="vb")}, minted=(["t9"], []))
        reads.append(len(r.reads))
    assert reads == [0, 0, 0]
    assert {walk._empty_peers[ADDR].version, walk._empty_peers[other].version} == {"va", "vb"}
