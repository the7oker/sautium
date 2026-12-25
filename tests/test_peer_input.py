"""What a peer sends, before it is kept (PEER-INPUT-1): one rule for a time it
names, one for text the database cannot hold, one bound for a proof — and that
no reader of a peer comes in beside them. What the database does with it is in
test_peer_input_db.py."""

import ast
import copy
import json
import logging
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from desktop.p2p import record_sig as desktop_sig, wire

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

import record_sig as backend_sig  # noqa: E402

BOTH = pytest.mark.parametrize("rs", [desktop_sig, backend_sig], ids=["desktop", "backend"])


# -- a time a peer names ------------------------------------------------------

@pytest.mark.parametrize("value", [
    "2026-12-23T10:00:00Z", "2026-12-23T10:00:00.123456+00:00", "2026-12-23 12:00:00+02:00",
    "1970-01-01T00:00:00Z", "2016-02-29T23:59:59-11:00"])
def test_a_time_a_node_writes_is_taken_in_utc(value):
    at = wire.peer_time(value)
    assert at.utcoffset() == timedelta(0) and at == datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.parametrize("value", [
    "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "9999-12-31T23:59:59Z", "20000-01-01 00:00:00+00",
    "4713-01-01 BC", "infinity", "-infinity", "1969-12-31T23:59:59Z", "2026-12-23T10:00:00", "now", "", None,
    1766484000, ["2026-12-23T10:00:00Z"], "2026-12-23T10:00:00+00:00\x00"])
def test_a_time_no_reader_could_take_back_is_refused(value):
    with pytest.raises(wire.WireError):
        wire.peer_time(value)


def test_a_time_ahead_is_taken_to_tomorrow():
    now = datetime.now(timezone.utc)
    assert wire.peer_time((now + timedelta(hours=23)).isoformat())
    with pytest.raises(wire.WireError):
        wire.peer_time((now + timedelta(hours=25)).isoformat())


# -- text ---------------------------------------------------------------------

@pytest.mark.parametrize("value", ["", "Ніна Сімон 𝄞", {"a": ["b", 1, 1.5, None, True]}, 0, None])
def test_what_the_database_holds_is_storable(value):
    assert wire.storable(value)


@pytest.mark.parametrize("value", ["a\x00b", "\ud800", {"a\x00": 1}, {"a": [{"b": "\udfff"}]},
                                   [float("nan")], float("inf")])
def test_what_it_does_not_hold_is_not(value):
    assert not wire.storable(value)


@pytest.mark.parametrize("raw", [b"", b"[1]", b"1", b"{", b"\xff", b'{"a": "\\u0000"}', b'{"a": "\\ud800"}',
                                 b'{"a": NaN}', b"[" * 100_000])
def test_a_body_that_is_no_object_the_database_holds_is_malformed(raw):
    with pytest.raises(wire.WireError):
        wire.json_object(raw)


# -- a proof ------------------------------------------------------------------

@BOTH
def test_every_proof_this_code_makes_is_taken(rs):
    from sign_audio import MAX_RECORDS_PER_BATCH
    steps = lambda size: (size - 1).bit_length()            # one a doubling of the tree
    for size in [*range(1, 34), 1000]:
        leaves = [f"{i:064x}" for i in range(size)]
        root, proofs = rs.merkle_tree(leaves)
        assert {len(p) for p in proofs} == {steps(size)}
        for leaf, proof in zip(leaves, proofs):
            assert rs.verify_proof(leaf, proof, root)
            assert rs.verify_proof(leaf, json.loads(json.dumps(proof)), root)
    # The largest a signing run makes: its proofs alone are a gigabyte, built
    assert steps(MAX_RECORDS_PER_BATCH) == 18 and 3 * 18 < rs.PROOF_MAX_STEPS


@BOTH
def test_a_proof_not_written_as_one_is_refused_unhashed(rs, monkeypatch):
    leaf = "ab" * 32
    step = ["cd" * 32, "R"]
    root, _ = rs.merkle_tree([leaf, "cd" * 32])
    assert rs.verify_proof(leaf, [step], root)
    hashed = []
    monkeypatch.setattr(rs.hashlib, "blake2b", lambda *a, **k: hashed.append(a) or pytest.fail("hashed"))
    for proof in ([["cd" * 5_000_000, "R"]], [step] * (rs.PROOF_MAX_STEPS + 1), [["cd" * 32, "R", "x" * 1000]],
                  [["CD" * 32, "R"]], [["cd" * 32, "right"]], [["cd" * 31, "R"]], [["zz" * 32, "R"]],
                  {"0": step}, "x", [step, 5], [[["cd" * 32], "R"]]):
        assert rs.verify_proof(leaf, proof, root) is False
    assert not hashed


