"""What a peer sends against the database that would keep it (PEER-INPUT-1):
each bad item is refused alone, what an earlier release stored closes nothing,
and what is taken from peers has its bound. The rules themselves:
test_peer_input.py.

The chat's scenes run in test_chat_mailbox_backend's world — a node's client,
the master's surface and the real Worker code between them."""

import asyncio
import hashlib
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("fastapi")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from desktop import sync_client  # noqa: E402
from desktop.p2p import (chat_client as cc, chat_wire, diag_events, diag_protocol, intake,  # noqa: E402
                         lb_slice_cycle, lb_slice_queries, record_sig as rs, sync_queries, sync_walk)
from desktop.p2p.chat_service import ChatService  # noqa: E402
from tests.p2p.sealed_records import AUTHORITY, ISSUER, STAMPED_AT, pub, seal_track  # noqa: E402
from tests.test_chat_mailbox_backend import (  # noqa: E402,F401
    MASTER, ME, _held, mailbox_client, sender_dsn, worker, world)

NOW = "2026-11-09T09:30:00Z"
MODEL = rs.SEGMENT_MODEL_UUID


@pytest.fixture
def conn(scratch_dsn, monkeypatch):
    monkeypatch.setattr(sync_client, "TRUSTED_AUTHORITIES", [ISSUER])
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE tracks, signing_batches, embedding_models CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
    yield conn
    conn.close()


def _heard(conn) -> int:
    """How many notices `conn` has been told: the round trip brings every one
    committed before it, which a bare poll() may miss (seen 2026-12-26)."""
    conn.cursor().execute("SELECT 1")
    return len(conn.notifies)


def _tracks(conn, n) -> list:
    tracks = sorted(str(uuid.uuid4()) for _ in range(n))
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO tracks (id, title) VALUES (%s, 'x')", [(t,) for t in tracks])
    return tracks


def _binding(key, track, fetched_at=NOW, pad=0) -> tuple:
    """A binding sealed honestly at the time it names; with `pad`, under a
    proof whose one sibling is that many bytes, honestly hashed."""
    b = {"recording_mbid": str(uuid.uuid4()), "confidence": "name_exact", "matcher_version": rs.MATCHER_VERSION}
    # The seal's own rendering, but for a time it cannot render: signed as said
    try:
        payload = rs.enrichment_payload(pub(key), "track_mbid", track, "",
                                        rs.blake2b_hex(rs.canonical_enrichment_blob("track_mbid", b)), fetched_at)
    except (AttributeError, ValueError):
        payload = b"no seal of ours says this"
    sig = rs.sign(payload, key)
    leaf = rs.record_leaf(sig)
    proof = [["00" * pad, "R"]] if pad else []
    root = (hashlib.blake2b(bytes.fromhex(leaf) + bytes(pad), digest_size=32).hexdigest() if pad
            else rs.merkle_tree([leaf])[0])
    ip = str(uuid.uuid4())
    batch = {"author_pubkey": pub(key), "worker_date": STAMPED_AT, "ip_hash": ip,
             "worker_sig": AUTHORITY.sign(rs.timestamp_payload(root, STAMPED_AT, ip)).hex(),
             "authority": ISSUER, "timestamp_version": 2}
    return ({"track_uuid": track, **b, "fetched_at": fetched_at, "author_pubkey": pub(key), "signature": sig,
             "batch_root": root, "merkle_proof": proof}, {root: batch})


def _page(*bindings) -> dict:
    batches = {}
    for _item, batch in bindings:
        batches.update(batch)
    return {"items": [item for item, _batch in bindings], "batches": batches}


# -- a binding, and its proof ------------------------------------------------

@pytest.mark.parametrize("when", ["20000-01-01 00:00:00+00", "4713-01-01 BC", "infinity",
                                  "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", 5])
def test_a_binding_of_an_impossible_time_is_refused_alone(conn, scratch_dsn, caplog, when):
    key = Ed25519PrivateKey.generate()
    tracks = _tracks(conn, 3)
    page = _page(*(_binding(key, t, at) for t, at in zip(tracks, (NOW, when, NOW))))
    client = sync_client.SyncClient(None, db_dsn=scratch_dsn)
    with caplog.at_level(logging.WARNING):
        assert client._import_items("track_mbids", page) == 2
    held = sync_queries.pull_track_mbids(conn, tracks)["items"]
    assert {i["track_uuid"] for i in held} == {tracks[0], tracks[2]}
    assert len([r for r in caplog.records if "track_mbid record(s)" in r.message]) == 1


