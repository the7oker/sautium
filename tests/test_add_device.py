""""Add a device" and the first-run form's conveniences (PI-NODE-2B §4.2,
§5.6, Q20).

- The node's own addresses as links: a private address is "in this network";
  100.64.0.0/10 is a tailnet's only on an interface named tailscale* (it is
  also a phone tether's); a bridged container offers the addresses its
  compose file was told, never its bridge. The link is on the port the page
  itself reached the node on. Its QR code is a square of modules, and the
  route is a signed one.
- auth.js's own functions under Node: `#setup=` fills the form's code and
  leaves the address bar at once, other fragments kept; the setup code is
  grouped as it is typed, and a pasted line is left as it is.
- app-shell.js's `qrSvg`: one square a dark module, on white, with a quiet
  zone.
"""

import json
import shutil
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

NODE = shutil.which("node")


def _iface(*addresses):
    return [types.SimpleNamespace(family=socket.AF_INET, address=a) for a in addresses] + [
        types.SimpleNamespace(family=socket.AF_INET6, address="fe80::1")]


@pytest.fixture
def links(monkeypatch):
    pytest.importorskip("psutil")
    pytest.importorskip("qrcode")
    module = pytest.importorskip("device_links")
    import claude_code_runner
    import psutil
    from config import settings
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {
        "lo": _iface("127.0.0.1"), "eth0": _iface("192.0.2.10", "10.1.2.3", "169.254.7.7"),
        "tailscale0": _iface("100.64.0.10"), "usb0": _iface("100.80.0.2"),      # a phone's tether
        "wwan0": _iface("203.0.113.9"),                                          # a public address
        # Docker's own bridges on a host-networked node: this machine's, no door from another device
        "docker0": _iface("172.17.0.1"), "br-0a1b2c3d4e5f": _iface("172.18.0.1"), "veth9f3a": _iface("172.19.0.2")})
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    monkeypatch.setattr(settings, "sautium_host_network", True)
    return module


def test_a_nodes_links_are_its_own_addresses_named_for_what_they_are(links):
    found = links.links(8800)
    assert [(l["url"], l["kind"]) for l in found] == [
        ("http://10.1.2.3:8800/", "lan"), ("http://100.64.0.10:8800/", "tailnet")]
    # 192.0.2.0/24 is documentation space, not a private address: no link — as
    # for the tether's CGNAT address, the public one and loopback
    for link in found:
        size = len(link["qr"])
        assert size >= 21 and all(len(row) == size and set(row) <= {"0", "1"} for row in link["qr"])


def test_a_bridged_container_offers_the_addresses_it_was_told_never_its_bridge(links, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "sautium_host_network", False)
    monkeypatch.setenv("SAUTIUM_HOST_IPS", "192.168.7.20, my-host.example, 100.64.0.10, 127.0.0.1")
    assert [l["url"] for l in links.links(8800)] == ["http://192.168.7.20:8800/"]
    monkeypatch.delenv("SAUTIUM_HOST_IPS")
    assert links.links(8800) == []


def _device_links(port, pair=""):
    import asyncio

    from routers import auth
    request = types.SimpleNamespace(url=types.SimpleNamespace(port=port))
    return asyncio.run(auth.device_links(request, opened=(auth.DeviceLinksRequest(pair=pair),
                                                          lambda answer: answer)))


def test_the_links_route_is_signed_and_uses_the_port_the_page_came_by(links, monkeypatch):
    import auth_hmac
    assert "/api/auth/device-links" not in auth_hmac.WHITELIST_EXACT
    assert not any("/api/auth/device-links".startswith(p) for p in auth_hmac.WHITELIST_PREFIX)
    answer = _device_links(18800)
    assert [l["url"] for l in answer["links"]][0] == "http://10.1.2.3:18800/"
    assert answer["pair_seconds"] == 0


