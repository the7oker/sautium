"""What a node asks of its router, and what it believes of the answer
(PI-NODE-2C DESIGN §5.3, R1).

A second node behind one router asked for the external port its neighbour
held: the router said yes — over its own static forward of that port, which
its mapping table does not list — and the node announced a port that led to
the neighbour (PI-NODE-2B §8.3). The mapper now looks before it asks, checks
a new mapping from inside, and counts a refused renewal as a lost mapping.

The router is a fake with miniupnpc's five calls; the nodes that answer on
the "public" address are loopback TLS servers bound to a chosen key."""

import asyncio
import datetime
import inspect
import logging
import math
import socket
import ssl
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import p2p_identity  # noqa: E402
import tls_gen  # noqa: E402
from desktop import portmap
from desktop.p2p import peer_auth, upnp_service
from desktop.p2p.upnp_service import UPnPService, leads_here

LAN, NEIGHBOUR = "192.168.7.20", "192.168.7.30"


class FakeIgd:
    """A router that says yes to anyone, as §8.3's did: an add over another
    device's mapping takes it, and an add over one of its own static
    forwards (`static`) is accepted and listed, and forwards nothing."""
    lanaddr = LAN

    def __init__(self):
        self.table = {}           # (external, protocol) -> (host, port, description)
        self.static = set()
        self.refuses = set()
        self.asked = []

    def externalipaddress(self):
        return "127.0.0.1"        # where the loopback "public" servers listen

    def getspecificportmapping(self, external, protocol):
        held = self.table.get((external, protocol))
        return held and (held[0], held[1], held[2], True, 3600)

    def addportmapping(self, external, protocol, host, port, description, _remote, _lease):
        self.asked.append(external)
        if external in self.refuses:
            return False
        self.table[(external, protocol)] = (host, port, description)
        return True

    def deleteportmapping(self, external, protocol):
        return self.table.pop((external, protocol), None) is not None


@pytest.fixture
def igd(monkeypatch):
    router = FakeIgd()
    monkeypatch.setattr(upnp_service, "HAS_UPNP", True)
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: router)
    return router


def _key():
    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes_raw().hex()


def _bound_context(tmp_path, node_key=None) -> ssl.SSLContext:
    """A server context whose certificate carries `node_key`'s binding — a
    peer surface's — or none."""
    tls_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "node")])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(tls_key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(minutes=5))
               .not_valid_after(now + datetime.timedelta(days=1)))
    if node_key is not None:
        spki = tls_key.public_key().public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        pub = node_key.public_key().public_bytes_raw().hex()
        builder = builder.add_extension(x509.UnrecognizedExtension(
            x509.ObjectIdentifier(peer_auth.TLS_BINDING_OID),
            peer_auth.tls_binding_value(node_key.sign, pub, spki)), critical=False)
    cert = builder.sign(tls_key, hashes.SHA256())
    folder = tmp_path / f"tls-{x509.random_serial_number()}"
    folder.mkdir()
    (folder / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "k.pem").write_bytes(tls_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(folder / "c.pem"), str(folder / "k.pem"))
    return ctx


class Answering:
    """A loopback listener that completes each connection's TLS handshake
    (or, with no context, answers in the clear) and closes it."""

    def __init__(self, ctx=None, port=0):
        self.ctx = ctx
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                if self.ctx is None:
                    conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
                else:
                    self.ctx.wrap_socket(conn, server_side=True).close()
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self.sock.close()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _neighbour(ctx) -> "Answering":
    """A listener on a port whose next one nothing answers on (no hairpin is
    told there). The kernel gives the listener's port; the one after it may be
    any socket's of this process — a server an earlier file of the run left
    listening, a connection of this one — so a listener beside a taken port
    is closed and another made."""
    for _ in range(50):
        neighbour = Answering(ctx)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", neighbour.port + 1))
            except OSError:
                neighbour.close()
                continue
        return neighbour
    raise AssertionError("no listener's next port was free in 50 tries")


# -- the look ----------------------------------------------------------------------

def test_a_port_another_device_holds_is_never_asked_for(igd):
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "the neighbour's")
    upnp = UPnPService(ports=[8801])
    assert upnp.open_ports() == "127.0.0.1"
    assert upnp.get_external_port(8801) == 8802
    assert igd.asked == [8802]
    assert igd.table[(8801, "TCP")] == (NEIGHBOUR, 8801, "the neighbour's")


def test_another_port_of_this_machine_is_not_taken_over_either(igd):
    igd.table[(8801, "TCP")] = (LAN, 24680, "a launcher node here")
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8802
    assert igd.table[(8801, "TCP")][1] == 24680


def test_this_nodes_own_mapping_is_renewed(igd):
    igd.table[(8801, "TCP")] = (LAN, 8801, "Sautium (8801)")
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801 and igd.asked == [8801]


def test_a_router_that_will_not_say_is_asked_as_before(igd, monkeypatch):
    def refuses(*_a):
        raise Exception("Invalid Args")
    monkeypatch.setattr(igd, "getspecificportmapping", refuses)
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801


def test_a_client_named_and_not_numbered_is_asked_as_before(igd):
    """A router may name a mapping's client by host name: whose it is cannot
    be read, and taking it for another's would drop the node's own mapping
    at every renewal."""
    igd.table[(8801, "TCP")] = ("node.lan", 8801, "Sautium (8801)")
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801


def test_five_ports_held_leave_the_node_unmapped(igd):
    for port in range(8801, 8806):
        igd.table[(port, "TCP")] = (NEIGHBOUR, port, "held")
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) is None and igd.asked == []


def test_the_cli_refuses_a_port_that_leads_elsewhere(igd, monkeypatch):
    import argparse
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "the neighbour's")
    monkeypatch.setattr(portmap, "_igd_or_exit", lambda: igd)
    monkeypatch.setattr(portmap, "answers_as_peer_surface", lambda port: True)
    with pytest.raises(SystemExit) as refused:
        portmap.cmd_map(argparse.Namespace(port=8801, external=None, udp=False, lease=0, name="",
                                           keep=False, pcp=False))
    assert NEIGHBOUR in str(refused.value) and igd.asked == []


# -- the check from inside -----------------------------------------------------------

def test_the_inside_check_tells_this_node_from_another_and_from_silence(tmp_path):
    mine, mine_pub = _key()
    other, _ = _key()
    check = leads_here(lambda: mine_pub)
    here, neighbour = Answering(_bound_context(tmp_path, mine)), Answering(_bound_context(tmp_path, other))
    unbound, clear = Answering(_bound_context(tmp_path)), Answering()
    try:
        assert check("127.0.0.1", here.port) is True
        assert check("127.0.0.1", neighbour.port) is False
        assert check("127.0.0.1", unbound.port) is None        # TLS, but no node's
        assert check("127.0.0.1", clear.port) is None          # something else entirely
        assert check("127.0.0.1", _free_port()) is None        # no hairpin, no answer
        assert leads_here(lambda: None)("127.0.0.1", here.port) is None     # no account yet
    finally:
        for server in (here, neighbour, unbound, clear):
            server.close()


