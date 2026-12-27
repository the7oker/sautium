"""What stands under the launcher's code (FIRST-HOUR-1): the address a device
without a camera is told, the word that Windows keeps the phone out of a Public
network, no code of an address where there is no network. Drawn again at the
system's word that a network changed, and the Quit button stays in the window.

Needs customtkinter and a display (Xvfb on Linux), as test_wizard_layout does:
the lab image has neither."""

import gc
import json
import os
import sys
import threading
import types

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


def _draw(app, home, word="", tailnet=None):
    """`word`: windows_firewall.player_word's of the network."""
    from desktop.home_network import Reach
    app.launcher.home_network.reach = lambda: Reach(home, "Private")
    app.service_manager.firewall_word = lambda network: word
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
    _draw(app, HOME, "public")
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


@pytest.mark.parametrize("word", ["", "cancelled", "blocked", "closed", "shut", "public", "public, open", "work"])
def test_quit_stays_in_the_window_with_every_word_said(app, word):
    _draw(app, HOME, word, tailnet=TAILNET)
    app._progress_text.configure(text="AI models not installed: see More › This machine in the app. " * 3)
    _settle(app)
    words, button = app.launcher.FIREWALL_WORDS[word]
    assert app.winfo_reqheight() <= app.winfo_height()           # nothing is squeezed: Tk takes it from the last
    assert _in_window(app, "Quit") and app._network_words.winfo_ismapped() == bool(words)
    assert app._network_button.winfo_ismapped() == bool(button) and (not button or _in_window(app, button))


def test_the_window_has_a_button_where_our_rules_mend_it_and_nowhere_else(app):
    from desktop.windows_firewall import MENDED_BY_OURS
    assert {word for word, (_, button) in app.launcher.FIREWALL_WORDS.items() if button} == MENDED_BY_OURS


def test_a_code_is_taken_when_the_firewalls_word_is_there_and_never_on_the_windows_thread(app, monkeypatch):
    """The word waits for as long as Windows' prompt stands: the window would
    freeze behind it, and a code taken before it was dead when it was drawn."""
    asked, held = [], []
    monkeypatch.setattr(app.launcher.threading, "Thread", lambda target, **kw: types.SimpleNamespace(
        start=lambda: held.append(target)))
    monkeypatch.setattr(app, "ui_call", lambda fn: fn())
    monkeypatch.setattr(app, "_reach", lambda: asked.append("the word") or ([(HOME, "In this network")], ("", "")))
    monkeypatch.setattr(app.api_client, "request_pairing_code", lambda: asked.append("the code") or {})
    app._refresh_pairing_qr()
    [fetch] = held
    assert asked == []
    fetch()
    assert asked == ["the word", "the code"] and list(app._qr_labels) == [HOME]


def test_a_press_lets_devices_in_and_the_words_go_by_the_firewalls_own_change(app, monkeypatch):
    _draw(app, HOME, "cancelled")
    pressed, held = [], []
    monkeypatch.setattr(app.launcher.threading, "Thread", lambda target, **kw: types.SimpleNamespace(
        start=lambda: held.append(target)))
    monkeypatch.setattr(app, "ui_call", lambda fn: fn())
    said = ["", "Windows' firewall still says the same about Sautium."]
    monkeypatch.setattr(app.service_manager, "let_devices_in", lambda: pressed.append(1) or said[len(pressed) - 1])
    app._network_button.invoke()
    app._network_button.invoke()                    # one prompt at a time
    assert len(held) == 1 and pressed == []         # never on the window's own thread: a person answers it
    held.pop()()
    assert app._network_button.cget("state") == "normal" and app._progress_text.cget("text") == ""
    app._network_button.invoke()
    held.pop()()
    assert app._progress_text.cget("text") == said[1]
    _draw(app, HOME)
    assert not app._network_button.winfo_ismapped() and not app._network_words.winfo_ismapped()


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
    app.service_manager.firewall_word = lambda network: "public"
    app._network_moved()
    assert drawn == [([(HOME, "In this network")], (app.launcher.NETWORK_IS_PUBLIC, ""))]
    app._services_ready = False
    app._network_moved()
    assert len(drawn) == 1


