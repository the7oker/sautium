"""What stands under the launcher's code (FIRST-HOUR-1): the address a device
without a camera is told, the word that Windows keeps the phone out of a Public
network, no code of an address where there is no network. Drawn again at the
system's word that a network changed, and the Quit button stays in the window.

Needs customtkinter and a display (Xvfb on Linux), as test_wizard_layout does:
the lab image has neither."""

import json
import os
import sys

import pytest

tkinter = pytest.importorskip("tkinter")
pytest.importorskip("customtkinter")

if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
    pytest.skip("no display", allow_module_level=True)

HOME = "192.168.1.20"
TAILNET = "100.64.0.10"


@pytest.fixture
def app(tmp_path, monkeypatch):
    for folder in ("XDG_DATA_HOME", "LOCALAPPDATA", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(folder, str(tmp_path))
    launcher = pytest.importorskip("desktop.launcher")
    monkeypatch.setattr(launcher, "load_config", lambda: {"first_run_complete": True, "ports": {"web": 18000}})
    monkeypatch.setattr(launcher.LauncherApp, "_startup_sequence", lambda self: None)
    monkeypatch.setattr(launcher, "watch_signals", lambda *a: None)
    monkeypatch.setattr(launcher.LauncherApp, "_watch_other_starts", lambda self: None)
    from desktop.one_launcher import OneLauncher
    try:
        window = launcher.LauncherApp(OneLauncher(tmp_path))
    except tkinter.TclError as e:
        pytest.skip(f"no display: {e}")
    window.launcher = launcher
    window.api_client.request_pairing_code = lambda: {"code": "ABCD-EFGH-JKLM-NPQR-STUV-WXYZ-2345", "expires_in": 300}
    yield window
    window._shutting_down = True
    window.destroy()


def _settle(app):
    for _ in range(4):
        app.update_idletasks()
        app.update()


def _texts(widget):
    out = [widget.cget("text")] if type(widget).__name__ == "CTkLabel" and widget.winfo_ismapped() else []
    for child in widget.winfo_children():
        out += _texts(child)
    return [text for text in out if text]


def _in_window(app, text):
    [button] = [w for w in app.winfo_children() if type(w).__name__ == "CTkButton" and w.cget("text") == text]
    return button.winfo_ismapped() and (button.winfo_rooty() + button.winfo_height()
                                        <= app.winfo_rooty() + app.winfo_height())


def _draw(app, home, public=False, tailnet=None):
    from desktop.home_network import Reach
    app.launcher.home_network.reach = lambda: Reach(home, public)
    app.launcher.get_tailscale_ip = lambda: tailnet
    app._draw_pairing_qr(app.api_client.request_pairing_code(), app._reach())
    _settle(app)


@pytest.fixture(autouse=True)
def _reach_back(monkeypatch):
    launcher = pytest.importorskip("desktop.launcher")
    monkeypatch.setattr(launcher.home_network, "reach", launcher.home_network.reach)
    monkeypatch.setattr(launcher, "get_tailscale_ip", launcher.get_tailscale_ip)


def test_each_code_has_its_address_beneath_it_and_never_the_pairing_code(app):
    _draw(app, HOME, tailnet=TAILNET)
    said = _texts(app._qr_frame)
    assert said == ["In this network", f"http://{HOME}:18000", "From anywhere (Tailscale)", f"http://{TAILNET}:18000"]
    assert not app._network_words.winfo_ismapped()
    assert "ABCD" not in " ".join(_texts(app))


def test_a_public_network_is_said_under_the_code_and_goes_by_itself(app):
    _draw(app, HOME)
    _draw(app, HOME, public=True)
    assert app.launcher.NETWORK_IS_PUBLIC in _texts(app) and f"http://{HOME}:18000" in _texts(app)
    _draw(app, HOME)
    assert app.launcher.NETWORK_IS_PUBLIC not in _texts(app)


def test_with_no_network_there_is_no_code_to_scan(app):
    _draw(app, HOME)
    _draw(app, None)
    assert app._qr_labels == {} and _texts(app._qr_frame) == []
    assert app.launcher.NO_NETWORK in _texts(app)
    _draw(app, HOME)
    assert list(app._qr_labels) == [HOME] and app.launcher.NO_NETWORK not in _texts(app)


def test_quit_stays_in_the_window_with_every_word_said(app):
    _draw(app, HOME, public=True, tailnet=TAILNET)
    app._progress_text.configure(text="AI models not installed: see More › This machine in the app. " * 2)
    _settle(app)
    assert _in_window(app, "Quit")


def test_the_block_keeps_its_height_from_the_blank_code_to_the_node_down_panel(app):
    def height():
        _settle(app)
        return app._qr_frame.winfo_height()
    blank = height()
    _draw(app, HOME, tailnet=TAILNET)
    drawn = height()
    app._show_node_down("Sautium stopped", "why")
    assert blank == drawn == height()


def test_a_moved_network_draws_again_and_an_unmoved_one_asks_for_nothing(app):
    _draw(app, HOME)
    app._services_ready = True
    drawn = []
    app._refresh_pairing_qr = drawn.append
    app.ui_call = lambda fn: fn()
    app._network_moved()
    assert drawn == []
    from desktop.home_network import Reach
    app.launcher.home_network.reach = lambda: Reach(HOME, True)
    app._network_moved()
    assert drawn == [([(HOME, "In this network")], app.launcher.NETWORK_IS_PUBLIC)]
    app._services_ready = False
    app._network_moved()
    assert len(drawn) == 1
