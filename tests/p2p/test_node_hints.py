"""The capability-directory client: cache discipline and the registration
signature contract (the Worker side is exercised by the harness)."""

import importlib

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
    """A dump before its slices, per family; relay with the owner's switch."""
    cap = nh.capabilities
    assert cap(mb_dump=False, mb_slices=True, lb_dump=False, lb_slices=True, relay=True) == [
        "sync", "mbslices", "lbslices", "relay"]
    assert cap(mb_dump=True, mb_slices=True, lb_dump=True, lb_slices=True, relay=False) == [
        "sync", "mbdump", "lbdump"]
    assert cap(mb_dump=False, mb_slices=False, lb_dump=False, lb_slices=False, relay=False) == ["sync"]
    assert set(cap(mb_dump=True, mb_slices=False, lb_dump=False, lb_slices=True, relay=True)) <= set(nh.CAPS)


class _Gates:
    """A volunteer's world: each gate a value the test moves; the Worker's
    registrations recorded (never the live Worker)."""

    def __init__(self, monkeypatch, master=False):
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes_raw().hex()
        self.has_key, self.reachable, self.answers, self.port = True, True, True, 28801
        self.caps, self.took = ["sync", "relay"], True
        self.sent, self.registered = [], None
        monkeypatch.setattr(nh.master_node, "_role", master)
        monkeypatch.setattr(nh, "register", self._register)

    def _register(self, pubkey, sign, port, caps):
        sig, _ = nh.registration_signature(sign, port, caps, 1_800_000_000)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey)).verify(
            bytes.fromhex(sig), f"sautium-directory:v1:{port}:{','.join(caps)}:1800000000".encode())
        self.sent.append((pubkey, port, caps))
        if self.registered is not None:
            self.registered.release()
        return self.took

    def volunteer(self):
        async def caps():
            return list(self.caps)
        return nh.Volunteer(identity=lambda: (self.pub, self.key.sign) if self.has_key else None,
                            reachable=lambda: self.reachable, port=lambda: self.port, caps=caps,
                            answers=lambda: self.answers)


def test_a_volunteer_is_listed_only_behind_every_gate(monkeypatch):
    import asyncio
    world = _Gates(monkeypatch)
    for gate in ("has_key", "reachable", "answers"):
        setattr(world, gate, False)
        assert asyncio.run(world.volunteer().step()) is False, gate
        setattr(world, gate, True)
    assert world.sent == []
    volunteer = world.volunteer()
    assert asyncio.run(volunteer.step()) is True
    assert world.sent == [(world.pub, 28801, ["relay", "sync"])]
    # the same entry within the hour is not sent again; a moved port or caps are
    assert asyncio.run(volunteer.step()) is False
    world.port = 28802
    assert asyncio.run(volunteer.step()) is True
    world.caps = ["sync"]
    assert asyncio.run(volunteer.step()) is True
    assert [s[1:] for s in world.sent[1:]] == [(28802, ["relay", "sync"]), (28802, ["sync"])]
    # a refusal is not taken for a listing: the next step asks again
    world.port, world.took = 28803, False
    assert asyncio.run(volunteer.step()) is False and asyncio.run(volunteer.step()) is False
    assert [s[1] for s in world.sent[3:]] == [28803, 28803]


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
    wake; a moved port goes at its wake."""
    import asyncio
    import threading
    world = _Gates(monkeypatch)
    world.reachable = False
    world.registered = threading.Semaphore(0)
    monkeypatch.setattr(nh, "RENEW_S", 0.6)

    async def listed():
        assert await asyncio.to_thread(world.registered.acquire, True, 5)

    async def scenario():
        volunteer = world.volunteer()
        task = asyncio.create_task(volunteer.run())
        await asyncio.sleep(0.1)
        assert world.sent == []
        world.reachable = True
        volunteer.wake()                                  # the verdict turned reachable
        await listed()
        assert len(world.sent) == 1
        volunteer.wake()                                  # the same verdict again
        await asyncio.sleep(0.1)
        assert len(world.sent) == 1
        await listed()                                    # the hour, with no wake
        assert len(world.sent) == 2
        world.port = 28802
        volunteer.wake()                                  # a mapping moved, the verdict asked again
        await listed()
        assert world.sent[-1][1] == 28802
        task.cancel()
    asyncio.run(scenario())


def test_a_look_that_fails_is_said_and_the_next_one_lists(monkeypatch, caplog):
    """A read that failed (the database behind the capabilities) is a warning
    and not the volunteer's end: the next wake lists the node."""
    import asyncio
    import logging
    import threading
    world = _Gates(monkeypatch)
    world.registered = threading.Semaphore(0)
    broken = [True]

    async def scenario():
        async def caps():
            if broken[0]:
                raise OSError("the database went away")
            return ["sync"]
        volunteer = nh.Volunteer(identity=lambda: (world.pub, world.key.sign), reachable=lambda: True,
                                 port=lambda: 28801, caps=caps, answers=lambda: True)
        task = asyncio.create_task(volunteer.run())
        await asyncio.sleep(0.1)
        assert world.sent == []
        broken[0] = False
        volunteer.wake()
        assert await asyncio.to_thread(world.registered.acquire, True, 5)
        task.cancel()
    with caplog.at_level(logging.WARNING, logger=nh.__name__):
        asyncio.run(scenario())
    assert world.sent == [(world.pub, 28801, ["sync"])]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "directory: the look at this node's listing failed: the database went away"]