@pytest.fixture
def copy(monkeypatch):
    """This tree as an installer's bundled copy, which the window reads as it is built."""
    from desktop import updater
    monkeypatch.setattr(updater, "installed_build", lambda: "0.3.22+0123456789ab")
    return updater


def test_a_copys_button_looks_for_updates_and_says_why_it_found_none(copy, app, monkeypatch):
    """It read "Refresh Registries", and nothing said that the copy takes no
    updates (until 2026-12-26)."""
    assert app.title() == "Sautium 0.3.22+0123456789ab" and app._btn_update.cget("text") == "Check for Updates"
    monkeypatch.setattr(app.launcher.threading, "Thread", lambda target, daemon=True: types.SimpleNamespace(start=target))
    monkeypatch.setattr(app, "ui_call", lambda fn: fn())
    monkeypatch.setattr(app.api_client, "refresh_gear_registries", lambda: None)

    def not_a_release():
        raise copy.NotARelease(copy.NOT_A_RELEASE)

    def no_room():
        raise copy.DiskFull(copy.DISK_FULL)
    for check, said in ((lambda: None, copy.CHECK_FAILED), (not_a_release, copy.NOT_A_RELEASE),
                        (no_room, copy.DISK_FULL)):
        monkeypatch.setattr(copy, "check_for_updates", check)
        app._check_updates()
        _settle(app)
        assert app._progress_text.cget("text") == said
        assert (app._btn_update.cget("text"), app._btn_update.cget("state")) == ("Check for Updates", "normal")
    offered = copy.Survey(offered=copy.Release("v0.3.23", (0, 3, 23), "0" * 40))
    monkeypatch.setattr(copy, "check_for_updates", lambda: offered)
    app._check_updates_background()
    _settle(app)
    assert app._btn_update.cget("text") == "Update to v0.3.23"


@pytest.fixture
def saved(app, monkeypatch):
    """The window of a node that runs, and Settings & Tools › Save on another
    port: `save(postgres=…)`; `did`, what it did and on which database port."""
    monkeypatch.setattr(app.launcher.threading, "Thread", lambda target, **kw: types.SimpleNamespace(start=target))
    monkeypatch.setattr(app, "ui_call", lambda fn: fn())
    monkeypatch.setattr(app, "_mend_tree", lambda: False)
    app.config = {**app.config, "ports": {"web": 18000, "postgres": 15432}}
    did = []
    app.p2p_manager = types.SimpleNamespace(stop=lambda: did.append(("p2p stops", app.config["ports"]["postgres"])))
    monkeypatch.setattr(app.service_manager, "restart", lambda progress_cb: did.append(
        ("services", app.service_manager.config["ports"]["postgres"])) or True)

    def save(running=False, **ports):
        app._open_settings()
        dialog = app._settings_dialog
        dialog._pg_port_var.set(str(ports.get("postgres", 15432)))
        dialog._web_port_var.set(str(ports.get("web", 18000)))
        dialog._rows["backup"].running = running
        dialog._save()
        app.update_idletasks()
        return dialog
    return types.SimpleNamespace(save=save, did=did)


def test_another_database_port_stops_what_this_window_holds_on_the_old_one(app, saved):
    """P2P runs in the launcher on the database's address: it goes on asking
    the old port until Sautium is quit, or is started again on the new one."""
    p2p = app.p2p_manager
    saved.save(web=18001)
    assert saved.did == [("services", 15432)] and app.p2p_manager is p2p
    saved.save(postgres=15999, web=18001)
    assert saved.did[1:] == [("p2p stops", 15999), ("services", 15999)] and app.p2p_manager is None
    assert ":15999/" in app._get_local_db_dsn()


def test_a_save_that_did_not_start_the_node_leaves_the_settings_open_to_another(app, saved, monkeypatch):
    def refused(progress_cb):
        assert app._btn_settings.cget("state") == "disabled"        # one restart at a time
        app._show_node_down("Failed to start services", "Port 15999 is used")
        return False
    monkeypatch.setattr(app.service_manager, "restart", refused)
    saved.save(postgres=15999)
    assert app._progress_text.cget("text") == "Port 15999 is used" and app._btn_settings.cget("state") == "normal"


@pytest.mark.parametrize("field, typed", [("postgres", "99999"), ("web", "99999"), ("postgres", ""),
                                          ("web", "18000a")])
