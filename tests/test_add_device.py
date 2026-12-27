""""Add a device" and the first-run form's conveniences (PI-NODE-2B §4.2,
§5.6, Q20).

- The node's own addresses as links carrying a sign-in link's code (B-424): a
  private address is "in this network"; 100.64.0.0/10 is a tailnet's only on
  an interface named tailscale* (it is also a phone tether's); a bridged
  container offers the addresses its compose file was told, never its
  bridge. The link is on the port the page itself reached the node on. Its
  QR code is a square of modules, and the route is a signed one.
- The sheet, on a page (tests/dom_page.js): the link made as it opens.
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
    return [types.SimpleNamespace(family=socket.AF_INET, address=a, netmask="255.255.255.0") for a in addresses] + [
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
    found = links.links(8800, "ABCD-EFGH")
    assert [(l["url"], l["kind"]) for l in found] == [
        ("http://10.1.2.3:8800/#pair=ABCD-EFGH", "lan"), ("http://100.64.0.10:8800/#pair=ABCD-EFGH", "tailnet")]
    # 192.0.2.0/24 is documentation space, not a private address: no link — as
    # for the tether's CGNAT address, the public one and loopback
    for link in found:
        size = len(link["qr"])
        assert size >= 21 and all(len(row) == size and set(row) <= {"0", "1"} for row in link["qr"])


def test_a_bridged_container_offers_the_addresses_it_was_told_never_its_bridge(links, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "sautium_host_network", False)
    monkeypatch.setenv("SAUTIUM_HOST_IPS", "192.168.7.20, my-host.example, 100.64.0.10, 127.0.0.1")
    assert [l["url"] for l in links.links(8800, "ABCD-EFGH")] == ["http://192.168.7.20:8800/#pair=ABCD-EFGH"]
    monkeypatch.delenv("SAUTIUM_HOST_IPS")
    assert links.links(8800, "ABCD-EFGH") == []


def test_the_link_route_is_signed_and_uses_the_port_the_page_came_by(links, monkeypatch):
    """The sign-in link's route draws this node's links carrying the code it
    made, on the port the page reached the node on, under the token that
    signed the request."""
    import asyncio
    import collections
    import hashlib

    import auth_hmac
    import device_auth
    from routers import auth
    assert "/api/auth/sign-in-link" not in auth_hmac.WHITELIST_EXACT
    assert not any("/api/auth/sign-in-link".startswith(p) for p in auth_hmac.WHITELIST_PREFIX)
    monkeypatch.setattr(device_auth, "_link", None)
    monkeypatch.setattr(device_auth, "_links_minted", collections.OrderedDict())
    monkeypatch.setattr(device_auth, "_remember_minted", lambda *record: None)    # no database here
    monkeypatch.setattr(device_auth, "_grant", lambda: (0, "the account"))
    monkeypatch.setattr(auth, "_secret", lambda: b"s" * 32)
    token = device_auth.token_of(b"s" * 32, (0, "the account"))
    request = types.SimpleNamespace(url=types.SimpleNamespace(port=18800), state=types.SimpleNamespace(
        signer="device", token_digest=hashlib.sha256(token.encode()).digest()))
    answer = asyncio.run(auth.sign_in_link(request, opened=(auth.EmptyPayload(), lambda answer: answer)))
    code = device_auth._link["code"]
    assert [l["url"] for l in answer["links"]] == [f"http://10.1.2.3:18800/#pair={code}",
                                                  f"http://100.64.0.10:18800/#pair={code}"]
    assert answer["pair_seconds"] == device_auth.PIN_TTL_SECONDS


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
        "let res = await window.Sautium.auth.createAccount(...given, keep, email, anew ? anewOf : \"\");")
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
// the sign-in link's making, held until the test answers it, and the
// clipboard; what it toasts and copies is kept
function page({ copies = true } = {}) {
  const win = new Window();
  const document = win.document;
  const toasts = [], copied = [], asked = [];
  win.Sautium = {
    say: (text, more) => `${text}${more ? ` [${more}]` : ''}`,
    auth: { signInLink: (...args) => new Promise((resolve, reject) => asked.push({ args, resolve, reject })) },
  };
  const ctx = {
    window: win, document, console, setImmediate,
    escapeHtml: s => String(s).replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`),
    escapeProfileHtml: s => String(s).replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`),
    PROFILE_ICONS: { close: '×' },
    notices: { toast: (t) => toasts.push(t) },
    copyText: async (text) => { copied.push(text); return copies; },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + '\nthis.open = openDeviceLinksSheet;', ctx);
  const sheets = () => document.querySelectorAll('[data-device-sheet]');
  const view = () => {
    const el = sheets()[0];
    return {
      copies: el.querySelectorAll('[data-copy-text]').map(b => b.getAttribute('data-copy-text')),
      urls: el.querySelectorAll('.mono').map(e => e.textContent),
      qrs: el.querySelectorAll('svg').length,
      labels: el.querySelectorAll('div').filter(d => /^(In this network|From anywhere \(Tailscale\))$/.test(d.textContent))
        .map(d => d.textContent),
      text: el.textContent.replace(/\s+/g, ' ').trim(),
    };
  };
  const close = () => sheets()[0].querySelector('[data-cancel]').click();
  return { win, ctx, toasts, copied, asked, sheets, view, close };
}

const LAN = (pair) => ({ url: `http://192.168.7.20:8800/#pair=${pair}`, kind: 'lan', qr: ['101', '010', '111'] });
const NET = (pair) => ({ url: `http://100.64.0.10:8800/#pair=${pair}`, kind: 'tailnet', qr: ['11', '01'] });
const CODE = 'ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345';
const made = (links) => ({ ok: true, data: { links, pair_seconds: links.length ? 300 : 0 } });
const out = {};
(async () => {
  // opened: a link is asked for at once; a double open, and a sheet closed and
  // opened again while the node has not answered, ask for no second one
  let p = page();
  p.ctx.open();
  p.ctx.open();
  out.whileMaking = { sheets: p.sheets().length, asked: p.asked.length, args: p.asked[0].args, text: p.view().text };
  p.close();
  p.ctx.open();
  out.reopenedWhileMaking = { sheets: p.sheets().length, asked: p.asked.length };
  p.asked[0].resolve(made([NET(CODE), LAN(CODE)]));
  await settle();
  out.shown = p.view();
  p.sheets()[0].querySelector('[data-copy-text]').click();
  await settle();
  out.copied = { copied: p.copied, toasts: p.toasts.map(t => [t.kind, t.title]) };
  // opened again once the node answered: a new link (it ends the one before, at the node)
  p.close();
  p.ctx.open();
  out.reopened = { sheets: p.sheets().length, asked: p.asked.length };
  p.asked[1].resolve(made([LAN('NEXT-CODE')]));
  await settle();
  out.lanOnly = p.view();

  // the clipboard refused: said
  p = page({ copies: false });
  p.ctx.open();
  p.asked[0].resolve(made([LAN(CODE)]));
  await settle();
  p.sheets()[0].querySelector('[data-copy-text]').click();
  await settle();
  out.notCopied = { copied: p.copied, toasts: p.toasts.map(t => [t.kind, t.title]) };

  // the node refused, or did not answer: said in the sheet
  p = page();
  p.ctx.open();
  p.asked[0].resolve({ ok: false, status: 0, error: 'The node answering is not the one this browser signed in to — reload the page.' });
  await settle();
  out.refused = p.view();
  p = page();
  p.ctx.open();
  p.asked[0].reject(new Error('Failed to fetch'));
  await settle();
  out.failed = p.view();

  // no address of its own: no link to carry a code
  p = page();
  p.ctx.open();
  p.asked[0].resolve(made([]));
  await settle();
  out.noAddress = p.view();
  console.log(JSON.stringify(out));
})();
"""