def test_a_code_that_pairs_rides_the_links_and_no_other_does(links, monkeypatch):
    """B-204: a node with no password has no password to sign in with. A page
    opened from its host holds the host's pairing code; while that code still
    pairs, every link carries it (`#pair=`, as the host's own QR), and its QR
    with it; a code that does not pair, or none, gives the plain address and
    records no refusal (it is read, not redeemed). Nothing is minted."""
    import device_auth
    monkeypatch.setattr(device_auth, "_pin", None)
    monkeypatch.setattr(device_auth, "_pin_prev", None)
    refused = []
    monkeypatch.setattr(device_auth, "pin_refused", lambda: refused.append(1))
    monkeypatch.setattr(device_auth, "_remember_minted", lambda digest: None)    # no database here
    code = device_auth.issue_pin()
    answer = _device_links(8800, code.lower())
    assert [l["url"] for l in answer["links"]] == [f"http://10.1.2.3:8800/#pair={code}",
                                                  f"http://100.64.0.10:8800/#pair={code}"]
    assert 0 < answer["pair_seconds"] <= device_auth.PIN_TTL_SECONDS
    assert answer["links"][0]["qr"] != _device_links(8800)["links"][0]["qr"]
    stale = _device_links(8800, "AAAA-BBBB-CCCC")
    assert stale["pair_seconds"] == 0 and all("#" not in l["url"] for l in stale["links"])
    assert refused == [] and device_auth.pin_state()["code"] == code


# -- the page's own functions ----------------------------------------------------------------

def _function(source: str, head: str) -> str:
    start = source.index(f"\n  function {head} {{\n") + 1
    return source[start:source.index("\n  }\n", start) + len("\n  }")]


AUTH = (BACKEND / "static" / "auth.js").read_text(encoding="utf-8")
SHELL = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")