def test_what_is_no_port_is_refused_before_anything_is_stopped(app, saved, field, typed):
    """A number no server can listen on stopped the database and then failed
    to start it; a word was passed over, and the window closed as if saved."""
    from desktop.config_manager import get_config_path
    before = dict(app.config["ports"])
    dialog = saved.save(**{field: typed})
    assert dialog.winfo_exists() and dialog._save_error.cget("text") == "A port is a number from 1 to 65535."
    assert saved.did == [] and not get_config_path().exists()
    assert app.config["ports"] == dialog.config["ports"] == before
    dialog.destroy()


def test_the_ports_asked_for_are_those_a_server_listens_on(app, saved):
    """"Tracker" stood beside them until 2026-12-25: its port was nobody's.
    A settings file from then names it, is read as before and saved on."""
    app.config["ports"]["tracker"] = "8765a"
    app._open_settings()
    _settle(app)
    shown = [text for text in _texts(app._settings_dialog) if text.endswith(":")]
    app._settings_dialog.destroy()
    assert shown[:2] == ["PostgreSQL:", "Web Server:"] and not any("rack" in text for text in shown)
    saved.save(web=18001)
    assert saved.did == [("services", 15432)]
    assert app.config["ports"] == {"web": 18001, "postgres": 15432, "tracker": "8765a"}


def test_the_database_does_not_move_under_a_backup(app, saved):
    from desktop.config_manager import get_config_path
    dialog = saved.save(running=True, postgres=15999)
    assert dialog._save_error.cget("text") == "Wait for the running backup, export or import to finish"
    assert saved.did == [] and not get_config_path().exists()
    assert app.config["ports"]["postgres"] == dialog.config["ports"]["postgres"] == 15432
    dialog.destroy()


def test_a_restore_looks_for_the_backup_where_this_node_puts_them(app, tmp_path, monkeypatch):
    """The picker opened at Windows' Home, and nothing said where the backups
    are (the owner's Sandbox, 2026-12-27)."""
    from tkinter import filedialog

    from desktop import restore
    asked = []
    monkeypatch.setattr(filedialog, "askopenfilename", lambda **how: asked.append(how["initialdir"]) or "")
    dialog = restore.RestoreDialog(app, on_ready=lambda path, manifest: None)
    dialog._choose()
    dialog.destroy()
    assert asked == [str(tmp_path / "Sautium" / "backup")]


class _Left(tkinter.StringVar):
    """A closed window's variable, in a ring with it, as a dialog leaves one."""
    ended_on: list = []

    def __del__(self):
        self.ended_on.append(threading.current_thread())
        super().__del__()


def test_what_a_closed_window_left_is_collected_on_the_tk_thread_alone(app, monkeypatch):
    """A worker's collection met such a variable, whose __del__ waits for the
    Tk thread, while the worker held the import lock and the Tk thread was
    importing: neither went on (a Mac, 2026-12-27)."""
    monkeypatch.setattr(_Left, "ended_on", [])
    alive = []

    def run(one=None):                       # the launcher's own start, without its files and signals
        monkeypatch.setattr(app.launcher, "LauncherApp", lambda one: app)
        monkeypatch.setattr(app, "mainloop", lambda: alive.append(gc.isenabled()))
        app.launcher._run(one, app.launcher.Path(os.environ["XDG_DATA_HOME"]))

    monkeypatch.setattr(app.launcher.logging, "basicConfig", lambda **kw: None)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    try:
        run()
        assert alive == [False]
        gc.collect()
        dialog = tkinter.Toplevel(app)
        left = _Left(dialog)
        left.window, dialog.left = dialog, left
        dialog.destroy()
        del left, dialog
        worker = threading.Thread(target=lambda: [[] for _ in range(3 * gc.get_threshold()[0])].append(None))
        worker.start()
        worker.join(10)
        rubbish = [[] for _ in range(3 * gc.get_threshold()[0])]
        assert not worker.is_alive() and _Left.ended_on == []
        app._drain_ui_queue()
        assert _Left.ended_on == [threading.main_thread()] and rubbish
        assert gc.get_count()[0] <= gc.get_threshold()[0]
    finally:
        gc.enable()