def test_a_yes_over_the_routers_own_forward_is_given_back_for_the_next_port(igd, tmp_path):
    """§8.3 whole: the router forwards the port to the neighbour by a rule
    of its own, says yes to this node's mapping of it, and the neighbour's
    key answers on the public address."""
    mine, mine_pub = _key()
    other, _ = _key()
    neighbour = _neighbour(_bound_context(tmp_path, other))
    port = neighbour.port
    igd.static.add(port)
    try:
        upnp = UPnPService(ports=[port], leads_here=leads_here(lambda: mine_pub))
        upnp.open_ports()
    finally:
        neighbour.close()
    assert igd.asked == [port, port + 1]
    assert upnp.get_external_port(port) == port + 1
    assert (port, "TCP") not in igd.table


def test_a_mapping_another_node_answers_on_is_removed(igd):
    upnp = UPnPService(ports=[8801], leads_here=lambda ip, port: port != 8801)
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8802
    assert list(igd.table) == [(8802, "TCP")]


def test_a_check_that_learns_nothing_keeps_the_mapping(igd):
    asked = []
    upnp = UPnPService(ports=[8801], leads_here=lambda ip, port: asked.append((ip, port)))
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801
    assert asked == [("127.0.0.1", 8801)]       # once, of the router's public address


# -- the renewal ---------------------------------------------------------------------

def test_a_refused_renewal_is_a_lost_mapping(igd):
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801
    igd.refuses.update(range(8801, 8806))
    assert upnp.renew_ports() is False
    assert upnp.get_external_port(8801) is None


def test_a_mapping_that_now_leads_elsewhere_is_lost_and_the_next_port_taken(igd):
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "taken while the lease was out")
    assert upnp.renew_ports() is True
    assert upnp.get_external_port(8801) == 8802
    assert igd.table[(8801, "TCP")][0] == NEIGHBOUR


def test_a_renewal_that_holds_keeps_the_port(igd):
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.renew_ports() is True
    assert upnp.get_external_port(8801) == 8801 and igd.asked == [8801, 8801]


def test_the_announce_hears_of_a_lost_mapping(igd, monkeypatch):
    """keep_mapped tells its listener the external port is gone — the
    runtime then announces its local port and asks the verdict again."""
    monkeypatch.setattr(upnp_service, "LEASE_DURATION", 0.01)
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    igd.refuses.update(range(8801, 8806))

    async def scene():
        heard = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(upnp.keep_mapped(8801, heard.set_result))
        try:
            return await asyncio.wait_for(heard, 10)
        finally:
            task.cancel()
    assert asyncio.run(scene()) is None


# -- a node born under a running process ------------------------------------------------
# PI-NODE-2C's evening on a 4 GB Pi (F1, F7): the node's first start has no
# account, so its peer certificate is bound to no key and the mapper's check
# from inside has none to pin; the account is then made with no restart.

def test_a_surface_started_with_no_identity_answers_under_it_once_it_has_one(tmp_path):
    key, pub = _key()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_gen.load_bound(ctx, tmp_path)                           # the start, no account yet
    surface = Answering(ctx)
    try:
        assert leads_here(lambda: pub)("127.0.0.1", surface.port) is None   # every pinned dial refused
        cert = tls_gen.load_bound(ctx, tmp_path, (pub, key.sign))            # the account is made
        assert leads_here(lambda: pub)("127.0.0.1", surface.port) is True   # the same listener
        made = cert.read_bytes()
        tls_gen.load_bound(ctx, tmp_path, (pub, key.sign))
        assert cert.read_bytes() == made                        # not minted again for the key it has

        new, new_pub = _key()                                   # a rotation
        tls_gen.load_bound(ctx, tmp_path, (new_pub, new.sign))
        assert leads_here(lambda: new_pub)("127.0.0.1", surface.port) is True
        assert leads_here(lambda: pub)("127.0.0.1", surface.port) is False
    finally:
        surface.close()


def test_a_port_taken_before_the_node_had_a_key_is_given_back_when_it_has_one(igd, tmp_path):
    """The router forwards the port to a neighbour by a rule of its own and
    says yes to this node's mapping of it; the node has no key yet, so its
    check learns nothing and the mapping stands — until the key appears."""
    mine, mine_pub = _key()
    other, _ = _key()
    neighbour = _neighbour(_bound_context(tmp_path, other))
    port = neighbour.port
    igd.static.add(port)
    held = []
    try:
        upnp = UPnPService(ports=[port], leads_here=leads_here(lambda: held[0] if held else None))
        upnp.open_ports()
        assert upnp.get_external_port(port) == port
        assert upnp.recheck() is False              # still no key: nothing learnt, nothing moved
        assert upnp.get_external_port(port) == port

        held.append(mine_pub)
        assert upnp.recheck() is True
    finally:
        neighbour.close()
    assert upnp.get_external_port(port) == port + 1
    assert list(igd.table) == [(port + 1, "TCP")]
    assert upnp.recheck() is False                  # the port it holds now: nothing more to give back


def test_a_recheck_leaves_a_mapping_that_leads_here(igd, tmp_path):
    mine, mine_pub = _key()
    here = Answering(_bound_context(tmp_path, mine))
    try:
        upnp = UPnPService(ports=[here.port], leads_here=leads_here(lambda: mine_pub))
        upnp.open_ports()
        assert upnp.recheck() is False
    finally:
        here.close()
    assert upnp.get_external_port(here.port) == here.port
    assert igd.asked == [here.port]


def test_a_recheck_with_nothing_mapped_asks_nobody(igd):
    asked = []
    upnp = UPnPService(ports=[8801], leads_here=lambda ip, port: asked.append(port))
    assert upnp.recheck() is False
    assert asked == [] and igd.asked == []


def test_a_recheck_asks_the_gate_before_it_maps_again(igd):
    answers, verdict = [True], {}
    upnp = UPnPService(ports=[8801], gate=lambda: answers[0], leads_here=lambda ip, port: verdict.get(port))
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801

    verdict[8801], answers[0] = False, False        # a neighbour's port, and the surface no longer answers
    assert upnp.recheck() is True
    assert upnp.get_external_port(8801) is None
    assert igd.table == {} and igd.asked == [8801]


def test_a_recheck_that_finds_no_port_leaves_the_node_unmapped(igd):
    verdict = {}
    upnp = UPnPService(ports=[8801], leads_here=lambda ip, port: verdict.get(port))
    upnp.open_ports()
    verdict.update({port: False for port in range(8801, 8806)})
    assert upnp.recheck() is True
    assert upnp.get_external_port(8801) is None
    assert igd.table == {}


# -- no identity, no mapping; the master's one port (MOVE-PREP-1, B-190) ------------------
# MASTER-PI E0, F20: a lab node with no account mapped the router's 8801 — the
# port a static forward gives the master — and another node on that LAN had
# walked to 8802 for the same port. The master's mailbox signs 8801 whatever
# its mapper took.

def test_a_node_with_no_identity_maps_no_port_until_its_key_appears(igd):
    held = []
    upnp = UPnPService(ports=[8801], identity=lambda: held[0] if held else None)
    assert upnp.open_ports() is None
    assert upnp.renew_ports() is False and upnp.recheck() is False
    assert igd.asked == [] and igd.table == {}          # the router was never asked
    held.append("ab" * 32)
    assert upnp.recheck() is True                       # the account's moment
    assert upnp.get_external_port(8801) == 8801 and igd.asked == [8801]
    upnp.open_ports()                                   # the start's own map, arriving after it
    assert upnp._mapped == [(8801, 8801)] and igd.asked == [8801]


