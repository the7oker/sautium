"""The Web UI port's answers to who is no page of its own (DOORS-1): a person
who opened it by a name the node does not know reads what to do, every answer
says that only this origin's pages may load it, and what is no signature is
refused as one. The media proxy, the event listener and the peers' port are
apps of their own, which another origin loads from by design."""

import re
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from starlette.testclient import TestClient  # noqa: E402

import media_urls  # noqa: E402

CORP = "cross-origin-resource-policy"


@pytest.fixture(scope="module")
def node():
    """The backend's own app without its lifespan (tests/test_csp.py)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(BACKEND)              # main mounts static/ relative to its directory
        import main
        yield TestClient(main.app, base_url="http://localhost")


@pytest.fixture
def place(monkeypatch):
    """Make the node one of a kind: a launcher's, or a Docker node of a
    compose file, told `addresses` in SAUTIUM_HOST_IPS."""
    import claude_code_runner
    import host_channel
    import other_address
    from config import settings

    def of(docker=True, host_network=False, agent=False, machine="x86_64", addresses=()):
        monkeypatch.setattr(claude_code_runner, "IN_DOCKER", docker)
        monkeypatch.setattr(settings, "sautium_host_network", host_network)
        monkeypatch.setattr(host_channel, "available", lambda: agent)
        monkeypatch.setattr(other_address.platform, "machine", lambda: machine)
        monkeypatch.setattr(other_address, "_own_addresses", lambda: list(addresses))
    return of


def _read(node, host):
    """The page's sentences, as a person reads them."""
    r = node.get("/", headers={"Host": host})
    assert r.status_code == 421 and r.headers["content-type"].startswith("text/html")
    return [re.sub(r"<[^>]+>", "", p).replace("\n", " ") for p in re.findall(r"<(?:h1|p)>(.*?)</(?:h1|p)>", r.text, re.S)]


OPENING = ["Open Sautium by its own address",
           "Sautium does not know the name or address you used. It answers only to its own, so that "
           "no other website can reach it through your browser."]


def test_a_person_who_opened_the_node_by_another_name_reads_what_to_do(node, place):
    """By what the node is and by what the browser came by: the setting of an
    address is not a name's, and a launcher's node has neither."""
    place(docker=False)
    assert _read(node, "my-pc.local:18000") == [*OPENING, (
        "The Sautium window on the computer it runs on shows its address. It looks like http://192.168.1.20:18000")]
    pairs = ("On the computer Sautium runs on, run docker exec sautium-backend python -m pairing: it shows the "
             "address. It looks like http://192.168.1.20:8800")
    again = "docker compose up -d, with the same -f file if you started it with one."
    place(addresses=["192.168.1.10"])
    assert _read(node, "my-pc.local:8800") == [
        *OPENING, pairs, f"To use this name, add it to SAUTIUM_ALLOWED_HOSTS in the node\u2019s .env file, then run {again}"]
    assert _read(node, "192.168.1.77:8800") == [
        *OPENING, pairs, f"To use this address, add it to SAUTIUM_HOST_IPS in the node\u2019s .env file, then run {again}"]
    assert _read(node, "100.101.102.103:8800")[-1].startswith("To use this address, add it to SAUTIUM_HOST_IPS")
    # a public address is no way to this port
    assert _read(node, "203.0.113.5:8800") == [*OPENING, pairs]
    # told of no address, the container has none to show
    place()
    assert _read(node, "192.168.1.10") == [
        *OPENING, f"To use this address, add it to SAUTIUM_HOST_IPS in the node\u2019s .env file, then run {again}"]


@pytest.mark.parametrize("kind, command", [
    (dict(machine="aarch64"), "docker compose -f docker-compose.mac.yml up -d"),
    (dict(host_network=True), "docker compose -f docker-compose.pi.yml up -d"),
    (dict(host_network=True, agent=True, machine="aarch64"), "docker compose up -d"),
])
def test_the_command_is_the_one_of_the_node_s_compose_file(node, place, kind, command):
    place(**kind)
    said = _read(node, "my-pc.local:8800")
    assert said[-1].endswith(f"then run {command}")
    if kind.get("host_network"):
        assert said[2].startswith("On the computer Sautium runs on, run ./sautium pair in the folder Sautium was "
                                  "installed in: it shows the address.")


def test_the_page_says_nothing_of_the_request_but_its_port_and_loads_nothing(node, place):
    place(addresses=["192.168.1.10"])
    r = node.get("/", headers={"Host": "my-pc.local:8800"})
    assert "my-pc" not in r.text and "192.168.1.10" not in r.text and "__SAUTIUM_BUILD" not in r.text
    assert r.headers["content-security-policy"].startswith("default-src 'none'; style-src 'unsafe-inline';")
    assert "<script" not in r.text and r.headers["cache-control"] == "no-store"
    odd = node.get("/", headers={"Host": "<b>my-pc</b>:18000"})
    assert odd.status_code == 421 and "my-pc" not in odd.text and "192.168.1.20:8800" in odd.text
    assert "SAUTIUM_" not in odd.text           # no name of any form came: there is none to add


def test_the_refusal_stays_what_it_was_for_everything_else(node):
    for method, path in (("GET", "/api/auth/status"), ("GET", "/static/app-shell.js"), ("POST", "/"),
                         ("GET", "/health"), ("GET", "/api/covers/00000000-0000-0000-0000-000000000000")):
        r = node.request(method, path, headers={"Host": "rebound.example"})
        assert (r.status_code, r.json()) == (421, {"detail": "unrecognised Host"}), path


def test_every_answer_of_the_port_is_for_its_own_pages(node):
    answers = {
        "the shell": node.get("/"),
        "a script": node.get("/static/app-shell.js"),
        "a cover's 404": node.get("/api/covers/caa/no-uuid-of-36-characters-but-as-long"),
        "a media URL's refusal": node.get("/api/player/media/file/7?exp=1&sig=00"),
        "an unsigned call": node.get("/api/stats"),
        "a missing route": node.get("/favicon.ico"),
        "another Host": node.get("/", headers={"Host": "rebound.example"}),
    }
    assert {what: r.headers.get_list(CORP) for what, r in answers.items()} == dict.fromkeys(answers, ["same-origin"])


def test_the_ports_other_origins_load_from_do_not_say_so():
    """A renderer, an HQPlayer and a peer read from the media proxy, the event
    listener and the peers' port: none of them passes the Web UI's door."""
    import auth_hmac
    door = "HMACAuthMiddleware"
    for path in ("p2p_app.py", "streaming/proxy.py", "playback/dlna_backend.py"):
        source = (BACKEND / path).read_text(encoding="utf-8")
        assert door not in source and "same-origin" not in source.lower(), path
    assert hasattr(auth_hmac, door)


def test_a_signature_that_is_no_text_of_ours_is_refused_not_raised(node, monkeypatch):
    monkeypatch.setattr(media_urls, "secret", lambda: b"a key of the test's own")
    url = media_urls.signed_media_url("file", "7")
    exp, sig = url.split("exp=")[1].split("&sig=")
    assert media_urls.verify("file", "7", exp, sig)
    for wrong in ("\u043f\u0456\u0434\u043f\u0438\u0441", "\ufffd", sig + "\u00e9", sig[:-1]):
        assert media_urls.verify("file", "7", exp, wrong) is False
    r = node.get("/api/player/media/file/7", params={"exp": exp, "sig": "\u00e9" * 64})
    assert 400 <= r.status_code < 500
