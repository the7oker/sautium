"""The launcher's birth certificate when the start did not reach it
(CERT-ON-REACH-1, B-374): the authority's return is an event the launcher
acts on, never the next launch — against a fake authority on loopback,
unreachable (nothing listens on its port), then reachable.

- an event that says the internet answers again (the DHT filled from nodes
  that answered, the master's stream, a verdict turned reachable) asks at
  once, or at the end of REACH_FLOOR_S after the last ask — events in a
  burst cost one ask;
- with no such event, the failure's own deadline asks again, twice as far
  each time: the authority back while nothing else happened;
- a certificate the backend stored (NOTIFY sautium_identity_cert, a route
  that asked) is taken with no ask;
- when it is held, what waited on it goes: the identity worker, the
  owner's callback (the wizard's Last.fm page), the start's pickup."""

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
from desktop.p2p import birth_cert, email_verify
from desktop.p2p.p2p_manager import P2PManager
from tests import slice_certs


class _Authority:
    """The Worker's issuance on loopback: down (nothing listens on its port)
    until `up()`. Issues an `email` certificate to a request its subject
    signed."""

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.issued: list = []
        self._server = None

    def up(self) -> None:
        issued = self.issued

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                pubkey = body["pubkey_hex"]
                assert node_identity.verify_signature(f"birth:{pubkey}".encode(),
                                                      bytes.fromhex(body["signature"]), pubkey)
                issued.append(pubkey)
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
    every ask of the authority counted, with its time."""
    key = Ed25519PrivateKey.generate()
    pubkey = slice_certs.pub(key)
    slice_certs.trust(monkeypatch)
    monkeypatch.setattr(node_identity, "_identity_dir", lambda: tmp_path)
    monkeypatch.setattr(node_identity, "sign_message", key.sign)
    (tmp_path / "node_info.json").write_text(json.dumps({
        "node_id": pubkey, "public_key_hex": pubkey, "username": "someone",
        "invite_code": "someone#X"}))
    asks, request = [], birth_cert.request_certificate

    def counted(*args, **kwargs):
        asks.append(time.monotonic())
        return request(*args, **kwargs)
    monkeypatch.setattr(birth_cert, "request_certificate", counted)
    return types.SimpleNamespace(pubkey=pubkey, asks=asks)


def _manager(monkeypatch, *, first=3600.0, last=3600.0, floor=3600.0):
    """A P2P manager whose start did not reach the certificate; what waits
    on it recorded."""
    for name, seconds in (("RETRY_FIRST_S", first), ("RETRY_LAST_S", last), ("REACH_FLOOR_S", floor)):
        monkeypatch.setattr(birth_cert, name, seconds, raising=False)
    manager = P2PManager("dbname=unused", {})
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


async def _waiting(manager, went):
    manager._cert_wake = asyncio.Event()
    went.held = asyncio.Event()
    manager._cert_task = asyncio.create_task(manager._await_certificate())
    await asyncio.sleep(0)
    assert manager._cert_waiting


def test_an_event_that_says_the_internet_answers_asks_at_the_floors_end(unborn, authority, monkeypatch):
    floor = 0.3
    manager, went = _manager(monkeypatch, floor=floor)

    async def scenario():
        await _waiting(manager, went)
        started = time.monotonic()
        authority.up()                        # the authority is back; nothing asks yet
        await asyncio.sleep(0.1)
        assert unborn.asks == []
        for _ in range(50):                   # a burst of reach events within the floor
            manager._authority_may_answer()
        await asyncio.wait_for(went.held.wait(), 10)
        await manager._cert_task
        return started
    started = asyncio.run(scenario())

    assert len(unborn.asks) == 1 and unborn.asks[0] - started >= floor - 0.05
    assert authority.issued == [unborn.pubkey]
    assert birth_cert.load_certificate()["pubkey"] == unborn.pubkey
    assert (went.worker, went.certified, went.pickups) == (1, 1, 1)
    assert not manager._cert_waiting
    manager._authority_may_answer()           # held: an event asks nothing more
    assert len(unborn.asks) == 1


def test_an_event_past_the_floor_asks_at_once(unborn, authority, monkeypatch):
    manager, went = _manager(monkeypatch, floor=0.0)

    async def scenario():
        await _waiting(manager, went)
        authority.up()
        manager._master_reachable(("192.0.2.1", 8801))   # the master's stream connected
        await asyncio.wait_for(went.held.wait(), 10)
        await manager._cert_task
    manager._diag = types.SimpleNamespace(master_reachable=lambda addr: None)
    asyncio.run(scenario())
    assert len(unborn.asks) == 1 and went.certified == 1


def test_with_no_event_the_failures_deadline_asks_again_twice_as_far(unborn, authority, monkeypatch):
    """The authority back while nothing else happened: no event says so, the
    failure's own deadline does."""
    manager, went = _manager(monkeypatch, first=0.2, last=0.4)

    async def scenario():
        await _waiting(manager, went)
        while not unborn.asks:                # the first deadline's ask, to the authority still down
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        authority.up()
        await asyncio.wait_for(went.held.wait(), 10)
        await manager._cert_task
    asyncio.run(scenario())

    assert len(unborn.asks) == 2
    assert unborn.asks[1] - unborn.asks[0] >= 0.4 - 0.05      # doubled, up to the last
    assert went.certified == 1


def test_an_event_within_the_floor_of_a_failed_ask_costs_one_more_ask(unborn, authority, monkeypatch):
    manager, went = _manager(monkeypatch, floor=0.3)
    loads, load = [], birth_cert.load_certificate

    def counted_load():
        loads.append(1)
        return load()
    monkeypatch.setattr(birth_cert, "load_certificate", counted_load)

    async def scenario():
        await _waiting(manager, went)
        manager._authority_may_answer()       # the authority still down at the floor's end
        while not unborn.asks:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        for _ in range(50):                   # events again, within the floor of that ask
            manager._authority_may_answer()
            await asyncio.sleep(0)
        assert len(unborn.asks) == 1
        authority.up()
        await asyncio.wait_for(went.held.wait(), 10)
        await manager._cert_task
    asyncio.run(scenario())

    assert len(unborn.asks) == 2 and unborn.asks[1] - unborn.asks[0] >= 0.3 - 0.05
    assert len(loads) <= 4                    # a wake per deadline moved, never one per event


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


def test_a_certificate_a_route_stored_is_taken_with_no_ask(unborn, authority, monkeypatch, scratch_dsn):
    """NOTIFY sautium_identity_cert (the backend's _get_own_birth_cert, for an
    invite or the email's code): the waiter takes the stored certificate —
    the authority is not asked, nor the identity worker restarted twice."""
    import psycopg2
    manager, went = _manager(monkeypatch)
    manager.db_dsn = scratch_dsn
    manager._running = True
    listening = threading.Event()
    manager._diag = types.SimpleNamespace(listening=listening.set, notes=lambda channels: None)

    async def scenario():
        await _waiting(manager, went)
        listen = asyncio.create_task(manager._listen_for_db_notifications())
        await asyncio.get_running_loop().run_in_executor(None, listening.wait, 10)
        assert birth_cert.save_certificate(slice_certs.certificate(unborn.pubkey))
        conn = psycopg2.connect(scratch_dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("NOTIFY sautium_identity_cert")
        conn.close()
        await asyncio.wait_for(went.held.wait(), 10)
        await manager._cert_task
        manager._running = False
        listen.cancel()
    asyncio.run(scenario())

    assert unborn.asks == [] and authority.issued == []
    assert (went.worker, went.certified, went.pickups) == (1, 1, 1)