def test_a_renewal_maps_the_port_of_a_node_whose_key_appeared_since(igd):
    held = []
    upnp = UPnPService(ports=[8801], identity=lambda: held[0] if held else None)
    upnp.open_ports()
    held.append("ab" * 32)
    assert upnp.renew_ports() is True and upnp.get_external_port(8801) == 8801


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def test_the_master_asks_for_the_port_it_declares_and_never_the_next(igd, caplog):
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "another node's")
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.open_ports() == "127.0.0.1"
    assert upnp.get_external_port(8801) is None and igd.asked == []         # an ordinary node took 8802 here
    assert igd.table == {(8801, "TCP"): (NEIGHBOUR, 8801, "another node's")}
    said = _errors(caplog)
    assert len(said) == 1 and "8801, the port this node declares" in said[0]
    assert f"is held on the router for {NEIGHBOUR}:8801" in said[0] and "no other port taken" in said[0]
    assert "not reachable at the port it declares" in said[0]


def test_what_is_wrong_with_the_declared_port_is_an_error_once_and_again_when_it_changes(igd, caplog):
    """Review round 1: the mapping is asked again at every renewal (7.5 min)
    for as long as it lasts — one error for one thing wrong, not 32 a day."""
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "another node's")
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        upnp.open_ports()
        assert upnp.renew_ports() is False and upnp.renew_ports() is False
        assert len(_errors(caplog)) == 1
        assert caplog.text.count("is held on the router for") == 3          # said each time, at info after the first
        igd.table[(8801, "TCP")] = (NEIGHBOUR, 24680, "another port of it")
        upnp.renew_ports()
        assert len(_errors(caplog)) == 2                                    # another thing wrong
        del igd.table[(8801, "TCP")]
        assert upnp.renew_ports() is True                                   # and it heals by itself
        igd.table[(8801, "TCP")] = (NEIGHBOUR, 24680, "taken again")
        assert upnp.renew_ports() is False
        assert len(_errors(caplog)) == 3                                    # found again: an error again


def test_a_refusal_of_the_declared_port_is_an_error_and_no_other_port(igd, caplog):
    """With nothing learnt from inside (no answer through the router's own
    address) the line claims no more than is known: a forward of the
    router's own may lead here all the same."""
    igd.refuses.add(8801)
    verdict = [None]
    upnp = UPnPService(ports=[8801], declared=lambda: 8801, leads_here=lambda ip, port: verdict[0])
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        upnp.open_ports()
        assert upnp.get_external_port(8801) is None and igd.asked == [8801]
        said = _errors(caplog)
        assert len(said) == 1 and "the router refused a mapping of 8801" in said[0]
        assert "learnt nothing" in said[0] and "only where a forward of the router's own leads here" in said[0]
        assert "not reachable" not in said[0]
        verdict[0] = False                                                  # and where another node answers there
        upnp.renew_ports()
    assert len(_errors(caplog)) == 2 and "another node answers there" in _errors(caplog)[1]
    assert 8802 not in igd.asked


def test_the_declared_port_another_node_answers_on_is_given_back_and_said(igd, tmp_path, caplog):
    mine, mine_pub = _key()
    other, _ = _key()
    neighbour = Answering(_bound_context(tmp_path, other))
    igd.static.add(neighbour.port)
    try:
        upnp = UPnPService(ports=[neighbour.port], leads_here=leads_here(lambda: mine_pub),
                           declared=lambda: neighbour.port)
        with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
            upnp.open_ports()
    finally:
        neighbour.close()
    assert upnp.get_external_port(neighbour.port) is None
    assert igd.table == {} and igd.asked == [neighbour.port]                # given back; the next never asked
    assert len(_errors(caplog)) == 1 and "another node answers there" in _errors(caplog)[0]


def test_a_declared_port_the_routers_own_forward_leads_here_is_no_error(igd, tmp_path, caplog):
    """His static forward of the port to the master itself, on a router that
    then refuses a mapping of it: the master is reachable at the port it
    declares, by no mapping of its own."""
    mine, mine_pub = _key()
    here = Answering(_bound_context(tmp_path, mine))
    igd.refuses.add(here.port)
    try:
        upnp = UPnPService(ports=[here.port], leads_here=leads_here(lambda: mine_pub), declared=lambda: here.port)
        with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
            upnp.open_ports()
    finally:
        here.close()
    assert upnp.get_external_port(here.port) is None and _errors(caplog) == []
    assert "leads here all the same" in caplog.text


def test_the_declared_port_is_the_external_one_whatever_port_listens(igd):
    upnp = UPnPService(ports=[8801], declared=lambda: 9901)
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 9901 and igd.table[(9901, "TCP")][:2] == (LAN, 8801)


def test_a_declared_mapping_lost_at_a_renewal_or_a_recheck_is_never_another_port(igd, caplog):
    verdict = {}
    upnp = UPnPService(ports=[8801], declared=lambda: 8801, leads_here=lambda ip, port: verdict.get(port))
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801
    verdict[8801] = False                               # a key that changed, and a neighbour answers there
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.recheck() is True
    assert upnp.get_external_port(8801) is None and igd.table == {} and 8802 not in igd.asked
    assert len(_errors(caplog)) == 1
    verdict.clear()
    upnp.open_ports()
    assert upnp.get_external_port(8801) == 8801
    igd.table[(8801, "TCP")] = (NEIGHBOUR, 8801, "taken over")              # the router gave it to another device
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.renew_ports() is False
    assert upnp.get_external_port(8801) is None and 8802 not in igd.asked
    assert len(_errors(caplog)) == 1 and NEIGHBOUR in _errors(caplog)[0]


def test_a_mapping_the_identitys_event_made_is_not_told_again_by_the_next_renewal(igd, monkeypatch):
    """Review round 1: the event's own caller tells the DHT and asks the
    verdict; the renewal loop tells only what a renewal changed."""
    monkeypatch.setattr(upnp_service, "LEASE_DURATION", 0.4)
    held = []
    upnp = UPnPService(ports=[8801], identity=lambda: held[0] if held else None)
    upnp.open_ports()

    async def scene():
        told, renewals, twice = [], [], asyncio.Event()
        loop, renew = asyncio.get_running_loop(), upnp.renew_ports

        def counted():
            renewals.append(1)
            if len(renewals) == 2:
                loop.call_soon_threadsafe(twice.set)
            return renew()
        monkeypatch.setattr(upnp, "renew_ports", counted)
        task = asyncio.create_task(upnp.keep_mapped(8801, told.append))
        try:
            await asyncio.sleep(0)                      # the loop is waiting out its first interval
            held.append("ab" * 32)
            assert upnp.recheck() is True               # the account is made
            await asyncio.wait_for(twice.wait(), 10)    # one whole renewal has passed
        finally:
            task.cancel()
        return told
    assert asyncio.run(scene()) == [] and upnp.get_external_port(8801) == 8801