DRIVER = r"""
'use strict';
const replaced = [];
let location = { hash: '', pathname: '/', search: '' };
const history = { replaceState(_s, _t, url) { replaced.push(url); location.hash = url.includes('#') ? url.slice(url.indexOf('#')) : ''; } };
%(fns)s
const out = { setup: [], typed: {} };
for (const hash of %(hashes)s) {
  location = { hash, pathname: '/', search: '?x=1' };
  replaced.length = 0;
  out.setup.push([takeFragmentSetup(), replaced.slice()]);
}
for (const typed of %(typed)s) {
  const field = { value: '', listeners: {}, addEventListener(name, fn) { this.listeners[name] = fn; } };
  groupSetupCode(field);
  field.value = typed;
  field.listeners.input();
  out.typed[typed] = field.value;
}
groupSetupCode(null);                                 // a form with no such field
const prefilled = { value: 'ubb4uj65', addEventListener() {} };
groupSetupCode(prefilled);                            // the code the address carried
out.prefilled = prefilled.value;
out.svg = qrSvg(['101', '010', '111']);
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_the_setup_code_comes_from_the_address_and_is_grouped_as_typed():
    fns = "\n".join([_function(AUTH, "takeFragmentSetup()"), _function(AUTH, "groupSetupCode(field)"),
                     _function(SHELL, "qrSvg(rows)")])
    hashes = ["#setup=D889-VPL4", "#more/library&setup=d889vpl4", "#pair=ABCD-EFGH", "", "#setup="]
    typed = ["ubb4", "ubb4u", "UBB4UJ65", "ubb4 uj65", "ubb4-uj65",
             "backend-1 | WARNING The setup code to create it is UBB4-UJ65 (also in …)"]
    driver = DRIVER % {"fns": fns, "hashes": json.dumps(hashes), "typed": json.dumps(typed)}
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["setup"] == [
        ["D889-VPL4", ["/?x=1"]],                     # taken, and gone from the address bar
        ["d889vpl4", ["/?x=1#more/library"]],         # the screen's own fragment stays
        ["", []], ["", []], ["", []]]                 # a pairing code is not a setup code
    assert out["typed"] == {
        "ubb4": "UBB4", "ubb4u": "UBB4-U", "UBB4UJ65": "UBB4-UJ65", "ubb4 uj65": "UBB4-UJ65",
        "ubb4-uj65": "UBB4-UJ65",
        "backend-1 | WARNING The setup code to create it is UBB4-UJ65 (also in …)":
            "backend-1 | WARNING The setup code to create it is UBB4-UJ65 (also in …)"}
    assert out["prefilled"] == "UBB4-UJ65"
    svg = out["svg"]
    assert svg.count("h1v1h-1z") == 6 and 'viewBox="0 0 11 11"' in svg     # 3 modules + a quiet zone of 4
    assert 'fill="#fff"' in svg and "M4 4h1v1h-1z" in svg and "<image" not in svg


def test_the_first_run_form_offers_the_email_and_hands_it_to_the_account():
    """The email is optional, validated before anything is made, and sent
    with the account: it is kept there until the key is made (SEC-S5), and
    its code goes from Profile then — no grant rides to the next page."""
    assert 'input("auth-email", "email", "email (optional)", "", true)' in AUTH
    # its sentence the node's (desktop/setup_words): on a node that never
    # computes its identity, the way to one — a warning, in sight
    assert "const [email, emailMore] = (emailRoad ? w.email_road : w.email) || [\"\", \"\"];" in AUTH
    assert 'said(say(email, emailMore, { warn: emailRoad, about: "the email" }))' in AUTH
    assert AUTH.index("That email does not look right") < AUTH.index(
        "let res = await window.Sautium.auth.createAccount(...given, keep, email);")
    assert "rememberEmail" not in AUTH and "EMAIL_GRANT_KEY" not in AUTH
    assert "takeFirstRunEmailGrant" not in SHELL


# -- the sheet, on a page (tests/dom_page.js) -------------------------------------------------

def _between(src: str, start: str, end: str) -> str:
    at = src.index(start)
    return src[at:src.index(end, at)]


SHEET_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };

// One page: the sheet's code as written, beside stand-ins for what it asks —
// the account's status, the node's links, a sign-in link's making, the
// clipboard and the revoke route; what it toasts and sends is kept
function page({ status, links, made, copies = true, revoked = true }) {
  const win = new Window();
  const document = win.document;
  const toasts = [], acts = [], copied = [], posted = [];
  let named = 0;
  win.Sautium = {
    say: (text, more) => `${text}${more ? ` [${more}]` : ''}`,
    consoleCommand: () => ({ line: './sautium pair', where: 'in the folder', said: './sautium pair in the folder' }),
    PAIR_IN_CONTAINER: 'docker exec sautium-backend python -m pairing',
    auth: {
      status: async () => status,
      deviceLinks: async () => links,
      signInLink: async (act) => { acts.push(act); return made; },
    },
  };
  const ctx = {
    window: win, document, console, setImmediate,
    escapeHtml: s => String(s).replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`),
    escapeProfileHtml: s => String(s).replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`),
    PROFILE_ICONS: { close: '×' },
    notices: { toast: (t) => toasts.push(t), ownChange: () => `act-${++named}` },
    copyText: async (text) => { copied.push(text); return copies; },
    navigate: () => {},
    fetch: async (url, init) => {
      posted.push([url, init.method, init.body]);
      return { ok: true, json: async () => (revoked === true ? { revoked } : { revoked: false, why: revoked }) };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + '\nthis.open = openDeviceLinksSheet; this.revoke = revokeSignInLink;', ctx);
  const sheet = () => document.querySelector('[data-device-sheet]');
  const view = () => {
    const el = sheet();
    return {
      copies: el.querySelectorAll('[data-copy-text]').map(b => b.getAttribute('data-copy-text')),
      urls: el.querySelectorAll('.mono').map(e => e.textContent),
      qrs: el.querySelectorAll('svg').length,
      make: el.querySelectorAll('[data-make-link]').map(b => b.getAttribute('class')),
      text: el.textContent.replace(/\s+/g, ' ').trim(),
    };
  };
  return { win, ctx, toasts, acts, copied, posted, sheet, view };
}

const LAN = (pair) => ({ url: `http://192.168.7.20:8800/${pair ? `#pair=${pair}` : ''}`, kind: 'lan', qr: ['101', '010', '111'] });
const NET = (pair) => ({ url: `http://100.64.0.10:8800/${pair ? `#pair=${pair}` : ''}`, kind: 'tailnet', qr: ['11', '01'] });
const CODE = 'ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345';
const MADE = { ok: true, data: { links: [LAN(CODE), NET(CODE)], pair_seconds: 300 } };
const out = {};
(async () => {
  // a node with a password: the addresses alone, each with its Copy, and a sign-in link offered beside them
  let p = page({ status: { password_login: true }, links: { ok: true, data: { links: [LAN(), NET()], pair_seconds: 0 } },
                 made: MADE });
  p.ctx.open();
  await settle();
  out.password = p.view();
  p.sheet().querySelector('[data-copy-text]').click();
  await settle();
  p.sheet().querySelector('[data-make-link]').click();
  p.sheet().querySelector('[data-make-link]').click();          // a double tap: one link
  await settle();
  out.passwordMade = { ...p.view(), acts: p.acts, copied: p.copied, toasts: p.toasts.map(t => [t.kind, t.title]) };

  // no password, a page opened from the host with its code: the host's links, each with its Copy, nothing made
  p = page({ status: { password_login: false }, links: { ok: true, data: { links: [LAN(CODE), NET(CODE)], pair_seconds: 240 } },
             made: MADE, copies: false });
  p.ctx.open();
  await settle();
  out.hostPage = p.view();
  p.sheet().querySelectorAll('[data-copy-text]')[1].click();
  await settle();
  out.hostPageCopy = { copied: p.copied, toasts: p.toasts.map(t => [t.kind, t.title]) };

  // no password and no host's code here (a paired phone): a sign-in link offered, the host's way beside it
  p = page({ status: { password_login: false, launcher: true },
             links: { ok: true, data: { links: [LAN(), NET()], pair_seconds: 0 } }, made: MADE });
  p.ctx.open();
  await settle();
  out.phone = p.view();
  p.sheet().querySelector('[data-make-link]').click();
  await settle();
  out.phoneMade = { ...p.view(), acts: p.acts };

  // the node refuses: said, and the sheet stays as it was
  p = page({ status: { password_login: false, launcher: true },
             links: { ok: true, data: { links: [LAN()], pair_seconds: 0 } },
             made: { ok: false, status: 0, error: 'The node answering is not the one this browser signed in to — reload the page.' } });
  p.ctx.open();
  await settle();
  p.sheet().querySelector('[data-make-link]').click();
  await settle();
  out.refused = { ...p.view(), toasts: p.toasts.map(t => [t.kind, t.title, t.text]) };

  // no address of its own: nothing to carry a link, the host's way alone
  p = page({ status: { password_login: false, launcher: true }, links: { ok: true, data: { links: [], pair_seconds: 0 } },
             made: MADE });
  p.ctx.open();
  await settle();
  out.noAddress = p.view();

  // the report's Revoke: the link it names, and how one had ended
  for (const revoked of [true, 'used', 'expired', 'replaced', 'ended']) {
    p = page({ status: {}, links: {}, made: MADE, revoked });
    await p.ctx.revoke('a1b2c3d4e5f60718');
    out[`revoke_${revoked}`] = { posted: p.posted,
                                 toasts: p.toasts.map(t => [t.kind, t.title, t.text, t.action && t.action.label]) };
  }
  console.log(JSON.stringify(out));
})();
"""


