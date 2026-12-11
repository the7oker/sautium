"""The launcher's birth certificate when the start did not reach it
(CERT-ON-REACH-1, B-374): the authority's return is an event the launcher
acts on, never the next launch — against a fake authority on loopback:
unreachable (nothing listens on its port), dropping a connection it held,
refusing (429 with its wait), then issuing.

- an event that says the internet answers again (the DHT filled from nodes
  that answered, the master's stream, a verdict turned reachable) asks at
  once, or at the end of REACH_FLOOR_S after the last ask — events in a
  burst cost one ask; an event while an ask is out decides the next one
  should that ask not reach the authority;
- with no such event, the failure's own deadline asks again, twice as far
  each time: the authority back while nothing else happened; after the
  authority's refusal no event cuts that short, and its wait is kept;
- a certificate the backend stored (NOTIFY sautium_identity_cert, a route
  that asked, or one stored before the listener connected) is taken with
  no ask; an ask that answers after the identity changed stores nothing;
- when it is held, what waited on it goes: the identity worker, the
  owner's callback (the wizard's Last.fm page), the start's pickup — and
  nothing once a stop has begun."""

import asyncio
import json
import socket
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from desktop import node_identity
from desktop.backend_serve import LoopsStopped
from desktop.p2p import birth_cert, email_verify
from desktop.p2p.p2p_manager import P2PManager
from tests import slice_certs