def test_a_docker_node_maps_by_its_key_and_the_master_by_the_port_its_mailbox_signs(igd, monkeypatch):
    """The wiring (backend/main._start_host_network): the mapper asks for the
    node's key and maps at the identity's event; the master's declared port
    is the one function its mailbox states."""
    monkeypatch.chdir(Path(p2p_identity.__file__).parent)   # main mounts static/ relative to its directory
    import main
    from desktop.p2p import master_node
    port, key = _free_port(), []
    monkeypatch.setattr(main.settings, "p2p_sync_port", port)
    monkeypatch.setattr(main.settings, "p2p_announce_port", 0)
    monkeypatch.setattr(main.settings, "p2p_trusted_front", False)
    monkeypatch.setattr(p2p_identity, "resolve_identity", lambda settings: (
        {"public_key_hex": key[0], "node_id": "n", "invite_code": "Node#0000-0000-0000"} if key else None))
    monkeypatch.setattr(upnp_service, "answers_as_peer_surface", lambda asked: asked == port)
    monkeypatch.setattr(master_node, "_role", False)
    for name in ("_upnp", "_lan_discovery", "_peer_tls", "_dht_service"):
        monkeypatch.setattr(main, name, None)
    listening = asyncio.Event()
    monkeypatch.setattr(main, "_peer_ready", listening)
    heard = []
    monkeypatch.setattr(main, "_peer_port_mapped", heard.append)

    main._start_host_network()
    assert main._upnp.open_ports() is None and igd.asked == []              # no account yet: the router not asked
    key.append(_key()[1])
    asyncio.run(main._peer_surface_follows_identity())                      # the account, before the surface listens:
    assert heard == [] and igd.asked == []                                  # the start's own task maps once it does
    listening.set()
    asyncio.run(main._peer_surface_follows_identity())                      # the account is made
    assert heard == [port] and igd.table[(port, "TCP")][:2] == (LAN, port)

    monkeypatch.setattr(master_node, "_role", True)
    monkeypatch.setattr(main.settings, "p2p_announce_port", port + 100)     # the number the master states
    igd.table.clear()
    igd.table[(port + 100, "TCP")] = (NEIGHBOUR, port, "another node's")
    main._start_host_network()
    main._upnp.open_ports()
    assert main._upnp.get_external_port(port) is None                       # and no walk off it
    assert igd.asked == [port]
    del igd.table[(port + 100, "TCP")]
    main._upnp.open_ports()
    assert igd.table[(port + 100, "TCP")][:2] == (LAN, port)
    assert "peer_port=_peer_port()" in inspect.getsource(main.lifespan)     # the mailbox signs the same function's


def test_a_follower_that_fails_is_said_and_the_next_still_hears(monkeypatch, caplog):
    monkeypatch.setattr(p2p_identity, "_followers", [])
    heard = []

    async def broken():
        raise RuntimeError("the certificate's folder is gone")

    async def next_one():
        heard.append("next")

    p2p_identity.on_change(broken)
    p2p_identity.on_change(next_one)
    asyncio.run(p2p_identity.changed())
    assert heard == ["next"]
    assert "broken did not follow the identity's change" in caplog.text


def test_the_identitys_event_reaches_each_follower_once(monkeypatch):
    monkeypatch.setattr(p2p_identity, "_followers", [])
    heard = []

    async def follower():
        heard.append("peer surface")

    p2p_identity.on_change(follower)
    p2p_identity.on_change(follower)                # a second lifespan in one process
    asyncio.run(p2p_identity.changed())
    assert heard == ["peer surface"]


# -- the address moves (NET-ADDR-1, B-473) ----------------------------------------------
# The master's cable was pulled while its Wi-Fi held the same network. Its
# renewal, 41 minutes on, asked the router — from the Wi-Fi's address — to map
# 8801 to the cable's, which was gone: a router in secure mode maps a port
# only to the address that asks, and it was refused. The re-discovery then
# found 8801 held for the cable's address and took no other port (the master
# declares 8801): off the internet until the router's lease ran out.

WIRED, WIFI, GATEWAY = "192.168.7.40", "192.168.7.41", "192.168.7.1"


class Router:
    """A router this machine speaks to from `here[0]` — the routing table's
    answer, which lan_address reads. `secure`: miniupnpd's default, a mapping
    made or removed only by the address it names (the owner's router);
    else one that names any client. Leases count down on a clock the test
    holds; `permanent_only`: UPnP error 725 to any lease but 0."""
    router = GATEWAY
    control_url = f"http://{GATEWAY}:5000/ctl/IPConn"
    lanaddr = "198.51.100.99"           # discovery's: never what a mapping names

    def __init__(self, here, secure=True, permanent_only=False, clock=lambda: 0.0):
        self.here, self.secure, self.permanent_only, self.clock = here, secure, permanent_only, clock
        self.table = {}                 # external -> (host, port, description, until)
        self.asked = []                 # (external, host, lease)
        self.removed = []
        self.protocols = []             # each call's: a mapping's protocol is asked for in every one

    def _expire(self):
        for ext, held in list(self.table.items()):
            if held[3] is not None and held[3] <= self.clock():
                del self.table[ext]

    def externalipaddress(self):
        return "127.0.0.1"

    def getspecificportmapping(self, external, protocol):
        self._expire()
        self.protocols.append(protocol)
        held = self.table.get(external)
        if held is None:
            return None
        left = 0 if held[3] is None else math.ceil(held[3] - self.clock())
        return (held[0], held[1], held[2], True, left)

    def addportmapping(self, external, protocol, host, port, description, _remote, lease):
        self._expire()
        self.asked.append((external, host, lease))
        self.protocols.append(protocol)
        if self.permanent_only and lease:
            raise Exception("OnlyPermanentLeasesSupported")
        if self.secure and host != self.here[0]:
            raise Exception("Action not authorized")
        held = self.table.get(external)
        if held is not None and held[0] != host:
            raise Exception("ConflictInMappingEntry")
        self.table[external] = (host, port, description, self.clock() + lease if lease else None)
        return True

    def deleteportmapping(self, external, protocol):
        self.protocols.append(protocol)
        held = self.table.get(external)
        if held is None:
            raise Exception("NoSuchEntryInArray")
        if self.secure and held[0] != self.here[0]:
            raise Exception("Action not authorized")
        del self.table[external]
        self.removed.append(external)
        return True


@pytest.fixture
def moving(monkeypatch):
    """The routing table's answer toward the router, which the test moves —
    the default route's source with it, as on a home network."""
    here = [WIRED]
    monkeypatch.setattr(upnp_service, "source_toward", lambda host: here[0] if host == GATEWAY else None)
    monkeypatch.setattr(upnp_service, "default_source", lambda: here[0])
    monkeypatch.setattr(upnp_service, "HAS_UPNP", True)
    return here


def _routed(monkeypatch, router):
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: router)
    return router


def test_the_lease_is_ten_minutes_renewed_at_three_quarters():
    """The bound of a mapping this node can neither renew nor remove: the
    master off the internet at most this long after its address moves."""
    assert upnp_service.LEASE_DURATION == 600 and upnp_service.RENEW_RATIO == 0.75


def test_the_mapping_names_the_address_toward_the_router_never_discoverys(moving, monkeypatch):
    """Two links on one network: discovery's lanaddr may be either link's
    (whichever the description's fetch left from); the mapping names the
    address the routing table picks toward the router, read at each request."""
    router = _routed(monkeypatch, Router(moving))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert router.table[8801][:2] == (WIRED, 8801) and router.asked == [(8801, WIRED, 600)]
    moving[0] = WIFI                                     # the table now answers the Wi-Fi
    igd = upnp_service.Igd(object(), "http://192.168.7.1:5000/ctl/IPConn")
    assert igd.router == GATEWAY and upnp_service.lan_address(igd) == WIFI