def _sheet_code() -> str:
    return "\n".join([
        _between(SHELL, "  async function onceInFlight(el, fn) {", "\n  /* Per-key write chain"),
        _between(SHELL, "  function copyButtonHtml(attr, label) {", "\n  // The demo channel's runtime"),
        _between(SHELL, "  function readAsShown(el) {", "\n  /* ---------- Notices: toasts"),
        _between(SHELL, "  /* Profile's \"Add a device\"", "\n  /* The host's diagnostics"),
    ])


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_add_a_device_offers_a_copy_per_link_and_makes_a_sign_in_link_where_one_is_needed():
    """B-424, on a page that runs the sheet as written: every link drawn has
    its Copy, the page's one copy handler, said by a toast whether it copied
    or not; a node with a password draws its addresses alone and offers a
    sign-in link beside them; the host's page of a node with no password
    draws the host's code and makes nothing; any other page of such a node
    offers the link first and the host's way after it. Making one asks once
    for a double tap, names the act its report brings back, and draws the
    node's links carrying the code; a refusal is a toast. The report's
    Revoke posts to the node and says what it found."""
    proc = subprocess.run([NODE, "-e", SHEET_DRIVER, str(REPO / "tests" / "dom_page.js")],
                          input=json.dumps({"code": _sheet_code()}), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    code = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345"
    plain = ["http://192.168.7.20:8800/", "http://100.64.0.10:8800/"]
    coded = [f"{u}#pair={code}" for u in plain]

    password = out["password"]
    assert password["copies"] == plain and password["urls"] == plain and password["qrs"] == 2
    assert password["make"] == ["profile-btn secondary"]
    assert "sign in with your nickname and password" in password["text"]
    assert "Or sign it in without typing the password: a sign-in link." in password["text"]
    assert "A paired device can do everything you can here." in password["text"]

    made = out["passwordMade"]
    assert made["acts"] == ["act-1"]                          # a double tap: one link
    assert made["copies"] == coded and made["urls"] == coded and made["make"] == []
    assert "copy the link and open it there" in made["text"] and "at most 5 more minutes" in made["text"]
    assert "Making another ends this one." in made["text"]
    assert "A paired device can do everything you can here." in made["text"]
    assert made["copied"] == [plain[0]] and made["toasts"] == [["info", "Copied"]]

    host = out["hostPage"]
    assert host["copies"] == coded and host["make"] == [] and "at most 4 more minutes" in host["text"]
    assert out["hostPageCopy"] == {"copied": [coded[1]], "toasts": [["error", "Could not copy"]]}

    phone = out["phone"]
    assert phone["copies"] == [] and phone["qrs"] == 0 and phone["make"] == ["profile-btn primary"]
    first = "This node has no password: make a sign-in link for the other device."
    host_way = "Or sign it in with a pairing code from the computer that runs Sautium"
    assert phone["text"].index(first) < phone["text"].index("Make a sign-in link") < phone["text"].index(host_way)
    assert "A paired device can do everything you can here." in phone["text"]
    assert out["phoneMade"]["copies"] == coded and out["phoneMade"]["acts"] == ["act-1"]

    refused = out["refused"]
    assert refused["make"] == ["profile-btn primary"] and refused["copies"] == []
    assert refused["toasts"] == [["error", "No sign-in link was made",
                                  "The node answering is not the one this browser signed in to — reload the page."]]

    no_address = out["noAddress"]
    assert no_address["make"] == [] and no_address["copies"] == []
    assert "the other device signs in with a pairing code from the computer that runs Sautium" in no_address["text"]

    assert out["revoke_true"] == {
        "posted": [["/api/auth/sign-in-link/revoke", "POST", '{"link":"a1b2c3d4e5f60718"}']],
        "toasts": [["info", "Sign-in link revoked", "It signs no device in now.", None]]}
    used = out["revoke_used"]["toasts"][0]
    assert used[1] == "Nothing to revoke" and used[2].startswith("It was used: a device signed in with it")
    assert used[3] == "Profile"
    for why, said in (("expired", "Its minutes ran out"), ("replaced", "A newer sign-in link ended it"),
                      ("ended", "It had ended already")):
        toast = out[f"revoke_{why}"]["toasts"][0]
        assert toast[1] == "Nothing to revoke" and toast[2].startswith(said) and toast[3] is None, why