def test_a_binding_an_earlier_release_stored_so_closes_no_page(conn, scratch_dsn):
    key = Ed25519PrivateKey.generate()
    tracks = _tracks(conn, 3)
    client = sync_client.SyncClient(None, db_dsn=scratch_dsn)
    assert client._import_items("track_mbids", _page(*(_binding(key, t) for t in tracks))) == 3
    with conn.cursor() as cur:
        for track, at in zip(tracks, ("20000-01-01 00:00:00+00", "4713-01-01 00:00:00+00 BC")):
            cur.execute("UPDATE track_mbids SET created_at = %s WHERE track_id = %s", (at, track))
    assert [i["track_uuid"] for i in sync_queries.pull_track_mbids(conn, tracks)["items"]] == [tracks[2]]


@pytest.mark.parametrize("field, bad", [("author_pubkey", "a\x00"), ("author_pubkey", 5), ("author_pubkey", "ab" * 40),
                                        ("author_pubkey", None), ("worker_sig", "spaced")])
def test_a_stamp_the_database_does_not_keep_loses_its_records_alone(conn, scratch_dsn, field, bad):
    """A stamp's submitter is under no signature: a peer may name anybody."""
    key = Ed25519PrivateKey.generate()
    tracks = _tracks(conn, 3)
    bindings = [_binding(key, t) for t in tracks]
    stamp = next(iter(bindings[1][1].values()))
    stamp[field] = " ".join(stamp[field][i:i + 2] for i in range(0, 128, 2)) if bad == "spaced" else bad
    client = sync_client.SyncClient(None, db_dsn=scratch_dsn)
    assert client._import_items("track_mbids", _page(*bindings)) == 2


def test_a_signature_not_written_as_one_loses_its_record_alone(conn, scratch_dsn):
    key = Ed25519PrivateKey.generate()
    tracks = _tracks(conn, 2)
    bindings = [_binding(key, t) for t in tracks]
    item = bindings[0][0]
    item["signature"] = " ".join(item["signature"][i:i + 2] for i in range(0, 128, 2))
    client = sync_client.SyncClient(None, db_dsn=scratch_dsn)
    assert client._import_items("track_mbids", _page(*bindings)) == 1
    assert client._import_items("track_mbids", {"items": [bindings[1][0]], "batches": [1]}) == 0


def test_a_proof_of_any_length_is_neither_taken_nor_served_nor_carried(conn, scratch_dsn):
    key = Ed25519PrivateKey.generate()
    tracks = _tracks(conn, 2)
    client = sync_client.SyncClient(None, db_dsn=scratch_dsn)
    good, padded = _binding(key, tracks[0]), _binding(key, tracks[1], pad=2_000_000)
    assert client._import_items("track_mbids", _page(good, padded)) == 1
    # Stored by a release whose gate read what the proof hashed to
    item, batch = padded
    root, stamp = next(iter(batch.items()))
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO signing_batches (batch_root, author_pubkey, worker_date, ip_hash, worker_sig,
                                                    authority, timestamp_version) VALUES (%s,%s,%s,%s,%s,%s,2)""",
                    (root, stamp["author_pubkey"], stamp["worker_date"], stamp["ip_hash"], stamp["worker_sig"],
                     stamp["authority"]))
        cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version, created_at,
                                                author_pubkey, signature, batch_root, merkle_proof, imported)
                       VALUES (%s, %s, 'name_exact', %s, %s, %s, %s, %s, %s, true)""",
                    (item["recording_mbid"], tracks[1], item["matcher_version"], NOW, item["author_pubkey"],
                     item["signature"], root, json.dumps(item["merkle_proof"])))
    for pull in (sync_queries.pull_track_mbids, sync_queries.PULL_HANDLERS["track_mbids"]):
        served = pull(conn, tracks)
        assert [i["track_uuid"] for i in served["items"]] == [tracks[0]] and root not in served["batches"]


