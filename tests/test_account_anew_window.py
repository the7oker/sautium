"""An account whose key was never made, its password lost, is begun anew at
the launcher's own window (desktop/launcher, desktop/settings.AccountAnewDialog;
B-702): what stays and what goes is said before the press, the account goes
only while its key has never existed, the key being made for it is let go,
and the backend is told. Needs customtkinter and a display (Xvfb on Linux),
as test_wizard_layout does; the lab image has neither."""

import os
import sys
import threading
import types
from pathlib import Path

import pytest

tkinter = pytest.importorskip("tkinter")
ctk = pytest.importorskip("customtkinter")

if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
    pytest.skip("no display", allow_module_level=True)

from desktop import launcher, node_identity, settings, setup_words  # noqa: E402

LOST, FOUND = "tangerine volcano quiet", "lanterns amber ford seven"


@pytest.fixture(scope="module")
def root():
    try:
        window = ctk.CTk()
    except tkinter.TclError as e:
        pytest.skip(f"no display: {e}")
    window.geometry("1x1+0+0")
    yield window
    window.destroy()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    d = node_identity._identity_dir()
    node_identity.write_account(d, node_identity.new_account("first", LOST, source="wizard"))
    return d


def _under(widget):
    for child in widget.winfo_children():
        yield child
        yield from _under(child)


def _says(widget) -> str:
    return "\n".join(c.cget("text") for c in _under(widget) if isinstance(c, (ctk.CTkLabel, ctk.CTkButton)))


def _button(widget, text):
    [found] = [c for c in _under(widget) if isinstance(c, ctk.CTkButton) and c.cget("text") == text]
    return found


def _in_window(dialog) -> bool:
    for _ in range(4):
        dialog.update_idletasks()
        dialog.update()
    bottom = dialog.winfo_rooty() + dialog.winfo_height()
    return all(c.winfo_rooty() + c.winfo_height() <= bottom for c in dialog.winfo_children() if c.winfo_ismapped())


class _Form:
    def __init__(self, root, named=False, meanwhile=None):
        self.begun, self.calls, self.said = [], [], threading.Event()

        def ui_call(fn):
            self.calls.append(fn)
            self.said.set()
        self.dialog = settings.AccountAnewDialog(root, account=node_identity.read_account(node_identity._identity_dir()), named=named, ui_call=ui_call,
                                                 on_begun=lambda account, password: self.begun.append((account, password)))

    def submit(self, username, password, again=None):
        d = self.dialog
        for field, text in ((d._user, username), (d._pass, password), (d._pass2, password if again is None else again)):
            field.delete(0, "end")
            field.insert(0, text)
        d._submit()

    def ended(self):
        assert self.said.wait(20)
        self.calls.pop()()


def test_what_stays_and_what_goes_is_said_before_the_press(root, folder):
    form = _Form(root)
    said = _says(form.dialog)
    for words in (setup_words.ANEW_WHY.format(username="first"), setup_words.ANEW_STAYS, setup_words.ANEW_GOES):
        assert words in said
    assert setup_words.ANEW_NAMED not in said and _in_window(form.dialog)
    form.submit("second", "Sunshine1!")                    # the tallest it gets: the meter, the box, a refusal
    assert "Tick" in form.dialog._status.cget("text") and _in_window(form.dialog)
    form.submit("Sautium", FOUND)
    assert form.dialog._status.cget("text") == node_identity.RESERVED_REFUSAL
    form.submit("second", FOUND, again="another")
    assert "not the same" in form.dialog._status.cget("text")
    assert node_identity.read_account(folder)["username"] == "first" and form.calls == []
    form.dialog.destroy()


def test_another_account_takes_its_place(root, folder):
    old = node_identity.read_account(folder)
    form = _Form(root)
    form.submit("second", FOUND)
    form.ended()
    account = node_identity.read_account(folder)
    assert form.begun == [(account, FOUND)] and not form.dialog.winfo_exists()
    assert account["username"] == "second" and account["account_id"] != old["account_id"]
    assert node_identity.signin_matches(account["signin"], FOUND)


