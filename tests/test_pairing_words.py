"""What pairing gives is said wherever a device is paired (STEP-UP-PIN-1
§7.3): a paired browser is the owner — the node cannot tell paired browsers
apart, and nothing it does asks again but a change of who the node is. One
sentence, backend/pairing.PAIRED_DEVICE, in four places that cannot import
one another: `python -m pairing` (that module), `./sautium pair` (the console
runs no backend code on the host), the launcher's window (its own process)
and the Web UI's "Add a device"."""

import ast
import importlib.util
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

import pairing  # noqa: E402

CODE = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345"


def _constant(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    [value] = [node.value for node in tree.body
               if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
               and node.targets[0].id == name]
    return ast.literal_eval(value)


def _app_shell() -> str:
    return (REPO / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def test_every_pairing_surface_holds_the_same_words():
    words = pairing.PAIRED_DEVICE
    assert "everything you can" in words and "trust as yourself" in words
    assert _constant(REPO / "scripts" / "setup.py", "PAIRED_DEVICE") == words
    assert _constant(REPO / "desktop" / "launcher.py", "PAIRED_DEVICE") == words
    for name in ("SCAN_THIS", "OPEN_HERE", "NO_HOME_NETWORK"):           # the two consoles alone
        assert _constant(REPO / "scripts" / "setup.py", name) == getattr(pairing, name)
    [js] = re.findall(r"const PAIRED_DEVICE = ((?:'[^']*'\s*\+?\s*)+);", _app_shell())
    assert "".join(re.findall(r"'([^']*)'", js)) == words


def _pairing_prints(tmp_path, monkeypatch, capsys, addresses, *, container=True, host_network=False):
    """What `python -m pairing` prints on a node that knows `addresses`."""
    import device_links
    from config import settings
    from desktop import config_manager
    from desktop import proxies
    (tmp_path / ".api_secret").write_bytes(b"s" * 32)
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    monkeypatch.setattr(settings, "sautium_host_network", host_network)
    monkeypatch.setattr(config_manager, "in_container", lambda: container)

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n):
            return json.dumps({"code": CODE}).encode()
    monkeypatch.setattr(proxies.BACKEND, "open", lambda request, timeout: Answer())
    monkeypatch.setattr(device_links, "_own_addresses", lambda: addresses)
    assert pairing.main() == 0
    return capsys.readouterr().out


def test_python_m_pairing_says_it_under_the_qr(tmp_path, monkeypatch, capsys):
    out = _pairing_prints(tmp_path, monkeypatch, capsys, [{"address": "192.0.2.10", "kind": "lan"}])
    link = f"http://192.0.2.10:{pairing.PUBLISHED_WEB_PORT}/#pair={CODE}"
    assert out.startswith(pairing.SCAN_THIS + "\n")
    assert out.index("█") < out.index(link) < out.index(pairing.PAIRED_DEVICE)
    assert out.rstrip("\n").endswith(pairing.PAIRED_DEVICE)


def test_a_node_with_no_address_draws_no_code_of_its_loopback(tmp_path, monkeypatch, capsys):
    """127.0.0.1 is the phone itself on a phone: no code to scan, the link for
    this computer alone, and why (B-590)."""
    link = f"http://127.0.0.1:{pairing.PUBLISHED_WEB_PORT}/#pair={CODE}"
    out = _pairing_prints(tmp_path, monkeypatch, capsys, [])
    assert "█" not in out and pairing.SCAN_THIS not in out and pairing.NO_HOME_NETWORK not in out
    assert out.startswith("Another device cannot open Sautium yet")
    assert "SAUTIUM_HOST_IPS" in out and "docker compose" in out and "<code>" not in out
    assert out.index(pairing.OPEN_HERE) < out.index(link) < out.index(pairing.PAIRED_DEVICE)


def test_a_node_on_its_hosts_network_with_no_address_says_the_computer_has_none(tmp_path, monkeypatch, capsys):
    out = _pairing_prints(tmp_path, monkeypatch, capsys, [], host_network=True)
    assert out.startswith(pairing.NO_HOME_NETWORK) and "SAUTIUM_HOST_IPS" not in out and "█" not in out
    assert pairing.OPEN_HERE in out


def _setup_pair_prints(monkeypatch, capsys, addresses, picture):
    spec = importlib.util.spec_from_file_location("sautium_setup_pair", REPO / "scripts" / "setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(setup, "refuse_root", lambda: None)
    monkeypatch.setattr(setup, "signed_get", lambda path: {"code": CODE})
    monkeypatch.setattr(setup, "own_addresses", lambda: addresses)
    monkeypatch.setattr(setup, "qr", lambda text: picture and f"{picture}\n\n{text}\n")
    assert setup.cmd_pair(None) == 0
    return capsys.readouterr().out


def test_sautium_pair_says_it_under_the_qr(monkeypatch, capsys):
    out = _setup_pair_prints(monkeypatch, capsys, ["192.0.2.10"], "[qr]")
    assert out.index(pairing.SCAN_THIS) < out.index("[qr]") < out.index(f"#pair={CODE}") < out.index(pairing.PAIRED_DEVICE)


def test_sautium_pair_asks_for_no_scan_where_it_draws_no_code(monkeypatch, capsys):
    """No image to draw it with, or no address another device could open."""
    out = _setup_pair_prints(monkeypatch, capsys, ["192.0.2.10"], None)
    assert "Scan" not in out and "Open this on the other device" in out and f"http://192.0.2.10:8800/#pair={CODE}" in out
    out = _setup_pair_prints(monkeypatch, capsys, [], "[qr]")
    assert "Scan" not in out and "[qr]" not in out
    assert out.index(pairing.NO_HOME_NETWORK) < out.index(pairing.OPEN_HERE) < out.index(f"http://127.0.0.1:8800/#pair={CODE}")


def test_the_launchers_window_draws_it_under_the_codes():
    """customtkinter is not in this image: the window's build is read out of
    its source — a label of the sentence, packed on the window itself, after
    the codes' frame and before the buttons."""
    source = (REPO / "desktop" / "launcher.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    [cls] = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LauncherApp"]
    labels = [call for call in ast.walk(cls) if isinstance(call, ast.Call)
              and ast.unparse(call.func) == "ctk.CTkLabel"
              and any(k.arg == "text" and ast.unparse(k.value) == "PAIRED_DEVICE" for k in call.keywords)]
    assert len(labels) == 1 and ast.unparse(labels[0].args[0]) == "self"
    segment = ast.get_source_segment(source, labels[0])
    at = source.index(segment)
    assert source.index("self._qr_frame.pack(") < at < source.index('text="Open Web UI"')


def test_the_web_uis_add_a_device_sheet_says_it_and_is_the_one_profile_opens():
    js = _app_shell()
    sheet = js[js.index("  function openDeviceLinksSheet() {"):js.index("  function openHostDiagnosticsSheet() {")]
    assert "p(PAIRED_DEVICE)" in sheet
    assert "deviceRow.addEventListener('click', () => openDeviceLinksSheet());" in js


def test_no_function_of_the_app_shell_is_declared_twice():
    """A second declaration of one name wins silently: Profile's "Add a
    device" opened the Output picker's sheet so (B-204), and the pairing
    words never showed."""
    names = re.findall(r"^  (?:async )?function (\w+)\(", _app_shell(), re.M)
    twice = sorted({n for n in names if names.count(n) > 1})
    assert twice == []
