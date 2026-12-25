"""While HQPlayer plays on this machine the node's own P2P work waits at its
next item and goes on at the stop (LISTEN-YIELD-1): the walk before its gap
set and between two pull batches, carry between two parts, both slice
cycles before their names and between requests — an artist page's request
is the person's and is never held —, the DHT's traversal lane between two
initiations, the identity miner between two attempts, on the switch's own
event rather than its pause timer.

No network and no database: the stores are stand-ins, the switch is the
test's own (conftest gives every test a fresh one)."""

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from desktop.p2p import lb_slice_cycle, load_meter, mb_slice_cycle, sync_walk
from desktop.p2p.sync_walk import DeadAddresses, SyncWalk
from tests.walk_plans import fixed_plan  # noqa: E402

WAIT = 5.0


class _Identity:
    pubkey = "ab" * 32


def _refuse(*args, **kwargs):
    raise AssertionError("asked while HQPlayer plays here")


def _stop_after(seconds: float) -> list:
    """The music stops `seconds` from now, from another thread (as the
    manager's status thread says it): returns [the moment it stopped]."""
    at = []

    def stop():
        time.sleep(seconds)
        at.append(time.monotonic())
        load_meter.listening.set(False)

    threading.Thread(target=stop, daemon=True).start()
    return at


# ---------------------------------------------------------------- the walk

def test_a_walk_waits_before_it_looks_for_sources_and_looks_at_the_stop(monkeypatch):
    from desktop.p2p import master_hint, node_hints
    walk = SyncWalk("postgresql://unused", identity=lambda: _Identity(),
                    sharing_enabled=lambda: True)
    looked = []
    monkeypatch.setattr(node_hints, "fetch", lambda cap: looked.append(time.monotonic()) or [])
    monkeypatch.setattr(node_hints, "total", lambda cap: None)
    monkeypatch.setattr(master_hint, "fetch", lambda: None)
    load_meter.listening.set(True)
    stopped = _stop_after(0.3)
    assert asyncio.run(walk.run()) == {}
    assert stopped and looked and looked[0] >= stopped[0]


def test_a_pull_waits_between_two_batches_while_hqplayer_plays_here(monkeypatch):
    """The first batch's import committed, HQPlayer starts: the second batch
    is asked only once it stops."""
    from desktop import sync_client as sc
    walk = SyncWalk("postgresql://unused", identity=lambda: _Identity(),
                    sharing_enabled=lambda: True)
    pulled, stopped = [], {}

    class _Peer:
        unpacked = 0
        base_url, peer_pubkey, last_health = "https://198.51.100.5:21000", "cd" * 32, {"sharing": True}
        carry_offer = carry_push = staticmethod(_refuse)

        def get_health(self):
            return {"capabilities": ["segments"]}

        def sync_inventory(self, tracks):
            return dict(sc.EMPTY_INVENTORY, tracks=list(tracks), audio_features=list(tracks))

        def sync_pull(self, endpoint, uuids, headers=None):
            pulled.append(time.monotonic())
            if len(pulled) == 1:
                load_meter.listening.set(True)        # a play after the first batch
                stopped["at"] = _stop_after(0.3)
            return {"items": [{"track_uuid": uuids[0]}]}

    monkeypatch.setattr(sc.SyncClient, "_compute_needed",
                        lambda self, inventory, use_segments: {"audio_features": inventory["audio_features"]})
    monkeypatch.setattr(sc.SyncClient, "_import_items", lambda self, category, result: len(result["items"]))

    async def db(fn, *args):
        return False                      # peer_refused: not banned

    walk.db = db
    tracks = [f"t{i}" for i in range(1000)]
    out = asyncio.run(walk._sync_from_peer("198.51.100.5:21000", fixed_plan(walk, tracks, []),
                                           lambda msg: None, None, peer_api=_Peer()))
    assert out["audio_features"] == 2
    assert len(pulled) == 2 and pulled[1] >= stopped["at"][0]