def test_both_copies_of_the_contract_agree():
    ours, theirs = ((REPO / p / "record_sig.py").read_text(encoding="utf-8") for p in ("desktop/p2p", "backend"))
    assert "_as_written" in ours and ours[ours.index("PROOF_MAX_STEPS"):] == theirs[theirs.index("PROOF_MAX_STEPS"):]


# -- a beacon -----------------------------------------------------------------

def _lan(**kw):
    from desktop.p2p.lan_discovery import LANDiscovery
    return LANDiscovery(node_id="aa" * 32, sync_port=20001, **kw)


def test_a_beacon_of_other_kinds_neither_ends_the_listener_nor_reaches_the_walks_sort():
    lan = _lan()
    said = lambda **kw: lan._parse_beacon(json.dumps({"sautium": 1, "sync_port": 21000, **kw}).encode(), "192.0.2.7")
    assert lan._parse_beacon(b"[1]", "192.0.2.7") is None
    assert lan._parse_beacon(b'{"sautium": 1, "sync_port": ' + b"9" * 5000 + b"}", "192.0.2.7") is None
    for port in (0, -5, 65536, True, "21000", 21000.5, None, 10 ** 30):
        assert said(sync_port=port) is None, port
    ip, port, info = said(artists="many", node_id=["x"], invite_code={"a": 1}, nodes=[21001, "x", 70000, True])
    assert (ip, port) == ("192.0.2.7", 21000)
    assert info == {"node_id": "", "artists": 0, "invite_code": "", "nodes": [21001]}
    assert said(nodes=7)[2]["nodes"] == []
    assert sorted([said(artists="z")[2]["artists"], said(artists=5)[2]["artists"]]) == [0, 5]


# -- the launcher's ports -----------------------------------------------------

def test_a_refused_peer_port_has_a_spare_and_is_taken_back_when_it_is_free(monkeypatch, caplog):
    from desktop import config_manager
    from desktop.p2p import p2p_manager
    kept = []
    monkeypatch.setattr(config_manager, "save_config", lambda c: kept.append(copy.deepcopy(c)))
    with socket.socket() as other:
        other.bind(("0.0.0.0", 0))
        other.listen()
        taken = other.getsockname()[1]
        config = {"p2p": {"listen_port": taken, "node_name": "n"}}
        with caplog.at_level(logging.WARNING):
            spare = p2p_manager.settled_port(config)
        assert spare != taken and 20000 <= spare < 30000
        assert config["p2p"] == {"listen_port": taken, "spare_port": spare, "node_name": "n"}
        assert kept == [config]
        assert str(taken) in caplog.text and str(spare) in caplog.text
        assert p2p_manager.settled_port(config) == spare and len(kept) == 1       # the next start: the same one
        with socket.socket() as another:                                          # and that one held too
            another.bind(("0.0.0.0", spare))
            another.listen()
            third = p2p_manager.settled_port(config)
        assert third not in (taken, spare) and config["p2p"]["spare_port"] == third
    assert p2p_manager.settled_port(config) == taken and len(kept) == 2


def test_the_manager_opens_the_port_it_is_given():
    from desktop.p2p import p2p_manager
    m = p2p_manager.P2PManager("unused", {"p2p": {"listen_port": 20123}}, None)
    assert m.get_status()["http_port"] == 20123
    m._http_port = 20777
    assert m.get_status()["http_port"] == 20777


def test_a_machine_that_gives_no_port_keeps_the_one_drawn(monkeypatch):
    from desktop import config_manager
    from desktop.p2p import p2p_manager
    monkeypatch.setattr(config_manager, "save_config", lambda _: pytest.fail("kept"))
    monkeypatch.setattr(p2p_manager, "_opens", lambda *a: False)
    config = {"p2p": {"listen_port": 20123}}
    assert p2p_manager.settled_port(config) == 20123 and config["p2p"]["listen_port"] == 20123


