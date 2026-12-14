"""Address canonicalization/formatting — the IPv6-Ф0 invariants: one
spelling per address in every pseudonym, unambiguous host:port text."""

from desktop.p2p import contact_log, mb_slice_queries
from desktop.p2p.addrs import canon_host, fmt_addr, fmt_host, host_port, is_internet_vantage, is_ipv6


def test_canonical_spelling_is_unique_per_address():
    forms = ["2a00:0DB8::1", "2a00:db8:0:0:0:0:0:1", "[2a00:db8::1]", "2a00:db8::1%eth0"]
    assert {canon_host(f) for f in forms} == {"2a00:db8::1"}
    assert canon_host("203.0.113.7") == "203.0.113.7"
    assert canon_host("Example.COM") == "example.com"
    assert canon_host("") == "" and canon_host(None) == ""


def test_fmt_addr_is_unambiguous_for_both_families():
    assert fmt_addr("203.0.113.7", 8801) == "203.0.113.7:8801"
    assert fmt_addr("2a00:0DB8::1", 8801) == "[2a00:db8::1]:8801"
    assert fmt_addr("[2a00:db8::1]", "8801") == "[2a00:db8::1]:8801"
    assert fmt_host("example.com") == "example.com"
    assert is_ipv6("2a00:db8::1") and not is_ipv6("203.0.113.7") and not is_ipv6("host")


def test_internet_vantage_is_a_globally_routable_source():
    for src in ["8.8.8.8", "1.1.1.1", "2a00:1450:4001::1",
                "[2a00:1450:4001::1]", "::ffff:8.8.8.8"]:
        assert is_internet_vantage(src), src
    # Loopback, RFC 1918, the Docker bridge, link-local, carrier NAT, v6
    # ULA/link-local, names and junk: a request from there proves nothing
    # about reachability from the internet.
    for src in ["127.0.0.1", "192.168.1.10", "10.0.0.1", "172.17.0.1",
                "169.254.1.1", "100.64.3.4", "::1", "fe80::1%eth0", "fd00::1",
                "host.docker.internal", "", None]:
        assert not is_internet_vantage(src), src


def test_a_host_header_names_the_port_its_client_dialled_or_none():
    """The passive tell's port (B-441): the one a request's Host names, for
    both families; None where it names none or garbles it — never a guess."""
    assert host_port("203.0.113.7:8801") == 8801
    assert host_port("[2a00:db8::1]:8801") == 8801
    assert host_port(" peer.example:443 ") == 443
    for host in ["203.0.113.7", "[2a00:db8::1]", "2a00:db8::1", "peer", "peer:", "peer:0",
                 "peer:65536", "peer:123456", "peer:-1", "peer:8801x", "peer:\u00b2",
                 "peer:\u0668\u0668", "[x]:1]:2", "[2a00:db8::1]8801", "", None]:
        assert host_port(host) is None, host


def test_pseudonym_formulas_agree_across_v6_spellings():
    a = mb_slice_queries.addr_uuid("2a00:0DB8::1")
    assert a == mb_slice_queries.addr_uuid("2a00:db8:0:0:0:0:0:1")
    assert a == mb_slice_queries.addr_uuid("https://[2a00:db8::1]:8801/api/x")
    assert a != mb_slice_queries.addr_uuid("2a00:db8::2")
    addr1, sub1 = contact_log.addr_ids("2a00:0DB8::1")
    addr2, sub2 = contact_log.addr_ids("[2a00:db8:0:0:0:0:0:1]")
    assert addr1 == addr2 == a and sub1 == sub2
    # the /48 axis groups the household, splits strangers
    _, sub_same48 = contact_log.addr_ids("2a00:db8:0:beef::7")
    _, sub_other = contact_log.addr_ids("2a00:db9::1")
    assert sub1 == sub_same48 and sub1 != sub_other
    # v4 behaviour unchanged
    assert mb_slice_queries.addr_uuid("203.0.113.7") == mb_slice_queries.addr_uuid("HTTPS://203.0.113.7:8801/x")