def _sealed(conn, n) -> list:
    tracks, key = _tracks(conn, n), Ed25519PrivateKey.generate()
    with conn.cursor() as cur:
        for t in tracks:
            seal_track(cur, key, t, MODEL, recording=str(uuid.uuid4()), instruments={"piano": 0.5})
    return tracks


@pytest.mark.parametrize("table, category", [("embedding_segments", "segments"), ("audio_features", "audio_features"),
                                             ("track_instruments", "instruments")])
def test_a_stored_record_over_the_bound_is_left_out_whole_and_the_rest_is_served(conn, table, category):
    tracks = _sealed(conn, 2)
    over = json.dumps([["ab" * 32, "R"]] * (rs.PROOF_MAX_STEPS + 20))
    with conn.cursor() as cur:
        if table == "embedding_segments":
            cur.execute("""UPDATE embedding_segments es SET merkle_proof = %s FROM embeddings e
                            WHERE e.id = es.embedding_id AND e.track_id = %s AND segment_index = 1""",
                        (over, tracks[0]))
        else:
            cur.execute(f"UPDATE {table} SET merkle_proof = %s WHERE track_id = %s", (over, tracks[0]))
    items = sync_queries.PULL_HANDLERS[category](conn, tracks)["items"]
    assert [i["track_uuid"] for i in items] == [tracks[1]]