def _sheet_code() -> str:
    return "\n".join([
        _between(SHELL, "  const SHEET_CLAIM", "\n  // The transport button spins"),
        _between(SHELL, "  async function onceInFlight(el, fn) {", "\n  /* Per-key write chain"),
        _between(SHELL, "  function copyButtonHtml(attr, label) {", "\n  // The demo channel's runtime"),
        _between(SHELL, "  function readAsShown(el) {", "\n  /* ---------- Notices: toasts"),
        _between(SHELL, "  /* Profile's \"Add a device\"", "\n  /* The host's diagnostics"),
    ])


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_add_a_device_shows_a_sign_in_link_made_as_it_opens_with_a_copy_per_link():
    """B-424, round 2 (the owner's word: one way on every node), on a page
    that runs the sheet as written: opening it asks the node for a sign-in
    link at once — one, for a double open or a sheet reopened before the
    node answered — and draws this node's addresses carrying it, this
    network's first, each with its QR, its URL and a Copy (the page's one
    copy handler, said by a toast whether it copied or not), then one line
    with its more, then what pairing gives. Nothing is said of a password.
    Opened again after the answer, it asks for a new one. A refusal, a
    failure and a node with no address of its own are said in the sheet."""
    proc = subprocess.run([NODE, "-e", SHEET_DRIVER, str(REPO / "tests" / "dom_page.js")],
                          input=json.dumps({"code": _sheet_code()}), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    code = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345"
    coded = [f"http://192.168.7.20:8800/#pair={code}", f"http://100.64.0.10:8800/#pair={code}"]

    assert out["whileMaking"] == {"sheets": 1, "asked": 1, "args": [], "text": "Add a device × …"}
    assert out["reopenedWhileMaking"] == {"sheets": 1, "asked": 1}

    shown = out["shown"]
    assert shown["copies"] == coded and shown["urls"] == coded and shown["qrs"] == 2
    assert shown["labels"] == ["In this network", "From anywhere (Tailscale)"]
    line = ("Scan this with the Camera app of the other device — it signs in at once. [On an iPhone, the code scanner in "
            "Control Centre opens it in a window that goes away, and the code is used up. It signs in one device, once, "
            "within 5 minutes; "
            "anyone who can read it in that time can sign in. The device must be on the same Wi-Fi — a VPN on it "
            "must allow local network access or be off — or, for the Tailscale address, have Tailscale on (a phone "
            "runs one VPN at a time).]")
    paired = "A paired device can do everything you can here."
    assert shown["text"].index(coded[1]) < shown["text"].index(line) < shown["text"].index(paired)
    assert "password" not in shown["text"]
    assert out["copied"] == {"copied": [coded[0]], "toasts": [["info", "Copied"]]}

    assert out["reopened"] == {"sheets": 1, "asked": 2}
    lan_only = out["lanOnly"]
    assert lan_only["copies"] == ["http://192.168.7.20:8800/#pair=NEXT-CODE"]
    assert lan_only["labels"] == ["In this network"]
    assert "Tailscale" not in lan_only["text"] and "must allow local network access or be off." in lan_only["text"]

    assert out["notCopied"] == {"copied": ["http://192.168.7.20:8800/#pair=" + code],
                                "toasts": [["error", "Could not copy"]]}
    assert out["refused"]["copies"] == [] and out["refused"]["text"].endswith(
        "No sign-in link was made: The node answering is not the one this browser signed in to — reload the page.")
    assert out["failed"]["copies"] == [] and out["failed"]["text"].endswith("No sign-in link was made.")
    assert out["noAddress"]["copies"] == [] and out["noAddress"]["text"].endswith(
        "This node does not know an address another device could open. Use the address this page was opened at.")
