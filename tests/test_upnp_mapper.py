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
import socket
import ssl
import sys
import threading
from pathlib import Path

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
    """Review round 1: the mapping is asked again at every renewal (45 min)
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

