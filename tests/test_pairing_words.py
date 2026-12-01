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
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

import pairing  # noqa: E402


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
    [js] = re.findall(r"const PAIRED_DEVICE = ((?:'[^']*'\s*\+?\s*)+);", _app_shell())
    assert "".join(re.findall(r"'([^']*)'", js)) == words


def test_python_m_pairing_says_it_under_the_qr(tmp_path, monkeypatch, capsys):
    import urllib.request

    import device_links
    from config import settings
    (tmp_path / ".api_secret").write_bytes(b"s" * 32)
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    code = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345"

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n):
            return json.dumps({"code": code}).encode()
    monkeypatch.setattr(urllib.request, "build_opener",
                        lambda *handlers: types.SimpleNamespace(open=lambda request, timeout: Answer()))
    monkeypatch.setattr(device_links, "_own_addresses", lambda: [{"address": "192.0.2.10", "kind": "lan"}])
    assert pairing.main() == 0
    out = capsys.readouterr().out
    link = f"http://192.0.2.10:{pairing.PUBLISHED_WEB_PORT}/#pair={code}"
    assert out.index(link) < out.index(pairing.PAIRED_DEVICE)
    assert out.rstrip("\n").endswith(pairing.PAIRED_DEVICE)


def test_sautium_pair_says_it_under_the_qr(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("sautium_setup_pair", REPO / "scripts" / "setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    code = "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345"
    monkeypatch.setattr(setup, "refuse_root", lambda: None)
    monkeypatch.setattr(setup, "signed_get", lambda path: {"code": code})
    monkeypatch.setattr(setup, "own_addresses", lambda: ["192.0.2.10"])
    monkeypatch.setattr(setup, "qr", lambda text: None)          # no image to draw it with: the link alone
    assert setup.cmd_pair(None) == 0
    out = capsys.readouterr().out
    assert out.index(f"#pair={code}") < out.index(setup.PAIRED_DEVICE)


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
