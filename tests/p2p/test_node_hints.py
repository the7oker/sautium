"""The capability-directory client: cache discipline and the registration
signature contract (the Worker side is exercised by the harness)."""

import importlib
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from desktop.p2p import node_hints as nh


def _reset(monkeypatch):
    importlib.reload(nh)
    import desktop.p2p.node_hints as fresh
    monkeypatch.setattr("desktop.p2p.master_node.master_configured", lambda: True)
    return fresh


def test_fetch_caches_per_cap_and_survives_errors(monkeypatch):
    m = _reset(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    calls = []

    def get_ok(url):
        calls.append(url)
        return {"nodes": [{"pubkey": "ab" * 32, "host": "198.51.100.50", "host6": None, "port": 20246},
                          {"pubkey": "cd" * 32, "host": None, "host6": "2a00:db8::77", "port": 20300},
                          {"pubkey": "ef" * 32, "host": "", "port": 1},
                          {"pubkey": "01" * 32, "host": "1.2.3.4", "port": 0}]}

    nodes = m.fetch("mbdump", _get=get_ok)
    assert nodes == [("198.51.100.50", 20246, "ab" * 32), ("2a00:db8::77", 20300, "cd" * 32)]
    assert m.fetch("mbdump", _get=get_ok) == nodes and len(calls) == 1            # cached
    assert m.fetch("relay", _get=get_ok) == nodes and len(calls) == 2             # per-cap cache
    clock[0] += m.HINTS_TTL_S + 1

    def get_fail(url):
        calls.append(url)
        raise OSError("offline")

    assert m.fetch("mbdump", _get=get_fail) == nodes                              # stale beats nothing
    assert m.fetch("mbdump", _get=get_fail) == nodes and len(calls) == 3          # backoff
    assert m.fetch("nonsense", _get=get_ok) == []                                 # unknown cap: never fetched
    monkeypatch.setattr("desktop.p2p.master_node.master_configured", lambda: False)
    assert m.fetch("mbdump", _get=get_ok) == []                                   # dev build: no worker pinned


def test_registration_signature_contract():
    key = Ed25519PrivateKey.generate()
    sig, caps = nh.registration_signature(key.sign, 20246, ["mbdump", "sync", "mbdump"], 1_800_000_000)
    assert caps == ["mbdump", "sync"]
    Ed25519PublicKey.from_public_bytes(key.public_key().public_bytes_raw()).verify(
        bytes.fromhex(sig), b"sautium-directory:v1:20246:mbdump,sync:1800000000")


def test_capabilities_are_one_rule_for_both_runtimes():
    """A dump before its slices, per family, while the node passes on what it
    holds; relay with the owner's switch, whatever sharing says."""
    def cap(serving=True, **held):
        return nh.capabilities(serving=serving, **{
            "mb_dump": False, "mb_slices": True, "lb_dump": False, "lb_slices": True,
            "relay": True, **held})
    assert cap() == ["sync", "mbslices", "lbslices", "relay"]
    assert cap(mb_dump=True, lb_dump=True, relay=False) == ["sync", "mbdump", "lbdump"]
    assert cap(mb_slices=False, lb_slices=False, relay=False) == ["sync"]
    assert cap(serving=False, mb_dump=True) == ["relay"]          # its sync, slice and dump routes say 403
    assert cap(serving=False, relay=False) == []                  # nothing to list
    assert set(cap(mb_dump=True, mb_slices=False)) <= set(nh.CAPS)


class _Gates:
    """A volunteer's world: each gate a value the test moves; the Worker's
    registrations recorded (never the live Worker)."""

    def __init__(self, monkeypatch, master=False):
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes_raw().hex()
        self.has_key, self.reachable, self.answers, self.port = True, True, True, 28801
        self.verdict_port = 28801                       # the port the verdict was made at
        self.caps, self.took, self.retry_after = ["sync", "relay"], True, None
        self.sent = []
        monkeypatch.setattr(nh.master_node, "_role", master)
        monkeypatch.setattr(nh, "register", self._register)

    def _register(self, pubkey, sign, port, caps):
        sig, _ = nh.registration_signature(sign, port, caps, 1_800_000_000)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey)).verify(
            bytes.fromhex(sig), f"sautium-directory:v1:{port}:{','.join(caps)}:1800000000".encode())
        self.sent.append((pubkey, port, caps))
        if not self.took:
            raise nh.Refused(429, "rate limited", self.retry_after)

    def moved(self, port):
        """The mapping moved to `port`, and the probe there found it reachable."""
        self.port = self.verdict_port = port

    def volunteer(self):
        async def caps():
            return list(self.caps)
        return nh.Volunteer(identity=lambda: (self.pub, self.key.sign) if self.has_key else None,
                            reachable=lambda port: self.reachable and port == self.verdict_port,
                            port=lambda: self.port, caps=caps,
                            answers=lambda: self.answers)