def test_a_segments_answer_is_whole_bundles_within_its_bytes(conn):
    tracks = _sealed(conn, 5)
    whole = sync_queries.pull_segments(conn, tracks)["items"]
    assert [i["track_uuid"] for i in whole] == tracks
    one = max(len(json.dumps(i)) for i in whole)
    part = sync_queries.pull_segments(conn, tracks, max_bytes=3 * one)["items"]
    assert part == whole[:len(part)] and 2 <= len(part) <= 3
    assert sum(len(json.dumps(i["segments"])) for i in part) <= 3 * one
    # One no answer holds is not in the way of those after it
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO embedding_segments (embedding_id, segment_index, vector, author_pubkey, signature,
                                                       batch_root, merkle_proof)
                       SELECT embedding_id, segment_index + n * 1000, es.vector, es.author_pubkey, es.signature,
                              es.batch_root, es.merkle_proof
                         FROM embedding_segments es JOIN embeddings e ON e.id = es.embedding_id
                        CROSS JOIN generate_series(1, 10) n WHERE e.track_id = %s""", (tracks[0],))
    rest = sync_queries.pull_segments(conn, tracks, max_bytes=3 * one)["items"]
    assert rest and [i["track_uuid"] for i in rest] == tracks[1:1 + len(rest)]


# -- how much is taken from peers --------------------------------------------

class _Peer:
    """A peer that answers with one page, `cost` bytes unpacked a question."""
    base_url = "https://192.0.2.9:20001"
    peer = None
    last_health = {}

    def __init__(self, bindings, cost, key="cc" * 32):
        self.peer_pubkey, self.unpacked, self.asked = key, 0, []
        self._items = {item["track_uuid"]: (item, batch) for item, batch in bindings}
        self._cost = cost

    def get_health(self):
        return {"capabilities": []}

    def sync_pull(self, _endpoint, uuids, _headers=None):
        self.asked.append(list(uuids))
        self.unpacked += self._cost
        return _page(*(self._items[u] for u in uuids))


def _run(dsn, peer, taking, tracks, monkeypatch) -> dict:
    """run_sync's own loop over one category, its question of what the peer
    holds answered."""
    monkeypatch.setattr(sync_client, "CATEGORIES", [("track_mbids", "track-mbids", "track")])
    client = sync_client.SyncClient(peer, db_dsn=dsn, batch_size=2, taking=taking)
    monkeypatch.setattr(client, "_holdings_inventory", lambda *a: {"track_mbids": tracks})
    monkeypatch.setattr(client, "_compute_needed", lambda *a: {"track_mbids": tracks})
    return client.run_sync(SimpleNamespace(total=len(tracks), said=lambda: "some"))


@pytest.fixture
def roomy(scratch_dsn, monkeypatch):
    disk = SimpleNamespace(free=100 * 1024 ** 3)
    monkeypatch.setattr(intake, "free_bytes", lambda: disk.free)
    monkeypatch.setattr(intake, "_short", None)
    assert intake.has_room(scratch_dsn)                     # whatever a test before left standing
    return disk


def test_a_peers_budget_ends_its_pull_at_a_page_and_what_came_stays(conn, scratch_dsn, roomy, monkeypatch):
    monkeypatch.setattr(intake, "PEER_RUN_MAX_BYTES", 1000)
    monkeypatch.setattr(intake, "RUN_MAX_BYTES", 2500)
    key, tracks = Ed25519PrivateKey.generate(), _tracks(conn, 8)
    peer = _Peer([_binding(key, t) for t in tracks], cost=600)
    run = intake.Intake(scratch_dsn)
    # Two pages reach it: the third is not asked for, and it is no error
    assert _run(scratch_dsn, peer, run, tracks, monkeypatch) == {"track_mbids": 4}
    assert peer.asked == [tracks[:2], tracks[2:4]]
    # Asked again in the same run at another address: its key is spent
    assert _run(scratch_dsn, peer, run, tracks[4:], monkeypatch) == {}
    assert len(peer.asked) == 2
    # The next run goes on from there
    assert _run(scratch_dsn, peer, intake.Intake(scratch_dsn), tracks[4:], monkeypatch) == {"track_mbids": 4}


def test_a_page_the_gate_refuses_whole_costs_its_peer_the_same(conn, scratch_dsn, roomy, monkeypatch):
    monkeypatch.setattr(intake, "PEER_RUN_MAX_BYTES", 1000)
    key, tracks = Ed25519PrivateKey.generate(), _tracks(conn, 8)
    peer = _Peer([_binding(key, t, "infinity") for t in tracks], cost=600)
    run = intake.Intake(scratch_dsn)
    assert not _run(scratch_dsn, peer, run, tracks, monkeypatch).get("track_mbids")
    assert len(peer.asked) == 2 and run.closed(peer.peer_pubkey) == "peer_budget"


def test_a_run_has_its_own_bound_over_every_peer(conn, scratch_dsn, roomy, monkeypatch):
    monkeypatch.setattr(intake, "PEER_RUN_MAX_BYTES", 1000)
    monkeypatch.setattr(intake, "RUN_MAX_BYTES", 1500)
    key, tracks = Ed25519PrivateKey.generate(), _tracks(conn, 8)
    run, outs = intake.Intake(scratch_dsn), []
    for i in range(3):
        peer = _Peer([_binding(key, t) for t in tracks], cost=600, key=f"{i:064x}")
        outs.append((_run(scratch_dsn, peer, run, tracks, monkeypatch), len(peer.asked)))
    assert outs == [({"track_mbids": 4}, 2), ({"track_mbids": 2, "error": "run_budget"}, 1),
                    ({"error": "run_budget"}, 0)]


def test_a_short_disk_stops_a_pull_between_pages_and_says_so_once(conn, scratch_dsn, roomy, monkeypatch, caplog):
    key, tracks = Ed25519PrivateKey.generate(), _tracks(conn, 8)
    peer = _Peer([_binding(key, t) for t in tracks], cost=600)
    ask = peer.sync_pull

    def filling(*a):
        roomy.free = intake.FLOOR_BYTES - 1
        return ask(*a)
    peer.sync_pull = filling
    with conn.cursor() as cur:
        cur.execute("LISTEN sautium_notices")
    with caplog.at_level(logging.INFO):
        assert _run(scratch_dsn, peer, intake.Intake(scratch_dsn), tracks, monkeypatch) \
            == {"track_mbids": 2, "error": "no_room"}
        for free in (intake.FLOOR_BYTES - 1, intake.FLOOR_BYTES + 1, intake.REOPEN_BYTES - 1):
            roomy.free = free
            assert not intake.has_room(scratch_dsn)
        assert _heard(conn) == 1                            # a disk about the floor is one condition
        monkeypatch.setattr(intake, "_short", None)         # a process started again finds it standing
        assert not intake.has_room(scratch_dsn)
        roomy.free = intake.REOPEN_BYTES
        assert intake.has_room(scratch_dsn)
        roomy.free = intake.FLOOR_BYTES
        assert intake.has_room(scratch_dsn)
    assert _heard(conn) == 2
    assert [r.levelname for r in caplog.records if r.name == intake.__name__] == ["WARNING", "INFO"]


def test_a_shortage_the_database_does_not_take_down_is_told_by_the_next_look(conn, scratch_dsn, roomy,
                                                                            monkeypatch, caplog):
    roomy.free = intake.FLOOR_BYTES - 1
    with caplog.at_level(logging.WARNING):
        assert not intake.has_room("host=127.0.0.1 port=1 dbname=none")
    assert [r.levelname for r in caplog.records if r.name == intake.__name__] == ["WARNING"]
    with conn.cursor() as cur:
        cur.execute("LISTEN sautium_notices")
    assert not intake.has_room(scratch_dsn)
    assert _heard(conn) == 1
    with intake._settling:                                  # another thread at the row: nobody waits for it
        roomy.free = intake.REOPEN_BYTES
        assert intake.has_room("not a dsn")


def test_the_condition_is_a_notice_while_this_node_shares(world, roomy, monkeypatch):
    from config import settings as config
    from routers import settings as routes, sync as sync_routes
    roomy.free = 3 * 1024 ** 3
    said = lambda: [i for i in routes._notice_items() if i["key"] == "network.no_room"]
    monkeypatch.setattr(sync_routes, "sharing_enabled", lambda: True)
    assert said() == []                                     # no peer was refused anything yet
    assert not intake.has_room(config.database_url)
    on = said()
    assert len(on) == 1 and on[0]["domain"] == "network" and on[0]["kind"] == "warning"
    assert on[0]["data"] == {"free_bytes": roomy.free, "needed_bytes": intake.REOPEN_BYTES}
    roomy.free = intake.FLOOR_BYTES                         # not yet: the same condition, from the same moment
    assert not intake.has_room(config.database_url) and said()[0]["since"] == on[0]["since"]
    monkeypatch.setattr(sync_routes, "sharing_enabled", lambda: False)
    assert said() == []
    monkeypatch.setattr(sync_routes, "sharing_enabled", lambda: True)
    roomy.free = intake.REOPEN_BYTES                        # over before the next run says so
    assert said() == []


def test_the_notices_follow_the_sharing_switch(monkeypatch):
    monkeypatch.chdir(BACKEND)                              # main mounts static/ relative to its directory
    import main
    from routers import discovery, settings as routes
    told = []
    monkeypatch.setattr(discovery, "wake_mb_clients", lambda: None)
    monkeypatch.setattr(routes, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(routes, "notify_notice_subscribers", lambda: told.append(1))
    main._drawn_from_sharing((True, True), (False, False))
    assert told == [1]


def test_a_walk_keeps_peers_filters_within_its_bytes():
    from desktop.p2p.bloom import BloomFilter
    mib = 1024 * 1024
    one = lambda: {"tracks": BloomFilter(8 * mib * 8, 7, bytearray(8 * mib)),
                   "instruments": BloomFilter(8 * mib * 8, 7, bytearray(8 * mib))}
    kept = sync_walk.KeptFilters(lambda: sync_walk.HOLDINGS_KEPT_BYTES)
    for i in range(20):
        kept[i] = one()
        assert kept.get(0) is not None or i > 2
    assert sum(map(sync_walk._kept_bytes, kept.values())) <= sync_walk.HOLDINGS_KEPT_BYTES
    assert 0 in kept and 19 in kept and len(kept) == 3      # the one asked for stays, the untouched go


# -- a slice ------------------------------------------------------------------

def test_one_lb_artist_the_database_refuses_loses_that_artist_alone(conn, scratch_dsn, monkeypatch):
    done = []

    def import_slice(c, mbid, *_a):
        with c.cursor() as cur:
            if mbid == "bad":
                cur.execute("SELECT 1/0")
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, '1')", (f"peer_input.{mbid}",))
        done.append(mbid)
        return 7
    monkeypatch.setattr(lb_slice_queries, "import_slice", import_slice)
    batch = [(m, {}, b"", {"author_pubkey": "ee" * 32}) for m in ("a", "bad", "b")]
    assert lb_slice_cycle.import_batch(scratch_dsn, "peer", None, batch, "ff" * 32) == (14, ["bad"])
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'peer\\_input.%' RETURNING key")
        assert sorted(r[0] for r in cur.fetchall()) == ["peer_input.a", "peer_input.b"]


# -- chat --------------------------------------------------------------------

def _boxed(store, text, ts=None, to=MASTER.pub):
    msg_uuid, ts = str(uuid.uuid4()), ts or datetime.now(timezone.utc).isoformat()
    return msg_uuid, ts, store.encrypt_envelope(text, msg_uuid, ts, to)


def _raw(store, to=MASTER.pub, **fields):
    """A box of a program of its own: it says what this code's never does."""
    msg_uuid, ts = str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()
    env = {"v": 3, "uuid": msg_uuid, "ts": ts, "text": "x", "sig": "0" * 128, **fields}
    return msg_uuid, ts, store._box(to, json.dumps(env).encode("ascii"))