def test_a_refused_beacon_port_leaves_nothing_behind_and_starts_when_it_is_given():
    import asyncio
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("", 0))
        lan = _lan(discovery_port=other.getsockname()[1])
        with pytest.raises(OSError):
            asyncio.run(lan.start())
        assert not lan._running and lan._sock is None

    async def again():
        await lan.start()
        assert lan._running
        await lan.stop()
    asyncio.run(again())


def test_the_peer_surface_whose_ports_are_refused_goes_on_without_them(monkeypatch, caplog):
    """`_async_main` past the listener and the beacon: a node nobody reaches,
    as one whose TLS failed — not a node with no P2P."""
    import asyncio
    from types import SimpleNamespace
    from desktop.p2p import p2p_manager
    said = []

    async def refused():
        raise OSError(98, "in use")

    async def noted(what):
        said.append(what)
    m = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    m._running, m._no_listener = False, False
    m._sync_server = SimpleNamespace(start=refused)
    m._lan_discovery = SimpleNamespace(set_beaconing=lambda on: said.append(on))
    m._upnp_renewal_task, m._upnp = None, SimpleNamespace(close_ports=lambda: said.append("unmapped"))
    m._chat_client = SimpleNamespace(running=True, note_unreachable=noted)
    assert asyncio.run(m._open_listener()) is False
    assert m._no_listener is True and said == [False, "unmapped", p2p_manager._NO_LISTENER]
    m._running, m._no_listener = True, False         # the health check's restart asks again
    with pytest.raises(OSError):
        asyncio.run(m._open_listener())
    assert m._no_listener is False


def test_the_sibling_probe_leaves_the_loop_to_the_others():
    """A port that takes the connection and never answers is waited for in the
    service's own pool."""
    import asyncio
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        lan = _lan(localhost_probe_ports=[silent.getsockname()[1]])
        lan._running = True

        async def scene():
            probe = asyncio.create_task(lan._localhost_probe_loop())
            longest, last = 0.0, time.monotonic()
            for _ in range(60):
                await asyncio.sleep(0.02)
                longest, last = max(longest, time.monotonic() - last), time.monotonic()
            probe.cancel()
            return longest
        assert asyncio.run(scene()) < 0.5
        lan._pool.shutdown(wait=False, cancel_futures=True)


# -- no reader beside the rules -----------------------------------------------

PEER_MODULES = sorted([*(p.relative_to(REPO).as_posix() for p in (REPO / "desktop/p2p").glob("*.py")),
                       "desktop/api_client.py", "desktop/mb_slice_client.py", "desktop/sync_client.py",
                       "backend/invite_tokens.py", "backend/p2p_app.py", "backend/p2p_chat.py",
                       "backend/record_sig.py", "backend/routers/p2p.py", "backend/routers/peer_chat.py",
                       "backend/routers/peer_diag.py", "backend/routers/support.py", "backend/routers/sync.py"])