class _Authority:
    """The Worker's issuance on loopback. `mode`: "down" (nothing listens on
    its port), "drop" (holds each request until `release` is set, then
    closes the connection with no answer), "refuse" (429, Retry-After
    `retry_after`), "issue" (an `email` certificate to a request its subject
    signed)."""

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.issued: list = []
        self.retry_after = 1
        self.release = threading.Event()
        self.holding = threading.Event()     # a request held in "drop", past its mode
        self._mode = "down"
        self._server = None

    @property
    def mode(self) -> str:
        return self._mode

    @mode.setter
    def mode(self, mode: str) -> None:
        self._mode = mode
        if mode != "down" and self._server is None:
            self._serve()

    def _serve(self) -> None:
        authority = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if authority.mode == "drop":
                    authority.holding.set()
                    authority.release.wait(10)
                    self.close_connection = True
                    return
                if authority.mode == "refuse":
                    self.send_response(429)
                    self.send_header("Retry-After", str(authority.retry_after))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                pubkey = body["pubkey_hex"]
                assert node_identity.verify_signature(f"birth:{pubkey}".encode(),
                                                      bytes.fromhex(body["signature"]), pubkey)
                authority.issued.append(pubkey)
                answer = json.dumps(slice_certs.certificate(pubkey)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


@pytest.fixture
def authority(monkeypatch):
    fake = _Authority()
    monkeypatch.setattr(email_verify, "VERIFY_WORKER_URL", f"http://127.0.0.1:{fake.port}")
    yield fake
    fake.close()


@pytest.fixture
def unborn(tmp_path, monkeypatch):
    """A launcher's identity folder holding an account and no certificate;
    every ask of the authority counted — its start, and its end with what it
    brought (`ended`, set at each end)."""
    key = Ed25519PrivateKey.generate()
    pubkey = slice_certs.pub(key)
    slice_certs.trust(monkeypatch)
    monkeypatch.setattr(node_identity, "_identity_dir", lambda: tmp_path)
    monkeypatch.setattr(node_identity, "sign_message", key.sign)
    (tmp_path / "node_info.json").write_text(json.dumps({
        "node_id": pubkey, "public_key_hex": pubkey, "username": "someone",
        "invite_code": "someone#X"}))
    asks, ends, ended, ask = [], [], threading.Event(), birth_cert.ask_certificate

    def counted(*args, **kwargs):
        asks.append(time.monotonic())
        try:
            asked = ask(*args, **kwargs)
            ends.append(asked)
            return asked
        finally:
            ended.set()
    monkeypatch.setattr(birth_cert, "ask_certificate", counted)
    return types.SimpleNamespace(pubkey=pubkey, asks=asks, ends=ends, ended=ended, dir=tmp_path)


async def _ended(unborn, count: int) -> None:
    """Until `count` asks have ended — never a guess of how long one takes."""
    loop = asyncio.get_running_loop()
    while len(unborn.ends) < count:
        unborn.ended.clear()
        if len(unborn.ends) >= count:
            break
        await loop.run_in_executor(None, unborn.ended.wait, 10)


def _manager(monkeypatch, *, first=3600.0, last=3600.0, floor=3600.0):
    """A P2P manager whose start did not reach the certificate; what waits
    on it recorded."""
    for name, seconds in (("RETRY_FIRST_S", first), ("RETRY_LAST_S", last), ("REACH_FLOOR_S", floor)):
        monkeypatch.setattr(birth_cert, name, seconds, raising=False)
    manager = P2PManager("dbname=unused", {}, LoopsStopped(lambda: manager.db_dsn))
    manager._cert_unborn = True
    went = types.SimpleNamespace(worker=0, certified=0, pickups=0, held=None)

    def restart():
        went.worker += 1

    async def pick_up():
        went.pickups += 1
        return []

    manager._restart_identity_proof_worker = restart
    manager._pick_up = pick_up
    manager._on_certified_cb = lambda: (setattr(went, "certified", went.certified + 1), went.held.set())
    return manager, went


async def _waiting(manager, went, start=birth_cert.Asked(None, False)):
    """The waiter, after a start whose ask said `start` (by default: no
    answer)."""
    manager._cert_wake = asyncio.Event()
    went.held = asyncio.Event()
    manager._cert_task = asyncio.create_task(manager._await_certificate(start))
    await asyncio.sleep(0)
    assert manager._cert_state == "waiting"


async def _held(manager, went):
    await asyncio.wait_for(went.held.wait(), 10)
    await manager._cert_task


def test_an_event_that_says_the_internet_answers_asks_at_the_floors_end(unborn, authority, monkeypatch):
    floor = 0.3
    manager, went = _manager(monkeypatch, floor=floor)

    async def scenario():
        await _waiting(manager, went)
        started = time.monotonic()
        authority.mode = "issue"              # the authority is back; nothing asks yet
        await asyncio.sleep(0.1)
        assert unborn.asks == []
        for _ in range(50):                   # a burst of reach events within the floor
            manager._authority_may_answer()
        await _held(manager, went)
        return started
    started = asyncio.run(scenario())

    assert len(unborn.asks) == 1 and unborn.asks[0] - started >= floor - 0.05
    assert authority.issued == [unborn.pubkey]
    assert birth_cert.load_certificate()["pubkey"] == unborn.pubkey
    assert (went.worker, went.certified, went.pickups) == (1, 1, 1)
    assert manager._cert_state is None
    manager._authority_may_answer()           # held: an event asks nothing more
    assert len(unborn.asks) == 1


def test_an_event_past_the_floor_asks_at_once(unborn, authority, monkeypatch):
    manager, went = _manager(monkeypatch, floor=0.0)
    manager._diag = types.SimpleNamespace(master_reachable=lambda addr: None)

    async def scenario():
        await _waiting(manager, went)
        authority.mode = "issue"
        manager._master_reachable(("192.0.2.1", 8801))   # the master's stream connected
        await _held(manager, went)
    asyncio.run(scenario())
    assert len(unborn.asks) == 1 and went.certified == 1


def test_with_no_event_the_failures_deadline_asks_again_twice_as_far(unborn, authority, monkeypatch):
    """The authority back while nothing else happened: no event says so, the
    failure's own deadline does."""
    manager, went = _manager(monkeypatch, first=1.0, last=2.0)

    async def scenario():
        await _waiting(manager, went)
        await _ended(unborn, 1)               # the first deadline's ask, to the authority still down
        assert not unborn.ends[0].answered
        authority.mode = "issue"
        await _held(manager, went)
    asyncio.run(scenario())

    assert len(unborn.asks) == 2
    assert unborn.asks[1] - unborn.asks[0] >= 2.0 - 0.3       # doubled, up to the last
    assert went.certified == 1


def test_an_event_within_the_floor_of_a_failed_ask_costs_one_more_ask(unborn, authority, monkeypatch):
    manager, went = _manager(monkeypatch, floor=1.5)
    loads, load = [], birth_cert.load_certificate

    def counted_load():
        loads.append(1)
        return load()
    monkeypatch.setattr(birth_cert, "load_certificate", counted_load)

    async def scenario():
        await _waiting(manager, went)
        manager._authority_may_answer()       # the authority still down at the floor's end
        await _ended(unborn, 1)
        for _ in range(50):                   # events again, within the floor of that ask
            manager._authority_may_answer()
            await asyncio.sleep(0)
        assert len(unborn.asks) == 1
        authority.mode = "issue"
        await _held(manager, went)
    asyncio.run(scenario())

    assert len(unborn.asks) == 2 and unborn.asks[1] - unborn.asks[0] >= 1.5 - 0.3
    assert len(loads) <= 4                    # a wake per deadline moved, never one per event


def test_an_event_while_an_ask_is_out_asks_again_at_the_floor(unborn, authority, monkeypatch):
    """A laptop waking: the deadline's ask leaves before the network is back
    and fails after it is — the events meanwhile are not lost to it."""
    manager, went = _manager(monkeypatch, floor=1.0)

    async def scenario():
        authority.mode = "drop"               # the ask goes out and hangs
        await _waiting(manager, went)
        manager._authority_may_answer()
        await asyncio.get_running_loop().run_in_executor(None, authority.holding.wait, 10)
        manager._authority_may_answer()       # the internet answers while it is out
        assert manager._cert_state == "asking"
        authority.mode = "issue"              # for the next ask; the one held is past its mode (holding)
        authority.release.set()               # … and it fails, no answer
        await _ended(unborn, 1)
        assert not unborn.ends[0].answered
        await _held(manager, went)
    asyncio.run(scenario())

    assert len(unborn.asks) == 2
    assert 1.0 - 0.3 <= unborn.asks[1] - unborn.asks[0] < 5    # the floor, not the backoff's hour


def test_after_the_authoritys_refusal_no_event_cuts_its_wait_short(unborn, authority, monkeypatch):
    """A 429 is the authority's own word: the internet answering says
    nothing new of it — its Retry-After stands, however many events come."""
    manager, went = _manager(monkeypatch, first=0.1, floor=0.0)
    authority.retry_after = 2

    async def scenario():
        authority.mode = "refuse"
        await _waiting(manager, went)
        await _ended(unborn, 1)
        assert unborn.ends[0].answered and unborn.ends[0].retry_after == 2
        authority.mode = "issue"
        for _ in range(20):
            manager._authority_may_answer()
            await asyncio.sleep(0.02)
        assert len(unborn.asks) == 1
        await _held(manager, went)
    asyncio.run(scenario())

    assert len(unborn.asks) == 2 and unborn.asks[1] - unborn.asks[0] >= 2 - 0.3


def test_the_starts_refusal_holds_the_waiter_as_its_own_would(unborn, authority, monkeypatch):
    """The start's ask refused with a wait: the waiter keeps it — no event
    asks before it."""
    manager, went = _manager(monkeypatch, first=0.1, floor=0.0)

    async def scenario():
        authority.mode = "issue"
        await _waiting(manager, went, birth_cert.Asked(None, True, 2))
        started = time.monotonic()
        for _ in range(10):
            manager._authority_may_answer()
            await asyncio.sleep(0.02)
        assert unborn.asks == []
        await _held(manager, went)
        return started
    started = asyncio.run(scenario())
    assert len(unborn.asks) == 1 and unborn.asks[0] - started >= 2 - 0.25


def test_a_retry_after_in_other_digits_is_no_wait(unborn, authority):
    authority.retry_after = "\u00b2"           # a digit to str.isdigit, not to int's reader
    authority.mode = "refuse"
    asked = birth_cert.ask_certificate()
    assert asked == birth_cert.Asked(None, True, None)


def test_an_ask_that_fails_is_said_and_asked_again_at_the_backoff(unborn, authority, monkeypatch, caplog):
    """A write the disk refused once (an antivirus' lock): the waiting goes on."""
    manager, went = _manager(monkeypatch, first=0.5, last=1.0)
    real, calls = birth_cert.ask_certificate, []

    def refused_once():
        calls.append(time.monotonic())
        if len(calls) == 1:
            raise PermissionError("the identity folder is locked")
        return real()
    monkeypatch.setattr(birth_cert, "ask_certificate", refused_once)

    async def scenario():
        authority.mode = "issue"
        await _waiting(manager, went)
        await _held(manager, went)
    with caplog.at_level("ERROR", logger="desktop.p2p.p2p_manager"):
        asyncio.run(scenario())
    assert len(calls) == 2 and calls[1] - calls[0] >= 1.0 - 0.3 and went.certified == 1
    assert "identity certificate ask failed" in caplog.text


def test_an_ask_that_answers_after_the_identity_changed_stores_nothing(unborn, authority, monkeypatch):
    """A rotation while the ask was out: the old key's certificate would push
    the new key's aside in the identity folder."""
    newer = slice_certs.pub(Ed25519PrivateKey.generate())
    authority.mode = "issue"
    real = email_verify.post_worker

    def rotated_meanwhile(path, body):
        answer = real(path, body)
        (unborn.dir / "node_info.json").write_text(json.dumps({
            "node_id": newer, "public_key_hex": newer, "username": "someone", "invite_code": "someone#Y"}))
        return answer
    monkeypatch.setattr(email_verify, "post_worker", rotated_meanwhile)
    asked = birth_cert.ask_certificate()
    assert asked.cert is None and asked.answered
    assert not (unborn.dir / node_identity.CERT_FILENAME).exists()


def test_a_verdict_turned_reachable_is_one_event(monkeypatch):
    manager, _ = _manager(monkeypatch)
    heard = []
    manager._authority_may_answer = lambda: heard.append(1)

    async def verdicts():
        for status in ("unknown", "reachable", "reachable", "cgnat", "reachable"):
            await manager._apply_reachability(status, "")
    asyncio.run(verdicts())
    assert len(heard) == 2


def test_the_dht_says_it_reached_the_internet_only_when_its_nodes_answered(monkeypatch):
    from desktop.p2p import dht_service

    def service(nodes: int):
        dht = object.__new__(dht_service.DHTService)
        dht._running = True
        dht._session = types.SimpleNamespace(status=lambda: types.SimpleNamespace(dht_nodes=nodes))
        return dht
    monkeypatch.setattr(dht_service, "DHT_BOOTSTRAP_TIMEOUT", 0.3)
    assert asyncio.run(service(25)._wait_for_dht_ready()) is True
    assert asyncio.run(service(0)._wait_for_dht_ready()) is False


def test_the_dhts_bootstrap_is_an_event_and_its_deadline_none(monkeypatch, tmp_path):
    monkeypatch.setattr(node_identity, "_identity_dir", lambda: tmp_path)   # no account
    for bootstrapped in (True, False):
        manager, _ = _manager(monkeypatch)
        heard = []
        manager._authority_may_answer = lambda: heard.append(1)

        async def nothing(*args, **kwargs):
            return None

        async def db(fn, *args):
            return [] if fn.__name__.endswith("uuids") else None
        manager._dht_service = types.SimpleNamespace(
            wait_ready=nothing, bootstrapped=bootstrapped, announce_node=nothing,
            set_tail_enabled=lambda on: None, periodic_reannounce=nothing)
        manager._walk = types.SimpleNamespace(db=db, first_source=asyncio.Event())
        manager._lan_discovery = types.SimpleNamespace(update_enriched_count=lambda n: None)
        manager._hold_dump_capabilities = nothing

        async def online():
            await manager._dht_online(lambda msg: None)
            manager._reannounce_task.cancel()
        asyncio.run(online())
        assert heard == ([1] if bootstrapped else [])


def test_a_certificate_held_once_a_stop_began_moves_nothing(unborn, authority, monkeypatch):
    manager, went = _manager(monkeypatch, floor=0.0)

    async def scenario():
        await _waiting(manager, went)
        authority.mode = "issue"
        manager._proof_stopping = True        # stop() has begun
        manager._authority_may_answer()
        await manager._cert_task
    asyncio.run(scenario())
    assert len(unborn.asks) == 1 and (went.worker, went.certified, went.pickups) == (0, 0, 0)
    assert manager._cert_state is None


def test_a_stop_begun_while_it_arrives_opens_nothing(monkeypatch):
    manager, went = _manager(monkeypatch)

    def restart():
        went.worker += 1
        manager._proof_stopping = True        # stop() begins meanwhile
    manager._restart_identity_proof_worker = restart
    manager._cert_state = "arriving"
    asyncio.run(manager._certificate_arrived())
    assert (went.worker, went.certified, went.pickups) == (1, 0, 0)


def _listening(manager, scratch_dsn):
    manager.db_dsn = scratch_dsn
    manager._running = True
    listening = threading.Event()
    manager._diag = types.SimpleNamespace(listening=listening.set, notes=lambda channels: None)
    return listening


def test_a_certificate_a_route_stored_is_taken_with_no_ask(unborn, authority, monkeypatch, scratch_dsn):
    """NOTIFY sautium_identity_cert (the backend's _get_own_birth_cert, for an
    invite or the email's code): the waiter takes the stored certificate —
    the authority is not asked, nor the identity worker restarted twice."""
    import psycopg2
    manager, went = _manager(monkeypatch)
    listening = _listening(manager, scratch_dsn)

    async def scenario():
        listen = asyncio.create_task(manager._listen_for_db_notifications())
        await asyncio.get_running_loop().run_in_executor(None, listening.wait, 10)
        await _waiting(manager, went)         # after the connect: only the NOTIFY can say it
        assert birth_cert.save_certificate(slice_certs.certificate(unborn.pubkey))
        conn = psycopg2.connect(scratch_dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("NOTIFY sautium_identity_cert")
        conn.close()
        await _held(manager, went)
        manager._running = False
        listen.cancel()
    asyncio.run(scenario())

    assert unborn.asks == [] and authority.issued == []
    assert (went.worker, went.certified, went.pickups) == (1, 1, 1)


def test_a_certificate_stored_before_the_listener_connected_is_taken_at_its_connect(
        unborn, authority, monkeypatch, scratch_dsn):
    """Its NOTIFY went out while nothing listened: the listener's connect is
    the word."""
    manager, went = _manager(monkeypatch)
    _listening(manager, scratch_dsn)

    async def scenario():
        await _waiting(manager, went)
        assert birth_cert.save_certificate(slice_certs.certificate(unborn.pubkey))
        listen = asyncio.create_task(manager._listen_for_db_notifications())
        await _held(manager, went)
        manager._running = False
        listen.cancel()
    asyncio.run(scenario())
    assert unborn.asks == [] and went.certified == 1


def test_a_certificate_stored_while_it_arrives_starts_the_worker_again(monkeypatch):
    """The email's upgrade stored while the arrival starts the worker on the
    certificate before it: the worker starts again on the newer."""
    manager, went = _manager(monkeypatch)

    async def scenario():
        went.held = asyncio.Event()
        manager._cert_state = "arriving"
        loop = asyncio.get_running_loop()
        first = [True]

        def restart():
            went.worker += 1
            if first.pop() if first else False:
                loop.call_soon_threadsafe(manager._certificate_stored)   # its NOTIFY, meanwhile
        manager._restart_identity_proof_worker = restart
        await manager._certificate_arrived()
    asyncio.run(scenario())
    assert went.worker == 2 and went.certified == 1 and manager._cert_state is None