def _drop(worker, msg):
    async def go():
        import aiohttp
        async with aiohttp.ClientSession() as session:
            return await mailbox_client.deposit(
                session, master_pubkey=MASTER.pub, sender_pubkey=ME.pub, sign=ME.key.sign,
                encrypted=msg[2], timestamp_iso=msg[1], message_uuid=msg[0], worker_url=worker)
    assert asyncio.run(go()).kept
    return msg[0]


def test_messages_that_cannot_be_kept_leave_the_mailbox_and_the_next_one_arrives(world, worker, caplog):
    for what in (dict(text="a\x00b"), dict(text="\ud800"), dict(text=5), dict(ts="0001-01-01T00:00:00+14:00"),
                 dict(sig="é"), dict(uuid=[1])):
        _drop(worker, _raw(world.store, **what))
    good = _drop(worker, _boxed(world.store, "an honest question to Support"))
    with caplog.at_level(logging.WARNING):
        asyncio.run(world.drain())
    assert _held(world.master_db, good) == 1
    # Whose each was, and never what it said
    assert caplog.text.count(ME.pub[:16]) == 6 and "a\x00b" not in caplog.text and "0001" not in caplog.text
    caplog.clear()
    asyncio.run(world.drain())                              # it was acked: the mailbox is empty
    assert caplog.text == ""