def _looks(volunteer):
    """Each look its loop makes, by its outcome (True: the Worker took a
    registration), in order — awaited, never slept for."""
    import asyncio
    looked = asyncio.Queue()
    step = volunteer.step

    async def counted():
        try:
            took = await step()
        except Exception:
            looked.put_nowait("raised")
            raise
        looked.put_nowait(took)
        return took
    volunteer.step = counted
    return lambda: asyncio.wait_for(looked.get(), 5)


def test_a_verdict_made_at_another_port_lists_nothing(monkeypatch):
    """B-441: the verdict counts at the port it was made at. A mapping lost
    or moved since names another port — the volunteer asks the verdict at
    the port it would list, and a verdict made elsewhere is no listing;
    the port it was made at back, the listing comes."""
    import asyncio
    world = _Gates(monkeypatch)
    volunteer = world.volunteer()
    world.port = 8801                              # the mapping at 28801 lost: the local port named
    assert asyncio.run(volunteer.step()) is False and world.sent == []
    world.verdict_port = 8801                      # the probe at 8801 reached it
    assert asyncio.run(volunteer.step()) is True
    assert world.sent == [(world.pub, 8801, ["relay", "sync"])]


def test_a_volunteer_is_listed_only_behind_every_gate(monkeypatch):
    import asyncio
    world = _Gates(monkeypatch)
    for gate in ("has_key", "reachable", "answers"):
        setattr(world, gate, False)
        assert asyncio.run(world.volunteer().step()) is False, gate
        setattr(world, gate, True)
    world.caps = []                                    # sharing and relaying off: nothing to offer
    assert asyncio.run(world.volunteer().step()) is False
    world.caps = ["sync", "relay"]
    assert world.sent == []
    volunteer = world.volunteer()
    assert asyncio.run(volunteer.step()) is True
    assert world.sent == [(world.pub, 28801, ["relay", "sync"])]
    # the same entry within the hour is not sent again; a moved port or caps are
    assert asyncio.run(volunteer.step()) is False
    world.moved(28802)
    assert asyncio.run(volunteer.step()) is True
    world.caps = ["sync"]
    assert asyncio.run(volunteer.step()) is True
    assert [s[1:] for s in world.sent[1:]] == [(28802, ["relay", "sync"]), (28802, ["sync"])]
    # a refusal is no listing, and the entry refused is not asked again before
    # its retry; another entry is
    world.took = False
    world.moved(28803)
    assert asyncio.run(volunteer.step()) is False and asyncio.run(volunteer.step()) is False
    world.moved(28804)
    assert asyncio.run(volunteer.step()) is False
    assert [s[1] for s in world.sent[3:]] == [28803, 28804]
    # its offer shrunk to nothing: no registration (the Worker has no
    # withdrawal — the entry lapses), and the same offer back within the
    # hour is the entry the Worker still holds
    world.took = True
    world.moved(28802)
    world.caps = []
    assert asyncio.run(volunteer.step()) is False
    world.caps = ["sync"]
    assert asyncio.run(volunteer.step()) is False and len(world.sent) == 5


def test_the_master_is_never_listed(monkeypatch):
    """It publishes /master-hint, the clients' LAST tier, and the Worker
    refuses it: whatever its gates say, nothing is sent."""
    import asyncio
    world = _Gates(monkeypatch, master=True)
    assert asyncio.run(world.volunteer().step()) is False
    assert world.sent == []


def test_a_volunteer_registers_at_the_event_and_renews_at_the_hour(monkeypatch):
    """No listing while unreachable; the verdict's wake lists it at once; a
    wake that changes nothing sends nothing; the hour renews it with no
    wake; a moved port goes at its wake — and a wake from another thread
    (a switch's hook) is one too."""
    import asyncio
    import threading
    world = _Gates(monkeypatch)
    world.reachable = False
    monkeypatch.setattr(nh, "RENEW_S", 0.6)

    async def scenario():
        volunteer = world.volunteer()
        look = _looks(volunteer)
        task = asyncio.create_task(volunteer.run())
        assert await look() is False                      # its first look: no verdict yet
        world.reachable = True
        volunteer.wake()                                  # the verdict turned reachable
        assert await look() is True and len(world.sent) == 1
        volunteer.wake()                                  # the same verdict again
        assert await look() is False and len(world.sent) == 1
        assert await look() is True and len(world.sent) == 2    # the hour, with no wake
        world.moved(28802)
        threading.Thread(target=volunteer.wake).start()   # a mapping moved, heard on another thread
        assert await look() is True and world.sent[-1][1] == 28802
        task.cancel()
    asyncio.run(scenario())