_CLOCK = "this machine's clock"
_GATED = "canonical text the Worker signed, or refused before it is read"
_CALENDAR = "a dump's own version, by its pattern"
TIMES = {     # who parses a time by itself, and why it is no peer's
    ("desktop/p2p/wire.py", "peer_time"): "the rule",
    ("desktop/mb_slice_client.py", "_cell_ok"): "its offset alone, the time by wire.peer_time",
    ("desktop/p2p/record_sig.py", "_fmt_fetched_at"): "the seal's rendering, stored only past wire.peer_time",
    ("backend/record_sig.py", "_fmt_fetched_at"): "the seal's rendering, stored only past wire.peer_time",
    ("desktop/p2p/chat_wire.py", "history_cursor"): "the asker's own page, never kept",
    ("desktop/p2p/chat_wire.py", "take_add"): "the Worker writes it",
    ("desktop/sync_client.py", "_unix"): _GATED,
    ("desktop/p2p/identity_registry.py", "parse_issued_at"): _GATED,
    ("desktop/p2p/gate_service.py", "GateService._lease"): _CLOCK,
    ("desktop/p2p/lb_slice_cycle.py", "LbSliceCycle._publish"): _CLOCK,
    ("desktop/p2p/mb_slice_cycle.py", "MbSliceCycle._publish"): _CLOCK,
    ("desktop/p2p/load_meter.py", None): _CLOCK,
    ("desktop/p2p/published.py", None): "the project's own site",
    ("desktop/p2p/lb_slice_queries.py", None): _CALENDAR,
    ("desktop/p2p/slice_trust.py", "fresh"): _CALENDAR,
    ("desktop/p2p/slice_checks.py", "is_version"): _CALENDAR,
    ("desktop/p2p/similarity.py", None): "this node's own observations",
    ("backend/routers/support.py", "support_reports"): "the owner's own question",
    ("backend/routers/support.py", "issue_warrant"): "the owner's own question",
}
BODIES = {    # who reads a request's bytes: everything else takes them decoded
    ("desktop/p2p/sync_server.py", "SyncServer._received"),
    ("desktop/p2p/sync_server.py", "SyncServer._inbound_middleware"),
    ("desktop/p2p/sync_server.py", "SyncServer._json_body"),
    ("desktop/p2p/sync_server.py", "SyncServer._authenticate_peer"),
    ("desktop/p2p/sync_server.py", "SyncServer.handle_carry_push"),
    ("backend/routers/sync.py", "_json_body"),
    ("backend/routers/sync.py", "carry_push"),
    ("backend/routers/peer_chat.py", "_json_body"),
    ("backend/routers/peer_diag.py", "_read_capped"),
}
REDIRECTS = {  # who may follow one: the other end is no peer
    ("desktop/p2p/mailbox_client.py", "deposit"): "the Worker",
    ("desktop/p2p/mailbox_client.py", "MasterMailbox.drain"): "the Worker",
    ("desktop/p2p/mailbox_client.py", "MasterMailbox.read_guard"): "the Worker",
    ("desktop/p2p/sync_server.py", "SyncServer._wake_backend_sse"): "this node's own backend",
}


def _calls(rel: str):
    """(qualified name of the function, call) for every call of a module."""
    def walk(node, where):
        for child in ast.iter_child_nodes(node):
            inside = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            if isinstance(child, ast.Call):
                yield ".".join(where), child
            yield from walk(child, [*where, child.name] if inside else where)
    return walk(ast.parse((REPO / rel).read_text(encoding="utf-8")), [])


def _attribute(call: ast.Call) -> tuple:
    f = call.func
    if not isinstance(f, ast.Attribute):
        return "", ""
    return (f.value.id if isinstance(f.value, ast.Name) else getattr(f.value, "attr", "")), f.attr


def test_every_time_a_peer_names_goes_through_the_one_rule():
    met, stray = set(), []
    for rel in PEER_MODULES:
        for where, call in _calls(rel):
            if _attribute(call)[1] not in ("fromisoformat", "fromtimestamp", "strptime", "utcfromtimestamp"):
                continue
            key = next((k for k in ((rel, where), (rel, None)) if k in TIMES), None)
            if key is None:
                stray.append(f"{rel}:{call.lineno} {where}")
            met.add(key)
    assert stray == [], "wire.peer_time for a time a peer names — or the reason it is none, in TIMES"
    assert set(TIMES) <= met, "a reason with no call left"


def test_every_body_is_read_by_the_one_reader():
    met = set()
    for rel in ("desktop/p2p/sync_server.py", "backend/p2p_app.py", "backend/routers/sync.py",
                "backend/routers/peer_chat.py", "backend/routers/peer_diag.py"):
        met |= {(rel, where) for where, call in _calls(rel) if _attribute(call)[0] == "request"
                and _attribute(call)[1] in ("json", "text", "read", "post", "body", "form", "stream")}
        # A model of FastAPI's reads the body beside the reader, and answers
        # a text it cannot write back with an error
        assert "pydantic" not in (REPO / rel).read_text(encoding="utf-8"), rel
    assert met == BODIES, "the surface's _json_body: in time, an object, of text the database holds"


def test_no_request_to_a_peer_follows_a_redirect():
    met, stray = set(), []
    for rel in PEER_MODULES:
        for where, call in _calls(rel):
            if _attribute(call)[0] != "session" or _attribute(call)[1] not in ("get", "post", "request"):
                continue
            if (rel, where) in REDIRECTS:
                met.add((rel, where))
            elif not any(k.arg == "allow_redirects" and getattr(k.value, "value", None) is False
                         for k in call.keywords):
                stray.append(f"{rel}:{call.lineno} {where}")
    assert stray == [], "allow_redirects=False: a peer's answer names no other place to send to"
    assert met == set(REDIRECTS)