def test_a_database_that_does_not_answer_leaves_the_message_in_the_mailbox(world, worker, monkeypatch):
    import p2p_chat
    kept = _drop(worker, _boxed(world.store, "sent while the database restarts"))
    svc = p2p_chat.get_peer_chat()
    real = svc.handle_incoming

    def away(*a, **k):
        raise psycopg2.OperationalError("the database system is shutting down")
    monkeypatch.setattr(svc, "handle_incoming", away)
    with pytest.raises(psycopg2.OperationalError):
        asyncio.run(world.drain())
    monkeypatch.setattr(svc, "handle_incoming", real)
    asyncio.run(world.drain())
    assert _held(world.master_db, kept) == 1


@pytest.mark.parametrize("at", ["0001-01-01 00:00:00+14", "4713-01-01 00:00:00+00 BC", "20000-01-01 00:00:00+00"])
def test_a_message_stored_with_an_impossible_time_closes_no_thread(world, at):
    from p2p_chat import get_peer_chat
    from routers import p2p as routes
    svc = get_peer_chat()
    for text in ("one", "two"):
        u, ts, boxed = _boxed(world.store, text)
        assert svc.handle_incoming(ME.pub, boxed, ts, u)
    with world.master_db.cursor() as cur:
        cur.execute("SELECT id FROM friends WHERE public_key_hex = %s", (ME.pub,))
        fid = cur.fetchone()[0]
        cur.execute("UPDATE p2p_messages SET timestamp = %s, sent_at = %s WHERE content = 'one'", (at, at))
    assert {m["content"] for m in routes.get_messages(fid)} >= {"one", "two"}
    assert len(chat_wire.export_rows(world.master_db, fid, None)) >= 2