def test_a_key_that_landed_while_the_form_was_open_keeps_the_account(root, folder):
    form = _Form(root)
    account = node_identity.read_account(folder)
    node_identity.place_account_key(folder, node_identity.key_from_seed(b"1" * 32), account)
    form.submit("second", FOUND)
    form.ended()
    assert form.begun == [] and node_identity.read_account(folder)["username"] == "first"
    assert form.dialog._status.cget("text") == setup_words.ANEW_TOO_LATE.format(username="first")
    form.dialog.destroy()


def test_another_account_in_its_place_meanwhile_is_left_alone(root, folder):
    form = _Form(root)
    since = node_identity.new_account("since", LOST, source="wizard")
    node_identity.begin_account_anew(folder, since, node_identity.read_account(folder)["account_id"])
    form.submit("second", FOUND)
    form.ended()
    assert form.begun == [] and node_identity.read_account(folder) == since
    assert form.dialog._status.cget("text") == setup_words.ANEW_MEANWHILE
    form.dialog.destroy()
    form = _Form(root)
    assert node_identity.take_account_back(folder, since["account_id"])
    form.submit("second", FOUND)
    form.ended()
    assert form.begun == [] and node_identity.read_account(folder) is None
    assert form.dialog._status.cget("text") == setup_words.ANEW_TAKEN_BACK
    form.dialog.destroy()


def test_the_identity_of_record_is_brought_back_whatever_its_password(root, folder):
    """The folder was lost and the database kept: the pair is an old one, so
    no edge is held to it here; another one is asked about at its key."""
    form = _Form(root, named=True)
    assert setup_words.ANEW_NAMED in _says(form.dialog)
    form.submit("second", "sunshine")
    form.ended()
    assert form.begun and node_identity.read_account(folder)["username"] == "second"


@pytest.fixture
def app(root, folder, monkeypatch):
    """LauncherApp's own methods on the test's window: the key's worker and
    the backend's word recorded."""
    monkeypatch.setattr(root, "ui_call", lambda fn: fn(), raising=False)
    asked, told, checks = [], [], []
    window = root
    for name in ("make_key", "_make_random_key", "_key_derived", "_key_placed", "_begun_anew", "_ask_key_password",
                 "_identity_unborn", "_ask_another"):
        monkeypatch.setattr(window, name, types.MethodType(getattr(launcher.LauncherApp, name), window), raising=False)
    birth = types.SimpleNamespace(running=None, let=0, state=lambda: birth.running)

    def start(username, password, **kw):
        birth.running = {"username": username, "password": password, **kw}
        return True

    def let_go():
        birth.running, birth.let = None, birth.let + 1
    birth.start, birth.let_go = start, let_go
    for name, value in dict(_birth=birth, _key_asked=False, _key_words="x", _services_ready=True, _node_down=False,
                            _progress_text=ctk.CTkLabel(window), begin_anew=lambda: asked.append(True),
                            _tell_backend=lambda: told.append(True), _get_local_db_dsn=lambda: "dbname=none",
                            _identity=types.SimpleNamespace(check=lambda: checks.append(True))).items():
        monkeypatch.setattr(window, name, value, raising=False)
    monkeypatch.setattr(node_identity, "another_identity_at", lambda dsn, pubkey: False)
    window.asked, window.told, window.checks = asked, told, checks
    return window


def _dialog(root, title):
    [found] = [c for c in root.winfo_children() if isinstance(c, ctk.CTkToplevel) and c.title() == title]
    return found