def test_a_registration_not_taken_is_asked_again_at_its_retry_and_said_once(monkeypatch, caplog):
    """L2: a refusal (or a Worker not reached) is asked again after RETRY_S —
    inside the entry's 2 h, so one renewal that failed does not drop it —
    or after the Retry-After the Worker gave, where that is later; never
    sooner, whatever wakes it; and said at info once."""
    import asyncio
    import logging
    world = _Gates(monkeypatch)
    world.took = False
    monkeypatch.setattr(nh, "RETRY_S", 0.3)

    async def scenario():
        volunteer = world.volunteer()
        look = _looks(volunteer)
        task = asyncio.create_task(volunteer.run())
        assert await look() is False and len(world.sent) == 1
        volunteer.wake()                                  # an event inside the retry's wait
        assert await look() is False and len(world.sent) == 1
        assert await look() is False and len(world.sent) == 2    # its retry, not the hour
        world.took = True
        assert await look() is True and len(world.sent) == 3
        task.cancel()
    with caplog.at_level(logging.DEBUG, logger=nh.__name__):
        asyncio.run(scenario())
    said = [(r.levelno, r.getMessage()) for r in caplog.records if r.levelno >= logging.INFO]
    assert said == [(logging.INFO, "directory: not listed at port 28801 (HTTP 429: rate limited) "
                                   "— asked again in 0 min"),
                    (logging.INFO, "directory: listed %s at port 28801 as relay+sync" % world.pub[:8])]

    world.took, world.retry_after = False, 5400.0         # the Worker's day is full: its word, not ours
    volunteer = world.volunteer()
    assert asyncio.run(volunteer.step()) is False
    assert 5390 < volunteer._next_look() <= 5400


def test_a_look_that_fails_is_said_and_the_next_one_lists(monkeypatch, caplog):
    """A read that failed (the database behind the capabilities) is a warning
    and not the volunteer's end: the next wake lists the node."""
    import asyncio
    import logging
    world = _Gates(monkeypatch)
    broken = [True]

    async def scenario():
        async def caps():
            if broken[0]:
                raise OSError("the database went away")
            return ["sync"]
        volunteer = nh.Volunteer(identity=lambda: (world.pub, world.key.sign), reachable=lambda port: True,
                                 port=lambda: 28801, caps=caps, answers=lambda: True)
        look = _looks(volunteer)
        task = asyncio.create_task(volunteer.run())
        assert await look() == "raised" and world.sent == []
        assert 0 < volunteer._next_look() <= nh.RETRY_S      # asked again soon, not at the hour
        broken[0] = False
        volunteer.wake()
        assert await look() is True
        task.cancel()
    with caplog.at_level(logging.WARNING, logger=nh.__name__):
        asyncio.run(scenario())
    assert world.sent == [(world.pub, 28801, ["sync"])]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "directory: the look at this node's listing failed: the database went away"]


def test_a_registration_goes_over_ipv4_alone_and_signs_anew_each_time(monkeypatch):
    """M1: the Worker lists the address family it sees a registration come
    from, and both peer surfaces listen on IPv4 alone — a dual-stack host
    whose resolver puts IPv6 first still registers over IPv4. One port, a
    server per family behind one name; the plain dial, the control, goes
    over IPv6. And one entry registered twice within its second signs two
    messages: the Worker takes a signature once."""
    import http.client
    import http.server
    import socket
    import threading

    import pytest

    hits, bodies = [], []

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            hits.append(self.server.address_family)
            body = b'{"registered": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class V6(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6

    v4 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    port = v4.server_address[1]
    try:
        v6 = V6(("::1", port), Answer)
    except OSError:
        v4.server_close()
        pytest.skip("no IPv6 loopback here")
    for server in (v4, v6):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    real = socket.getaddrinfo

    def dual_stack(host, port, family=0, type=0, proto=0, flags=0):
        if host != "worker.test":
            return real(host, port, family, type, proto, flags)
        both = real("::1", port, socket.AF_INET6, type) + real("127.0.0.1", port, socket.AF_INET, type)
        return [a for a in both if family in (0, a[0])]
    monkeypatch.setattr(socket, "getaddrinfo", dual_stack)
    monkeypatch.setattr("desktop.p2p.email_verify.VERIFY_WORKER_URL", f"http://worker.test:{port}")
    try:
        key = Ed25519PrivateKey.generate()
        for _ in range(2):
            nh.register(key.public_key().public_bytes_raw().hex(), key.sign, 28801, ["sync"])
        assert hits == [socket.AF_INET, socket.AF_INET]
        assert bodies[1]["ts"] > bodies[0]["ts"] and bodies[1]["signature"] != bodies[0]["signature"]
        control = http.client.HTTPConnection("worker.test", port, timeout=5)
        control.request("POST", "/node-register", b"{}", {"Content-Length": "2"})
        control.getresponse().read()
        control.close()
        assert hits == [socket.AF_INET, socket.AF_INET, socket.AF_INET6]
    finally:
        for server in (v4, v6):
            server.shutdown()
            server.server_close()