def test_a_launchers_thread_and_a_page_of_history_lose_the_bad_line_alone(world):
    friend = ChatService(world.store.db_dsn, MASTER.key.private_bytes_raw(), MASTER.pub)
    with world.sender_db.cursor() as cur:
        cur.execute("TRUNCATE p2p_messages")
    for msg in (_raw(friend, ME.pub, text="a\x00b"), _raw(friend, ME.pub, ts="0001-01-01T00:00:00+14:00")):
        assert world.store.handle_incoming(MASTER.pub, msg[2], msg[1], msg[0]) is None
    page = [_boxed(friend, "one", to=ME.pub), _raw(friend, ME.pub, text="a\x00b"),
            _raw(friend, ME.pub, ts="0001-01-01T00:00:00+14:00"), _boxed(friend, "three", to=ME.pub)]
    lines = [{"message_uuid": u, "direction": "out", "encrypted": e, "timestamp": t} for u, t, e in page]
    stats = world.client._import_page_blocking({"id": world.support, "username": "s"}, MASTER.pub,
                                               {"messages": [*lines, 5, {"encrypted": 7}]})
    assert stats["imported"] == 2
    with world.sender_db.cursor() as cur:
        cur.execute("SELECT content FROM p2p_messages ORDER BY content")
        assert [r[0] for r in cur.fetchall()] == ["one", "three"]


def test_one_friends_failure_ends_no_other_friends_turn(world, monkeypatch):
    others = [world.store.add_friend(public_key_hex=f"{i:064x}", invite_code=f"X#{i:04X}-0000-0000",
                                     username=f"f{i}", source="manual") for i in (1, 2, 3)]
    for fid in others:
        world.store.store_message(fid, "out", "hello", delivered=False)
    met = []

    async def peers(friend, **_kw):
        met.append(friend["id"])
        if friend["id"] == others[0]:
            raise UnicodeError("label empty or too long")
        return []
    monkeypatch.setattr(world.client, "find_friend_peers", peers)

    async def none(*_a):
        return []
    monkeypatch.setattr(world.client, "_resolve_relay_for", none)
    asyncio.run(world.client._pass_once())
    assert set(met) == set(others)

    met.clear()                                             # the resolver's notices, the same
    with world.sender_db.cursor() as cur:
        cur.execute("UPDATE friends SET bound_identity = NULL")
    from desktop import node_identity
    monkeypatch.setattr(node_identity, "previous_identities", lambda *_a: [{"public_key_hex": "dd" * 32}])
    monkeypatch.setattr(node_identity, "rotation_record", lambda *_a: None)
    asyncio.run(world.client._deliver_rotation_notices())
    assert set(met) >= set(others)

    async def lost(friend, **_kw):
        met.append(friend["id"])
        raise psycopg2.OperationalError("server closed the connection")
    met.clear()
    monkeypatch.setattr(world.client, "find_friend_peers", lost)
    with pytest.raises(psycopg2.OperationalError):          # no friend's own: the pass ends, once
        asyncio.run(world.client._pass_once())
    assert len(met) == 1


def test_a_contact_whose_node_is_not_found_by_an_error_ends_no_other_contacts_turn(world, monkeypatch):
    pending = []
    with world.sender_db.cursor() as cur:
        for i in (1, 2, 3):
            cur.execute("INSERT INTO friends (public_key_hex, invite_code, username, source) "
                        "VALUES (%s, %s, 'p', 'manual') RETURNING id",
                        (f"pending:P#{i:04X}-0000-0000", f"P#{i:04X}-0000-0000"))
            pending.append(cur.fetchone()[0])
    met = []

    async def peers(friend, **_kw):
        met.append(friend["id"])
        if friend["id"] == pending[0]:
            raise UnicodeError("label empty or too long")
        return []
    monkeypatch.setattr(world.client, "find_friend_peers", peers)
    asyncio.run(world.client._do_resolve_pending())
    assert set(met) >= set(pending)

    async def lost(friend, **_kw):
        met.append(friend["id"])
        raise psycopg2.OperationalError("server closed the connection")
    met.clear()
    monkeypatch.setattr(world.client, "find_friend_peers", lost)
    with pytest.raises(psycopg2.OperationalError):
        asyncio.run(world.client._do_resolve_pending())
    assert len(met) == 1