def test_carry_waits_between_two_parts_while_hqplayer_plays_here(monkeypatch):
    walk = SyncWalk("postgresql://unused", identity=lambda: _Identity(),
                    sharing_enabled=lambda: True)
    pushed, stopped = [], {}
    monkeypatch.setattr(sync_walk, "_connect", lambda dsn: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(sync_walk.sync_queries, "get_pushable_tracks",
                        lambda conn, limit, carrier=None, features=None: [{"recordings": ["r1"]}])
    monkeypatch.setattr(sync_walk.sync_queries, "PULL_HANDLERS",
                        {c: (lambda conn, uuids: {"items": [{"analysis_version": 1} for _ in uuids]})
                         for c in ("segments", "audio_features", "instruments", "track_mbids")})
    monkeypatch.setattr(sync_walk, "push_parts", lambda payload: [payload])

    def carry_push(category, part):
        pushed.append(time.monotonic())
        if len(pushed) == 1:
            load_meter.listening.set(True)
            stopped["at"] = _stop_after(0.3)
        return {"accepted": len(part["items"])}

    wanted = {"audio_features": ["u1"], "instruments": ["u2"]}
    deadline = time.monotonic() + 60.0
    api = SimpleNamespace(carry_offer=lambda recordings: {"wanted": wanted}, carry_push=carry_push,
                          session_deadline=deadline)
    walk._run_deadline = deadline
    walk._push_to_carrier(api, set(), lambda msg: None)
    assert len(pushed) == 2 and pushed[1] >= stopped["at"][0]
    # The wait was no time of the session nor of the run: both moved by it
    assert api.session_deadline >= deadline + 0.25 and walk._run_deadline == api.session_deadline


# ------------------------------------------------------------- the cycles

PAGE = "a0000000-0000-4000-8000-000000000001"
OTHER = "b0000000-0000-4000-8000-000000000002"


def _lb_cycle(monkeypatch, asked, rows=((OTHER, None, False),)):
    monkeypatch.setattr(lb_slice_cycle, "local_dump_available", lambda dsn: None)
    monkeypatch.setattr(lb_slice_cycle, "published_newest", lambda dsn, family: None)
    monkeypatch.setattr(lb_slice_cycle, "analyze_tables", lambda dsn: None)
    monkeypatch.setattr(lb_slice_cycle, "pending_slice_mbids", lambda dsn, n, version: list(rows))
    cycle = lb_slice_cycle.LbSliceCycle("postgresql://unused", connect=_refuse, dead=DeadAddresses(),
                                        has_identity=lambda: True, sharing_enabled=lambda: True)
    sources = [(SimpleNamespace(base_url="https://198.51.100.5:21000", session_deadline=0,
                                last_health=None), "ef" * 32, None)]

    async def find_sources(listed):
        asked.append(("sources", time.monotonic(), None))
        return sources, None

    async def publish(**state):
        pass

    async def exchange(api, node, source_addr, batch, min_version):
        asked.append(("exchange", time.monotonic(), sorted(batch)))
        return {"imported": len(batch), "recordings": 0, "missing": [], "dropped": 0}

    cycle.find_sources, cycle._publish, cycle._exchange = find_sources, publish, exchange
    return cycle


def test_the_lb_cycle_s_own_run_waits_while_hqplayer_plays_here(monkeypatch):
    asked = []
    cycle = _lb_cycle(monkeypatch, asked)
    load_meter.listening.set(True)
    stopped = _stop_after(0.3)
    asyncio.run(cycle.run(trigger="auto"))
    assert [k for k, _, _ in asked] == ["sources", "exchange"]
    assert all(t >= stopped[0] for _, t, _ in asked)


def test_an_artist_page_s_run_of_the_lb_cycle_is_never_held(monkeypatch):
    asked = []
    cycle = _lb_cycle(monkeypatch, asked)
    load_meter.listening.set(True)
    asyncio.run(asyncio.wait_for(cycle.run(trigger="request"), WAIT))
    assert [k for k, _, _ in asked] == ["sources", "exchange"]
    assert load_meter.listening.active


def test_a_page_opened_while_the_lb_cycle_waits_is_asked_at_once_and_the_rest_at_the_stop(monkeypatch):
    asked = []
    others = [f"c0000000-0000-4000-8000-{i:012d}" for i in range(lb_slice_cycle.PAGE_MBIDS + 60)]
    rows = [(PAGE, None, True)] + [(m, None, False) for m in others]
    cycle = _lb_cycle(monkeypatch, asked, rows)
    monkeypatch.setattr(lb_slice_cycle, "PACKET_GAP", 0.0)
    load_meter.listening.set(True)
    stopped = {}

    async def go():
        run = asyncio.ensure_future(cycle.run(trigger="auto"))
        await asyncio.sleep(0.1)
        assert asked == []
        cycle.request("request")              # a person opens an artist page
        for _ in range(100):
            if any(k == "exchange" for k, _, _ in asked):
                break
            await asyncio.sleep(0.02)
        stopped["at"] = time.monotonic()
        load_meter.listening.set(False)
        await asyncio.wait_for(run, WAIT)

    asyncio.run(go())
    exchanges = [(t, batch) for k, t, batch in asked if k == "exchange"]
    assert PAGE in exchanges[0][1] and exchanges[0][0] < stopped["at"]   # the page's, at once
    assert len(exchanges) > 1 and all(t >= stopped["at"] for t, _ in exchanges[1:])


def test_the_mb_cycle_waits_before_its_names_while_hqplayer_plays_here(monkeypatch):
    read = []
    monkeypatch.setattr(mb_slice_cycle, "dump_held", lambda dsn: None)
    monkeypatch.setattr(mb_slice_cycle, "published_newest", lambda dsn, family: None)
    monkeypatch.setattr(mb_slice_cycle, "pending_names",
                        lambda dsn, n: read.append(time.monotonic()) or [])
    cycle = mb_slice_cycle.MbSliceCycle(
        "postgresql://unused", connect=_refuse, dead=DeadAddresses(), after_import=lambda: None,
        has_identity=lambda: True, sharing_enabled=lambda: True)

    async def find_sources():
        return []

    async def publish(**state):
        pass

    cycle.find_sources, cycle._publish = find_sources, publish
    load_meter.listening.set(True)
    stopped = _stop_after(0.3)
    assert asyncio.run(cycle.run()) == {}
    assert read and read[0] >= stopped[0]


# ------------------------------------------------------------- the DHT lane

def test_the_traversal_lane_grants_no_slot_while_hqplayer_plays_here():
    from desktop.p2p.dht_service import _TraversalLane
    granted = []

    async def go():
        lane = _TraversalLane(0.0, lambda: 1.0)
        lane.start()
        load_meter.listening.set(True)
        stopped = _stop_after(0.3)
        await lane.slot("tail")
        granted.append(time.monotonic())
        await lane.stop()
        return stopped

    stopped = asyncio.run(asyncio.wait_for(go(), WAIT))
    assert granted and granted[0] >= stopped[0]


# ------------------------------------------------------------- the miner

def test_the_miner_waits_on_the_music_s_stop_not_on_its_pause_timer(tmp_path):
    from desktop.p2p import identity_proof as ip
    from desktop.p2p.identity_pow import PowParams
    cert = {"v": 3, "pubkey": os.urandom(32).hex(), "issued_at": "2026-08-17T12:00:00Z",
            "method": "pow", "difficulty": 2, "params_version": 1,
            "email_token": None, "email_class": None, "email_domain_token": None,
            "issuer": "ab" * 32, "sig": os.urandom(64).hex()}
    stop = threading.Event()
    states = []
    timed = []

    class _Stop(threading.Event):
        def wait(self, timeout=None):
            timed.append(timeout)          # the pause timer: memory's, never the music's
            return super().wait(timeout)

    stop = _Stop()
    load_meter.listening.set(True)
    stopped = _stop_after(0.3)
    with ThreadPoolExecutor(1) as miner:        # a thread of its own: it lowers its thread's priority for good
        proof = miner.submit(
            ip.ensure_identity_proof,
            cert, tmp_path / ip.PROOF_FILENAME, stop=stop, on_state=states.append,
            params=PowParams(version=0, memory_kib=8 * 1024, time_cost=1, parallelism=1),
            mem_available_kib=lambda: 10 ** 9, pause_seconds=0.01,
            hold=lambda: "playback" if load_meter.listening.active else None,
            wait_hold=load_meter.listening.hold).result()
    assert proof is not None and stopped
    seq = [(s["status"], s["detail"]) for s in states]
    assert ("paused", "playback") in seq and seq[-1] == ("ready", "proof")
    assert timed == []