def test_a_control_url_that_names_the_router_by_name_is_followed_through_the_name(moving, monkeypatch):
    """B-476: the name resolved once at discovery, as miniupnpc resolves it
    for each request it sends — not discovery's lanaddr, which a move the
    system did not say left naming the address of before. A name that does
    not resolve leaves lanaddr standing in, as before."""
    asked = []

    def resolver(host, port, family=0, kind=0, *_a):
        asked.append((host, family))
        if host != "router.lan":
            raise socket.gaierror(-2, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (GATEWAY, 0))]
    monkeypatch.setattr(upnp_service.socket, "getaddrinfo", resolver)
    handle = type("Handle", (), {"lanaddr": WIRED})()
    named = upnp_service.Igd(handle, "http://router.lan:5000/ctl/IPConn")
    moving[0] = WIFI
    assert named.router == GATEWAY and upnp_service.lan_address(named) == WIFI
    unnamed = upnp_service.Igd(handle, "http://nowhere.lan:5000/ctl/IPConn")
    assert unnamed.router is None and upnp_service.lan_address(unnamed) == WIRED
    assert asked == [("router.lan", socket.AF_INET), ("nowhere.lan", socket.AF_INET)]     # IPv4, once each


def test_a_renewal_from_a_moved_address_follows_it_where_the_master_was_refused(moving, monkeypatch, caplog):
    """B-473's renewal, before any word of the move: from the Wi-Fi's
    address, for the cable's — the node now sees the router is spoken to
    from another address, and follows: on a router that names any client,
    its old mapping removed and 8801 mapped to the Wi-Fi at once."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    moving[0] = WIFI
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.renew_ports() is True
    assert router.table[8801][:2] == (WIFI, 8801) and router.removed == [8801]
    assert (8801, WIRED, 600) not in router.asked[1:]                   # never the cable's again
    assert all(ext == 8801 for ext, _, _ in router.asked)               # the declared port alone
    assert _errors(caplog) == []


def test_on_a_secure_router_the_declared_port_waits_for_the_old_lease_and_no_other(moving, monkeypatch, caplog):
    """The owner's router: neither the mapping nor its removal from the
    Wi-Fi's address. The master takes no other port; it asks for 8801 again
    at the instant the router names for the old lease's end."""
    clock = [1000.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    clock[0] += 100                                      # the cable pulled 100 s after a renewal
    moving[0] = WIFI
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.follow_address() is False
    assert router.table[8801][:2] == (WIRED, 8801) and router.removed == []      # the router kept it
    assert {ext for ext, _, _ in router.asked} == {8801}                         # never 8802
    assert upnp._retry_at == clock[0] + 500 + 1                                  # the router's word, and a second
    assert upnp._until_due() == 450                                              # the renewal comes first
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "held on the router for 192.168.7.40:8801, this node's address before it moved" \
        in warned[0] and "its lease ends in 500 s" in warned[0] and "not reachable at the port it declares" in warned[0]
    assert _errors(caplog) == []                         # its own old mapping: no neighbour's port

    clock[0] += 450                                      # the renewal: still held, 50 s left
    assert upnp.renew_ports() is False
    assert upnp._until_due() == 51                                               # the retry comes first now
    clock[0] += 51                                       # the keeper's retry
    assert upnp.renew_ports() is True
    assert router.table[8801][:2] == (WIFI, 8801) and upnp.get_external_port(8801) == 8801
    assert upnp._retry_at is None and upnp._left is None


def test_a_move_heard_before_the_router_answers_from_the_new_link_is_followed_at_the_next(moving, monkeypatch,
                                                                                         caplog):
    """A link just up may not hear the router's discovery yet: what the router
    still holds of this node's at the address it left is kept, so the next
    round — a renewal, or the next move — still knows that mapping for its
    own, never another device's."""
    clock = [0.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    moving[0] = WIFI
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: None)
    assert upnp.follow_address() is False and upnp.get_external_port(8801) is None
    _routed(monkeypatch, router)
    clock[0] = 450
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.renew_ports() is False
    assert "this node's address before it moved" in caplog.text and _errors(caplog) == []
    assert upnp._retry_at == 450 + 150 + 1
    clock[0] = 601
    assert upnp.renew_ports() is True and router.table[8801][:2] == (WIFI, 8801)


def test_a_node_that_declares_no_port_takes_the_next_at_once_on_a_secure_router(moving, monkeypatch):
    router = _routed(monkeypatch, Router(moving))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    moving[0] = WIFI
    assert upnp.follow_address() is True
    assert upnp.get_external_port(8801) == 8802 and router.table[8802][:2] == (WIFI, 8801)
    assert router.table[8801][:2] == (WIRED, 8801)       # its own old one, left to its lease


def test_the_cable_back_with_the_wifi_still_up_is_no_outage(moving, monkeypatch, caplog):
    """Two links on one network again: the mapping the router keeps names
    the Wi-Fi's address, which this machine still holds — it still leads
    here, said at info, and the port moves to the cable's at its lease's end."""
    clock = [0.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    moving[0] = WIFI
    upnp = UPnPService(ports=[8801], declared=lambda: 8801, leads_here=lambda ip, port: True)
    upnp.open_ports()
    moving[0] = WIRED
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        upnp.follow_address()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "it still leads here, through that address" in caplog.text
    clock[0] = 601
    upnp.renew_ports()
    assert router.table[8801][:2] == (WIRED, 8801)


def test_a_move_to_another_router_removes_nothing_there(moving, monkeypatch):
    """Another network may give another device the address this node left:
    only the router that held this node's mapping is asked to remove it."""
    home = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    cafe = Router(moving, secure=False)
    cafe.control_url = "http://192.168.7.1:49152/upnp/control/WANIPConn1"
    cafe.table[8801] = (WIRED, 8801, "a stranger's", None)
    _routed(monkeypatch, cafe)
    moving[0] = WIFI
    upnp.follow_address()
    assert cafe.removed == [] and cafe.table[8801][0] == WIRED
    assert upnp.get_external_port(8801) == 8802 and home.removed == []


def test_nothing_moved_for_the_router_is_a_renewal(moving, monkeypatch):
    router = _routed(monkeypatch, Router(moving))
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    assert upnp.follow_address() is True                 # a VPN's default route: the router's way unchanged
    assert router.asked == [(8801, WIRED, 600)] * 2 and router.removed == []


def test_a_router_that_maps_only_for_good_is_said_once_and_never_given_a_permanent_mapping(moving, monkeypatch,
                                                                                            caplog):
    """UPnP 725: a permanent mapping would outlive the node, and after a move
    lead to whoever holds the address it left — none is made. Said once at
    warning; the node announces no mapped port, so its verdict is the
    probe's at the port it names."""
    router = _routed(monkeypatch, Router(moving, permanent_only=True))
    for declared in (None, 8801):
        caplog.clear()
        upnp = UPnPService(ports=[8801], declared=lambda: declared)
        with caplog.at_level(logging.DEBUG, logger=upnp_service.logger.name):
            upnp.open_ports()
            upnp.renew_ports()
            moving[0] = WIFI
            upnp.follow_address()
        assert upnp.get_external_port(8801) is None and router.table == {}
        warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warned) == 1 and "UPnP error 725" in warned[0] and "maps none so" in warned[0]
        moving[0] = WIRED
    assert router.asked and all(lease == 600 for _, _, lease in router.asked)  # never a lease of 0
    assert {ext for ext, _, _ in router.asked} == {8801}                         # nor port after port


def test_the_keeper_follows_a_move_at_once_not_at_its_renewal(moving, monkeypatch):
    """The event, not the timer: the renewal is 450 s away, the following
    is heard within the test's few seconds, and told whatever its port."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()

    async def scene():
        followed, changed = asyncio.Queue(), []
        task = asyncio.create_task(upnp.keep_mapped(8801, changed.append, followed.put_nowait))
        await asyncio.sleep(0)
        moving[0] = WIFI
        assert upnp.address_moved() is True
        ext = await asyncio.wait_for(followed.get(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return ext, changed
    assert asyncio.run(scene()) == (8801, [])
    assert router.table[8801][:2] == (WIFI, 8801)
    assert upnp.address_moved() is False                 # no keeper now: the runtime asks the verdict itself


def test_the_keeper_retries_at_the_instant_the_router_named(moving, monkeypatch):
    """One retry, at the old lease's end as the router says it — not at the
    next renewal, and not a loop. The router's clock is the test's: its
    lease ends when the test says, however long the follow took."""
    router_clock = [0.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: router_clock[0]))
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    router.table[8801] = (WIRED, 8801, "Sautium (8801)", 1.0)            # a second left on the old lease
    moving[0] = WIFI

    async def scene():
        heard = asyncio.Queue()

        def followed(ext):
            router_clock[0] = 1.0                                           # the router's lease ends meanwhile
            heard.put_nowait(ext)
        task = asyncio.create_task(upnp.keep_mapped(8801, heard.put_nowait, followed))
        await asyncio.sleep(0)
        upnp.address_moved()
        assert await asyncio.wait_for(heard.get(), 10) is None              # followed: the port is held
        assert upnp._until_due() <= 2                                       # the retry, not the renewal (450 s)
        assert await asyncio.wait_for(heard.get(), 10) == 8801              # the retry, ~2 s on
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert router.table[8801][:2] == (WIFI, 8801)


def test_what_was_left_is_never_taken_for_this_nodes_after_a_lease(moving, monkeypatch, caplog):
    """Review round 1: away longer than a lease, the address this node left
    may be another device's, and its mapping there that device's — never
    removed, never waited for as this node's own."""
    clock = [0.0]
    router = _routed(monkeypatch, Router(moving, secure=False, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    moving[0] = None                                     # the cable out, no Wi-Fi yet
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: None)
    assert upnp.follow_address() is False and upnp._left is not None
    clock[0] = 7200                                      # hours on: another node has that address and port
    router.table[8801] = (WIRED, 8801, "another node's", None)
    _routed(monkeypatch, router)
    moving[0] = WIFI
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.follow_address() is False
    assert router.removed == [] and router.table[8801][0] == WIRED and upnp._retry_at is None
    assert "this node's address before it moved" not in caplog.text
    assert _errors(caplog)[0].startswith("UPnP: 8801, the port this node declares, is held")


def test_a_router_that_ignores_the_lease_asked_names_the_address_left_in_its_error(moving, monkeypatch, caplog):
    """B-476: a router that keeps a mapping past the lease asked (some
    IGDv1) still holds this node's own at the address it left, a lease on.
    It is never removed nor waited for — it may as well be another
    device's — and the error names that address as the one this node left,
    not as a stranger's."""
    clock = [0.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    router.table[8801] = (WIRED, 8801, "Sautium (8801)", None)          # asked for 600 s, kept for good
    moving[0] = WIFI
    upnp.follow_address()                                               # within the lease: its own, waited for
    clock[0] = 1800
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=upnp_service.logger.name):
        assert upnp.renew_ports() is False
    assert router.removed == [] and router.table[8801][0] == WIRED and upnp._retry_at is None
    errors = _errors(caplog)
    assert len(errors) == 1 and "held on the router for 192.168.7.40:8801, the address this node left 30 min " \
        "ago — past the lease it asked, so either kept by a router that ignores the lease or another device's now" \
        in errors[0]


def test_a_move_a_renewal_finds_is_told_as_a_move(moving, monkeypatch):
    """Review round 1: a move the system did not say (a VPN's default route,
    a word missed) is followed at the renewal and told as a heard one is —
    the re-announce and the verdict's probe — though its port stayed."""
    _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    moving[0] = WIFI                                     # nobody says so
    upnp._renew_at = 0.0                                 # the renewal is due

    async def scene():
        followed, changed = asyncio.Queue(), []
        task = asyncio.create_task(upnp.keep_mapped(8801, changed.append, followed.put_nowait))
        ext = await asyncio.wait_for(followed.get(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return ext, changed
    assert asyncio.run(scene()) == (8801, [])


def test_a_search_the_router_did_not_answer_after_a_heard_move_keeps_what_still_leads_here(moving, monkeypatch):
    """Review round 1: a move of the default route that leaves the way to
    the router as it was (a VPN), and a lost reply to the search: the
    mappings still lead here, renewed through the router as found before."""
    router = _routed(monkeypatch, Router(moving))
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: None)
    assert upnp.follow_address() is True
    assert upnp.get_external_port(8801) == 8801 and router.asked == [(8801, WIRED, 600)] * 2


def test_the_retry_is_one_and_then_the_renewals_ask(moving, monkeypatch):
    """Review round 1: a router that still holds the old mapping at the
    instant it named — and names another — gets no second retry: the
    renewals ask from then."""
    clock = [0.0]
    router = _routed(monkeypatch, Router(moving, clock=lambda: clock[0]))
    monkeypatch.setattr(upnp_service, "_now", lambda: clock[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    router.table[8801] = (WIRED, 8801, "Sautium (8801)", 5.0)
    moving[0] = WIFI
    upnp.follow_address()
    assert upnp._retry_at == 6.0
    router.table[8801] = (WIRED, 8801, "Sautium (8801)", 9.0)           # its clock is not ours: still held
    clock[0] = 6.0
    assert upnp.renew_ports() is False
    assert upnp._retry_at is None and upnp._until_due() == 450


@pytest.mark.parametrize("seen_by_the_open", [False, True])
def test_a_move_heard_before_the_keeper_runs_is_followed_by_its_first_round_where_it_must(moving, monkeypatch,
                                                                                          seen_by_the_open):
    """Review rounds 1 and 2, and B-474: a move heard before the keeper runs,
    whose runtime said it will (will_keep), is the keeper's alone to tell —
    the runtime tells nothing (address_moved True), where it used to tell it
    too, while the router still led to the address of before. The keeper's
    first round, at once, renews: it follows only where the mapping made
    before it still names the address of before, and tells the move either
    way, once — the runtime's open told the mapping it made, never the move
    (the DHT's keys again; review round 1 of NET-ADDR-2)."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.will_keep()                                     # the runtime keeps what it opens
    if seen_by_the_open:
        moving[0] = WIFI
    upnp.open_ports()                                    # the Docker node's, before its keeper
    moving[0] = WIFI
    assert upnp.address_moved() is True                  # the keeper's to tell, not the runtime's

    rounds = []

    async def scene():
        heard, back = [], asyncio.Event()
        real_round, real_due, waits = upnp._keep_round, upnp._until_due, []

        def counted(moved):
            rounds.append((moved, real_round(moved)))
            return rounds[-1][1]

        def due():
            waits.append(1)
            if len(waits) == 2:                          # the keeper back at its wait: the round told what it tells
                back.set()
            return real_due()
        upnp._keep_round, upnp._until_due = counted, due
        task = asyncio.create_task(upnp.keep_mapped(8801, lambda ext: heard.append(("external", ext)),
                                                    lambda ext: heard.append(("followed", ext))))
        await asyncio.wait_for(back.wait(), 10)          # its first round, at once
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return heard
    heard = asyncio.run(scene())
    assert router.table[8801][:2] == (WIFI, 8801)
    assert rounds == [(False, (True, not seen_by_the_open, True))]     # a renewal; it follows where it must
    assert heard == [("followed", 8801)]


# -- one move, told once (B-474) ---------------------------------------------------------

def _kept(upnp, scene, rounds_back: int, told: list = None):
    """Run the keeper until it is back at its wait after `rounds_back`
    rounds (its deadline read once more each time), with `scene(loop)` set
    going before its first wait; returns what it told: ("followed", port) or
    ("external", port), in order — into `told` where the scene writes there
    too."""
    told = [] if told is None else told

    async def run():
        loop = asyncio.get_running_loop()
        back, real_due, waits = asyncio.Event(), upnp._until_due, []

        def due():
            waits.append(1)
            if len(waits) == rounds_back + 1:
                back.set()
            return real_due()
        upnp._until_due = due
        scene(loop)
        task = asyncio.create_task(upnp.keep_mapped(8801, lambda ext: told.append(("external", ext)),
                                                    lambda ext: told.append(("followed", ext))))
        await asyncio.wait_for(back.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    return told


def test_a_move_a_renewal_found_and_heard_a_moment_later_is_told_once(moving, monkeypatch):
    """The first window: the cable pulled while a renewal runs, before it
    reads the address. The renewal finds the move, follows it and tells it;
    the system's word, queued meanwhile, wakes the keeper again — and its
    round, which finds the mapping where the renewal put it, tells nothing
    more: one re-announce and one probe for one move."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    upnp._renew_at = 0.0                                 # the renewal is due

    def scene(loop):
        real_round = upnp._keep_round

        def renewal_meets_the_move(moved):
            if not moved:
                moving[0] = WIFI                         # the cable out, the word on its way
                loop.call_soon_threadsafe(upnp.address_moved)
            return real_round(moved)
        upnp._keep_round = renewal_meets_the_move
    assert _kept(upnp, scene, rounds_back=2) == [("followed", 8801)]
    assert router.table[8801][:2] == (WIFI, 8801)


def test_a_vpns_default_route_is_told_once_though_the_routers_way_is_unchanged(moving, monkeypatch):
    """A VPN made the default route: the DHT and the master's probe now see
    this node come from the tunnel, so the move is told — re-announced and
    probed — though its mapping did not move. The word heard again with
    nothing moved tells nothing."""
    _routed(monkeypatch, Router(moving))
    source = ["192.168.7.40"]
    monkeypatch.setattr(upnp_service, "default_source", lambda: source[0])
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.will_keep()
    upnp.open_ports()

    def scene(loop):
        source[0] = "10.8.0.2"                           # the tunnel up, heard before the keeper runs
        assert upnp.address_moved() is True
        real_round = upnp._keep_round

        def heard_again(moved):
            held = real_round(moved)
            if not moved:
                loop.call_soon_threadsafe(upnp.address_moved)
            return held
        upnp._keep_round = heard_again
    assert _kept(upnp, scene, rounds_back=2) == [("followed", 8801)]


def test_a_runtime_that_keeps_nothing_tells_a_move_itself(moving, monkeypatch):
    """No keeper said, none running, or one ended: the move is the runtime's
    to tell, and nothing waits for a keeper's first round."""
    _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    assert upnp.address_moved() is False and upnp._check is False
    upnp.will_keep()
    upnp.route_lost()
    assert _kept(upnp, lambda loop: None, rounds_back=0) == []        # a keeper that ran, and ended
    assert upnp.address_moved() is False and upnp._check is False and upnp._owed == 0


def test_a_move_during_a_renewals_calls_is_the_words_round_to_tell(moving, monkeypatch):
    """The cable pulled while a renewal asks the router, after it read the
    address: the renewal renews at the address it read and tells nothing —
    where this node stands is what the round read, never a read after its
    calls, which told a move the router did not know yet (a probe while it
    still led to the cable's address). The word's round follows it and
    tells it, once."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.open_ports()
    upnp._renew_at = 0.0                                 # the renewal is due

    def scene(loop):
        real_add = router.addportmapping

        def add_meets_the_move(*args):
            done = real_add(*args)
            if moving[0] == WIRED:
                moving[0] = WIFI                         # the cable out as the router answers
                loop.call_soon_threadsafe(upnp.address_moved)
            return done
        router.addportmapping = add_meets_the_move
    assert _kept(upnp, scene, rounds_back=2) == [("followed", 8801)]
    assert router.table[8801][:2] == (WIFI, 8801)


@pytest.mark.parametrize("renewed_in_between", [False, True])
def test_a_route_back_at_the_address_of_before_is_told_once(moving, monkeypatch, renewed_in_between):
    """No route for a while, then the same address again (a router's
    reboot, a lid closed): nothing this node stands on moved, but the keys
    the DHT held may have lapsed meanwhile — the watch tells the route back
    as a move, and the keeper tells it, once, whether a renewal or the word
    meets it first."""
    router = _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.will_keep()
    upnp.open_ports()

    def scene(loop):
        real_due, real_round, said = upnp._until_due, upnp._keep_round, []

        def back_after_the_outage():
            upnp.route_lost()
            if renewed_in_between:
                upnp._renew_at = 0.0                     # a renewal meets the route back first
                upnp._wake.set()
            else:
                upnp.address_moved()

        def due():
            if not said:
                said.append(1)
                loop.call_soon(back_after_the_outage)
            return real_due()

        def the_word_once_more(moved):
            held = real_round(moved)
            if len(said) == 1:
                said.append(2)                           # the word after the renewal, or heard again
                loop.call_soon_threadsafe(upnp.address_moved)
            return held
        upnp._until_due, upnp._keep_round = due, the_word_once_more
    assert _kept(upnp, scene, rounds_back=2) == [("followed", 8801)]
    assert router.table[8801][:2] == (WIRED, 8801)


def test_a_route_lost_during_a_round_is_paid_by_the_round_after_it(moving, monkeypatch):
    """Review round 2: the route goes while a renewal asks the router, after
    it read the address — that round, which read a route, owes nothing of
    the outage, and tells nothing; the round of the route back tells it."""
    _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.will_keep()
    upnp.open_ports()
    upnp._renew_at = 0.0                                 # the renewal is due
    trace = []

    def scene(loop):
        real_round = upnp._keep_round

        def outage_during_the_renewal(moved):
            trace.append(("round", moved))
            held = real_round(moved)
            if not moved:
                loop.call_soon_threadsafe(upnp.route_lost)      # gone as the router answered,
                loop.call_soon_threadsafe(upnp.address_moved)   # and back at the same address
            return held
        upnp._keep_round = outage_during_the_renewal
    _kept(upnp, scene, rounds_back=2, told=trace)
    assert trace == [("round", False), ("round", True), ("followed", 8801)]


def test_a_round_with_no_route_tells_no_move(moving, monkeypatch):
    """A renewal while there is no route finds the router gone: its mapping
    lost is said as a port (the DHT's own port announced), never as a move —
    there is nothing to re-announce from or probe at. The route back is the
    move, told once."""
    _routed(monkeypatch, Router(moving, secure=False))
    upnp = UPnPService(ports=[8801])
    upnp.will_keep()
    upnp.open_ports()

    def scene(loop):
        real_due, said = upnp._until_due, []

        def due():
            if not said:
                said.append(1)

                def outage():
                    moving[0] = None                     # no route; the renewal falls due in it
                    upnp.route_lost()
                    upnp._renew_at = 0.0
                    upnp._wake.set()
                loop.call_soon(outage)
            elif len(said) == 1:
                said.append(2)

                def back():
                    moving[0] = WIRED
                    upnp.address_moved()
                loop.call_soon(back)
            return real_due()
        upnp._until_due = due
    assert _kept(upnp, scene, rounds_back=2) == [("external", None), ("followed", 8801)]


@pytest.mark.parametrize("router_first", [True, False])
def test_a_wan_address_the_isp_changed_is_read_at_the_renewal_and_told(moving, monkeypatch, router_first):
    """B-476: the ISP hands the router another external address, and no LAN
    address moves. A discovery alone read it before: the old one stayed
    named to the directory, and beside the one the DHT's peers now see, the
    verdict's local tell said "cgnat" wherever the probe had no answer (the
    master away) — announces held, relays taken, for the 6 h to the next
    check. Now the renewal reads it (a change told as a move: the verdict
    asked), and the DHT's peers seeing another address asks the verdict too
    (review round 1 of NET-ADDR-2). The two reads come minutes apart, in
    either order: a mismatch with the other side's address of before is
    that lag, never "cgnat", in between either (review round 2)."""
    from desktop.p2p import dht_service
    from desktop.p2p.chat_client import public_addresses, upnp_heuristic
    Ext = type("Ext", (), {})
    monkeypatch.setattr(dht_service, "lt", SimpleNamespace(external_ip_alert=Ext), raising=False)

    def seen(address):
        alert = Ext()
        alert.external_address = address
        return alert
    router = _routed(monkeypatch, Router(moving))
    wan = ["145.40.1.2"]
    router.externalipaddress = lambda: wan[0]
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    dht, asked = dht_service.DHTService(sharing_enabled=lambda: True), []
    dht.set_seen_elsewhere_listener(lambda: asked.append(upnp_heuristic(upnp, dht)))
    dht._handle_alert(seen("145.40.1.2"))
    assert asked == [] and upnp_heuristic(upnp, dht) is None       # a first sighting asks nothing
    upnp._renew_at = 0.0                                 # the renewal is due

    def scene(loop):
        wan[0] = "93.184.216.34"                         # the ISP's new address
        if not router_first:
            dht._handle_alert(seen("93.184.216.34"))     # the DHT's peers see it before the renewal reads it
    told = _kept(upnp, scene, rounds_back=1)
    assert told == [("followed", 8801)]                  # the verdict asked: the router's read of it
    if router_first:
        assert asked == [] and upnp_heuristic(upnp, dht) is None      # the DHT's old address: its lag
        dht._handle_alert(seen("93.184.216.34"))         # minutes later, the DHT's voters agree
    assert asked == [None]                               # the DHT's ask: the router's old read is its lag
    assert upnp.external_ip == "93.184.216.34"
    assert upnp_heuristic(upnp, dht) is None             # no "cgnat" with the probe unanswered, either way
    assert public_addresses(upnp, dht) == frozenset({"93.184.216.34"})


def test_a_nat_above_the_router_is_still_told_after_the_isps_change(moving, monkeypatch):
    """The lag rule names only the other side's address of before: a router
    whose WAN is a public address, with the DHT's peers seeing another one
    that neither side ever said, is a NAT above it — "cgnat" as before."""
    from desktop.p2p.chat_client import upnp_heuristic
    router = _routed(monkeypatch, Router(moving))
    wan = ["145.40.1.2"]
    router.externalipaddress = lambda: wan[0]
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    wan[0] = "93.184.216.34"
    assert upnp.renew_ports() and upnp.external_ip_before == "145.40.1.2"
    dht = SimpleNamespace(observed_external_ip="203.0.113.77", observed_before="198.51.100.20")
    assert upnp_heuristic(upnp, dht) == ("cgnat", "router WAN 93.184.216.34 != observed 203.0.113.77")


def test_a_router_whose_wan_is_down_leaves_the_address_it_said(moving, monkeypatch):
    router = _routed(monkeypatch, Router(moving))
    wan = ["145.40.1.2"]
    router.externalipaddress = lambda: wan[0]
    upnp = UPnPService(ports=[8801], declared=lambda: 8801)
    upnp.open_ports()
    for down in ("0.0.0.0", "", None):
        wan[0] = down
        assert upnp.renew_ports() is True and upnp.external_ip == "145.40.1.2"


# -- the portmap CLI's --keep (B-475) ------------------------------------------------------

class _Fed:
    """The system's word, spoken by the test (AddressWatch's feed)."""
    news = None

    def open(self, loop, news):
        self.news = news

    def close(self):
        pass


@pytest.mark.parametrize("proto", ["TCP", "UDP"])
def test_portmap_keep_follows_this_machines_address_with_the_nodes_lease(moving, monkeypatch, proto):
    """`map --keep`, the way a bridge-networked Docker node's peer port is
    mapped from its host: the node's own keeper holds the mapping — the
    lease, never one for good, a TCP one only while the port answers as the
    peer surface, asked before each map — and follows this machine's
    address when the system says it moved: the mapping to the address it
    left removed where the router lets it, the same external port asked for
    at the new one, in the protocol asked. Before, it re-asserted the
    address of its start and, after a move, exited "lost the mapping"."""
    from desktop.p2p.lan_address import AddressWatch
    router = _routed(monkeypatch, Router(moving, secure=False))
    events, real_add = [], router.addportmapping

    def add(external, protocol, host, *rest):
        events.append(("add", host))
        return real_add(external, protocol, host, *rest)
    router.addportmapping = add
    monkeypatch.setattr(portmap, "answers_as_peer_surface", lambda port: events.append("gate") or True)
    feed, source = _Fed(), [WIRED]
    monkeypatch.setattr(portmap, "AddressWatch", lambda moved: AddressWatch(moved, feed=feed, source=lambda: source[0]))
    assert portmap.add_mapping(router, 8801, 8801, proto, portmap.LEASE_DURATION, "")    # the map before --keep
    events.clear()

    async def scene():
        back = asyncio.Event()

        class Watched(UPnPService):
            def _until_due(self):
                back.set()                               # the keeper at its wait: its round done
                return super()._until_due()
        monkeypatch.setattr(portmap, "UPnPService", Watched)
        task = asyncio.create_task(portmap._keep(router, 8801, 8801, proto, ""))
        await asyncio.wait_for(back.wait(), 10)          # opened, and the watch listening
        back.clear()
        moving[0] = source[0] = WIFI                     # the cable out, Wi-Fi on the same network
        feed.news()
        await asyncio.wait_for(back.wait(), 10)          # the move followed
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    gate = ["gate"] if proto == "TCP" else []
    assert events == [*gate, ("add", WIRED), *gate, ("add", WIFI)]
    assert router.removed == [8801]                      # its mapping to the address left
    assert router.table[8801][:2] == (WIFI, 8801)
    assert {ext for ext, _, _ in router.asked} == {8801} and {lease for _, _, lease in router.asked} == {600}
    assert set(router.protocols) == {proto}