def test_a_message_that_cannot_be_sealed_holds_back_none_after_it(world, monkeypatch):
    friend = world.store.add_friend(public_key_hex="ab" * 32, invite_code="Y#0001-0000-0000", username="y",
                                    source="manual")
    for text in ("first", "bad", "last"):
        world.store.store_message(friend, "out", text, delivered=False)
    handed = []

    def seal(text, *a):
        if text == "bad":
            raise ValueError("no")
        return "sealed"
    monkeypatch.setattr(world.store, "encrypt_envelope", seal)

    async def forward(_fid, _pubkey, messages):
        handed.extend(m["content"] for m in messages)
    monkeypatch.setattr(world.client, "_relay_forward", forward)
    pending = asyncio.run(world.client._pending_for(friend))
    assert [m["content"] for m in pending] == ["first", "bad", "last"]
    asyncio.run(world.client._push_pending_messages(friend, "ab" * 32, pending[1:], []))
    assert handed == ["last"]


# -- a report ----------------------------------------------------------------

def test_a_report_of_an_impossible_time_closes_nothing_at_the_desk(world, monkeypatch):
    from routers import support
    monkeypatch.setattr(support, "_require_master", lambda: None)
    body = json.dumps({"v": 1, "events": [
        {"kind": "node.started", "ts": NOW, "detail": {"a": 1}},
        {"kind": "node.started", "ts": "9999-12-31T23:59:59-14:00", "detail": {}},
        {"kind": "node.started", "ts": "0001-01-01T00:00:00+14:00", "detail": {}}]}).encode()
    events, undated = diag_protocol.decode_report(body)
    assert len(events) == 1 and undated == 2
    with world.master_db.cursor() as cur:                   # stored by an earlier release
        cur.execute("DELETE FROM support_reports")
        for at in (NOW, "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+14:00"):
            cur.execute("INSERT INTO support_reports (node_pubkey, kind, ts, detail) "
                        "VALUES (%s, 'node.started', %s, '{}')", (ME.pub, at))
    assert len(support.support_reports()) == 3
    assert support.support_nodes()


def test_a_spool_with_a_line_the_database_refuses_is_drained_once(world, tmp_path, monkeypatch):
    with world.sender_db.cursor() as cur:
        cur.execute("TRUNCATE diag_events")
    for text in ("a", "b\x00", "c"):
        diag_events.spool(tmp_path, "sync.failed", {"error": text})
    with (next(tmp_path.glob("**/*spool*"))).open("a", encoding="utf-8") as f:
        f.write('{"kind": "sync.failed", "ts": 5, "detail": "x\n[1]\n')
    for _ in range(3):
        diag_events.drain_spool(world.sender_db, tmp_path)
    with world.sender_db.cursor() as cur:
        cur.execute("SELECT detail->>'error' FROM diag_events ORDER BY 1")
        said = [r[0] for r in cur.fetchall()]
    assert "a" in said and "c" in said and len(said) == len(set(said))


# -- a redirect ---------------------------------------------------------------

def test_a_friend_that_answers_with_another_address_is_not_followed(world):
    """A request to a peer ends at that peer's own answer."""
    from aiohttp import web
    from tests.p2p.pinned_peer import Served, tls_context
    met = []

    async def elsewhere(request):
        met.append(request.path)
        raise web.HTTPTemporaryRedirect(where[0])

    async def inner(request):
        met.append("followed")
        return web.json_response({})
    app = web.Application()
    app.router.add_post("/api/chat/key-rotation", elsewhere)
    app.router.add_post("/inner", inner)
    where = [None]
    served = Served(app, tls_context(MASTER))
    try:
        host, port = served.url.removeprefix("https://").rsplit(":", 1)
        for to in (f"{served.url}/inner", "https://" + "a" * 64 + ".example/x"):
            where[0] = to
            status = asyncio.run(world.client._post_rotation_notice(
                {"id": world.support, "public_key_hex": MASTER.pub}, [(host, int(port))],
                {"message": "bQ==", "old_signature": "", "new_signature": ""}))
            assert status == 307
    finally:
        served.close()
    assert met == ["/api/chat/key-rotation"] * 2