def test_the_window_offers_it_where_the_key_never_was(app, folder):
    app._identity_unborn()
    dialog = _dialog(app, "Finish your identity")
    assert "Password lost?" in _says(dialog) and "your library stays" in _says(dialog) and _in_window(dialog)
    _button(dialog, "Start over…").invoke()
    assert app.asked == [True] and not dialog.winfo_exists()
    # A key made and lost is not: its password makes it again, nothing else
    node_identity.write_account(folder, {**node_identity.read_account(folder), "pubkey": "ab" * 32})
    app._ask_key_password()
    dialog = _dialog(app, "Finish your identity")
    assert "Password lost?" not in _says(dialog) and _in_window(dialog)
    dialog.destroy()


def test_the_key_of_the_account_before_is_let_go_and_never_laid(app, folder):
    old = node_identity.read_account(folder)
    assert app.make_key(old, LOST)
    late = app._birth.running["done"]
    second = node_identity.new_account("second", FOUND, source="wizard")
    node_identity.begin_account_anew(folder, second, old["account_id"])
    app._begun_anew(second, FOUND)
    assert app._birth.let == 1 and app._birth.running["username"] == "second"
    late(b"1" * 32)                                        # its end, too late to be stopped
    assert not (folder / "node_ed25519.key").exists()
    app._birth.running["done"](b"2" * 32)
    assert node_identity.pubkey_on_disk(folder) == node_identity.public_hex(node_identity.key_from_seed(b"2" * 32))
    for thread in threading.enumerate():
        if thread.name in ("account-anew-said", "key-born"):
            thread.join(20)
    assert app.told == [True, True]                        # the account, then its key


def _question(app, account):
    app._ask_another(node_identity.key_from_seed(b"1" * 32), None, account)
    dialog = _dialog(app, "Another identity")
    [body] = [c for c in dialog.winfo_children() if isinstance(c, ctk.CTkTextbox)]
    return dialog, lambda: body.get("1.0", "end").strip()


@pytest.mark.parametrize("pressed", ["Set up again", "Make a new identity"])
def test_a_question_about_an_account_started_over_meanwhile_says_so(app, folder, pressed):
    """Settings & Tools stays open beside the question: its key was made for
    an account that is gone, and the press ended in a traceback."""
    first = node_identity.read_account(folder)
    dialog, says = _question(app, first)
    second = node_identity.new_account("second", FOUND, source="wizard")
    node_identity.begin_account_anew(folder, second, first["account_id"])
    _button(dialog, pressed).invoke()
    assert says() == setup_words.ANEW_KEY_UNUSED and app.checks == []
    assert node_identity.read_account(folder) == second and not (folder / "node_ed25519.key").exists()
    _button(dialog, "Close").invoke()
    assert not dialog.winfo_exists()


def test_set_up_again_takes_back_an_account_that_never_had_a_key(app, folder):
    first = {**node_identity.read_account(folder), "pubkey": "ab" * 32}
    node_identity.write_account(folder, first)
    dialog, says = _question(app, first)
    _button(dialog, "Set up again").invoke()
    assert says() == setup_words.ANEW_HAD_KEY.format(username="first") and node_identity.read_account(folder) == first
    dialog.destroy()
    never = {**first, "pubkey": None}
    node_identity.write_account(folder, never)
    dialog, _ = _question(app, never)
    _button(dialog, "Set up again").invoke()
    assert node_identity.read_account(folder) is None and app.checks == [True] and not dialog.winfo_exists()


def test_the_tools_offer_it_while_the_key_never_was(root, folder, monkeypatch):
    from desktop import backup_task
    monkeypatch.setattr(backup_task, "backup_dir", lambda: folder, raising=False)
    begun = []

    def tools():
        return settings.SettingsDialog(root, {"ports": {}}, identity_ops={"begin_anew": lambda: begun.append(True)})
    dialog = tools()
    assert _in_window(dialog)
    _button(dialog, "Start over…").invoke()
    assert begun == [True] and not dialog.winfo_exists()
    node_identity.place_account_key(folder, node_identity.key_from_seed(b"1" * 32), node_identity.read_account(folder))
    dialog = tools()
    assert "Start over…" not in _says(dialog)
    dialog.destroy()
