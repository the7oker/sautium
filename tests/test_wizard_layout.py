"""The first-run wizard keeps its buttons in the window (B-202, WIZARD-WORDS-1).

The window is a fixed 640 × 680. Its content used to be packed before the
navigation with expand=True, so a step taller than the room — the account
page with a password typed: the meter, the keep box, what it makes, Confirm —
squeezed Back and Next out of the window (703 px asked of 602 on Linux; the
owner's Mac the same day). The navigation is packed first at the bottom now,
and a step scrolls. Built here at the window's size, step by step and in
every state that grows a step, with every ⓘ unfolded: Back and Next mapped
and inside the window, a step's error and the installation's report in the
status row above them, never scrolled away; the scrollbar drawn only while a
step is taller than its room. The summary says an email is not verified yet,
where to verify it, and names the provider picked.

Needs customtkinter and a display (Xvfb on Linux): the lab image has neither,
so it runs where the launcher's own requirements are installed — the record
says where it ran. Another customtkinter than theirs is refused by name:
customtkinter 6 presses a button as the mouse lets go, 5 as it goes down, and
the double-click's test was red under a 6 that a plain `pip install` had
brought, on every tree.
"""

import json
import os
import sys
import types
from pathlib import Path

import pytest
from packaging.requirements import Requirement

# The lab image has neither Tk nor customtkinter: skipped there, by name
tkinter = pytest.importorskip("tkinter")
ctk = pytest.importorskip("customtkinter")

if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
    pytest.skip("no display", allow_module_level=True)

[PINNED] = [Requirement(line) for line in (Path(__file__).resolve().parent.parent / "desktop" / "requirements.txt")
            .read_text(encoding="utf-8").splitlines() if line.startswith("customtkinter")]
if ctk.__version__ not in PINNED.specifier:
    pytest.fail(f"customtkinter {ctk.__version__} here, the launcher's is {PINNED} (desktop/requirements.txt): "
                "what these tests say of the window would be another toolkit's", pytrace=False)

from desktop import setup_words  # noqa: E402
from tests.power_cut import PowerCut  # noqa: E402

HW = types.SimpleNamespace(name="standard", ml_available=True, device="cpu", accel_name=None, accel_gb=0,
                           ram_gb=16, cores=8)


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    for folder in ("XDG_DATA_HOME", "LOCALAPPDATA", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(folder, str(tmp_path))
    from desktop import wizard as wz
    monkeypatch.setattr(wz, "detect_hardware_profile", lambda: HW)
    # The agents' installs are this machine's: each state is the test's
    monkeypatch.setattr(wz.SetupWizard, "_claude_state", lambda self: self._test_state)
    monkeypatch.setattr(wz.SetupWizard, "_codex_state", lambda self: self._test_state)
    monkeypatch.setattr(wz.SetupWizard, "_test_state", "claude_missing", raising=False)
    try:
        root = ctk.CTk()
    except tkinter.TclError as e:
        pytest.skip(f"no display: {e}")
    root.geometry("1x1+0+0")
    root.make_key = lambda *a: None
    w = wz.SetupWizard(root)
    w.geometry("640x680+0+0")
    yield w
    w.destroy()
    root.destroy()


def _settle(w):
    for _ in range(4):
        w.update_idletasks()
        w.update()


def _inside(w, widget) -> bool:
    _settle(w)
    top, bottom = w.winfo_rooty(), w.winfo_rooty() + w.winfo_height()
    return (bool(widget.winfo_ismapped()) and widget.winfo_height() > 1
            and top <= widget.winfo_rooty() and widget.winfo_rooty() + widget.winfo_height() <= bottom)


def _nav_in_window(w, what):
    assert _inside(w, w.btn_next), f"Next out of the window: {what}"
    assert _inside(w, w.btn_back), f"Back out of the window: {what}"


def _goto(w, name):
    w.current_step = [s.__name__ for s in w.steps].index(name)
    w._show_step()


def _open_every_info(widget) -> int:
    opened = 0
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkButton) and child.cget("text") == "ⓘ" and child.winfo_manager():
            child.invoke()
            opened += 1
        opened += _open_every_info(child)
    return opened


def _texts(widget) -> list:
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkLabel):
            out.append(child.cget("text"))
        out += _texts(child)
    return out


def _type_account(w, password="Summer2024!"):
    _settle(w)
    w._account_user.insert(0, "owner")
    w._account_email.insert(0, "owner@example.org")
    w._account_pass.insert(0, password)
    w._account_pass2.insert(0, password)
    # A key released in the field, as typing does (it must hold the focus)
    w._account_pass._entry.focus_force()
    _settle(w)
    w._account_pass._entry.event_generate("<KeyRelease>", keysym="x", when="now")
    w._account_measure()


def _summary(w, provider="none", email="owner@example.org"):
    w._account = {"username": "owner", "password": "", "anonymous": True, "email": email}
    w.config["provider"] = provider
    _goto(w, "_step_summary")


def test_every_step_keeps_its_buttons_in_the_window_with_every_info_open(wizard):
    w = wizard
    # The first step, built before the window was ever on screen, fits: no bar
    _settle(w)
    assert not w.content_frame._scrollbar.winfo_ismapped()
    for name in ("_step_welcome", "_step_account", "_step_provider", "_step_catalog"):
        _goto(w, name)
        _nav_in_window(w, name)
        assert _open_every_info(w.content_frame), name
        _nav_in_window(w, f"{name}, every ⓘ open")
    _summary(w)
    _nav_in_window(w, "summary")
    _open_every_info(w.content_frame)
    _nav_in_window(w, "summary, every ⓘ open")


def test_the_account_page_typed_scrolls_and_keeps_its_buttons(wizard):
    """The page of B-202: a password in the word zone (the keep box), what
    it makes, Confirm, an email — then every ⓘ open, far taller than the
    room: the step scrolls, its bar drawn; Next stays."""
    w = wizard
    _goto(w, "_step_account")
    _type_account(w)
    _settle(w)
    assert w._account_pass2.winfo_ismapped()
    _nav_in_window(w, "account typed")
    _open_every_info(w.content_frame)
    _settle(w)
    canvas = w.content_frame._parent_canvas
    assert w.content_frame.winfo_reqheight() > canvas.winfo_height()
    assert w.content_frame._scrollbar.winfo_ismapped()
    _nav_in_window(w, "account typed, every ⓘ open")
    # the next step starts at its top, its bar gone while it fits
    _goto(w, "_step_catalog")
    _settle(w)
    assert canvas.yview()[0] == 0.0
    assert not w.content_frame._scrollbar.winfo_ismapped()


def test_the_catalogue_is_ticked_only_where_the_disk_holds_the_first_run_too(wizard, monkeypatch):
    """B-556: 38 GB free took the catalogue's 33 beforehand (42 now), and the
    model stack its own beside it — one of the two met a full disk. The step still
    offers what fits alone; the tick is the person's. A machine too small for
    such a database has none ticked."""
    from desktop import locks
    w = wizard
    monkeypatch.setattr(locks, "stage2_disk_bytes", lambda variant, tier: 13_200_000_000)

    def ticked(free, fitted=16, usable=16):
        monkeypatch.setattr(w, "_free_gb", lambda: free)
        monkeypatch.setattr(w, "_hw", types.SimpleNamespace(**{**vars(HW), "ram_gb": usable}))
        monkeypatch.setattr(w, "_fitted_gib", fitted)
        _goto(w, "_step_catalog")
        return bool(w._mb_dump_var.get()), bool(w._lb_dump_var.get())
    assert [ticked(free) for free in (20, 38, 55.9, 56.1, 60.9, 61.1)] == [
        (False, False), (False, False), (False, False), (True, False), (True, False), (True, True)]
    assert ticked(500, fitted=6, usable=5.9) == (False, False)
    # An 8 GB laptop is one, whatever Windows has of it
    assert ticked(500, fitted=8, usable=5.9) == ticked(500, fitted=None) == (True, True)


def test_a_step_s_error_stands_above_the_buttons_never_scrolled_away(wizard):
    w = wizard
    _goto(w, "_step_account")
    _type_account(w, password="hunter2")
    assert not w._validate_step()
    assert _inside(w, w._error) and "One GPU would find this password" in w._error.cget("text")
    assert w._error.winfo_rooty() < w.btn_next.winfo_rooty()
    _nav_in_window(w, "account refused")
    _goto(w, "_step_catalog")
    _settle(w)
    assert not w.status_frame.winfo_ismapped()


@pytest.mark.parametrize("state", ["node_missing", "claude_missing", "not_authed"])
@pytest.mark.parametrize("provider", ["claude_code", "codex"])
def test_the_provider_step_in_each_agent_state_keeps_its_buttons(wizard, provider, state):
    w = wizard
    w._test_state = state
    _goto(w, "_step_provider")
    w._provider_var.set(provider)
    w._update_provider_fields()
    _nav_in_window(w, f"{provider} {state}")
    w._say_error("Finish Claude setup above (or pick another provider).")
    _nav_in_window(w, f"{provider} {state} with its error")


def _buttons(widget) -> list:
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkButton) and child.winfo_manager():
            out.append(child.cget("text"))
        out += _buttons(child)
    return out


@pytest.mark.parametrize("fetches", [True, False])
@pytest.mark.parametrize("provider,name", [("claude_code", "Claude Code"), ("codex", "Codex")])
def test_the_node_panel_offers_the_download_only_where_sautium_fetches_node(
        wizard, monkeypatch, provider, name, fetches):
    """Windows and a Mac: the panel offers nodejs.org's build. A Linux
    launcher, where Sautium fetches none (db_init.fetches_node), says to
    install it with the package manager, with no download to press."""
    from desktop import db_init
    monkeypatch.setattr(db_init, "IS_MACOS", fetches)
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    w = wizard
    w._test_state = "node_missing"
    _goto(w, "_step_provider")
    w._provider_var.set(provider)
    w._update_provider_fields()
    _settle(w)
    texts, buttons = _texts(w._provider_fields_frame), _buttons(w._provider_fields_frame)
    linux = (f"{name} needs Node.js 18 or later, which the computer Sautium runs on does not have. "
             "Install it there with your package manager, then tap Refresh.")
    if fetches:
        assert "Sautium downloads it from nodejs.org — about 27 MB." in texts and linux not in texts
        assert buttons == ["Install Node.js", "Refresh"]
    else:
        assert linux in texts and not any("nodejs.org" in t for t in texts)
        assert buttons == ["Refresh"]
    _nav_in_window(w, f"{provider} node_missing, fetches={fetches}")


def test_a_failed_installation_keeps_its_report_in_sight(wizard):
    w = wizard
    _summary(w)
    _open_every_info(w.content_frame)
    w._status(w._progress_label, True, anchor="w")
    w._progress_label.configure(text="Error: " + "a long error from the installation " * 6, text_color="red")
    w._offer_report("boom")
    assert _inside(w, w._report_button) and _inside(w, w._progress_label)
    _nav_in_window(w, "summary failed")


def test_the_installations_bar_spans_the_buttons_row(wizard, monkeypatch):
    """The owner's word of 2026-12-22: a bar of its own fixed width stood in
    the middle under a text that starts at the left edge. It runs from Back's
    left edge to Start's right one, whatever the window's width."""
    from desktop import wizard as wz
    w = wizard
    _summary(w)
    monkeypatch.setattr(wz, "save_config", lambda config: None)
    monkeypatch.setattr(wz, "threading", types.SimpleNamespace(
        Thread=lambda **kw: types.SimpleNamespace(start=lambda: None)))        # the installation itself
    w._finish()
    w._progress_label.configure(text="Downloading deno…")
    for width in (640, 800):
        w.geometry(f"{width}x680")
        _settle(w)
        bar, back, start = w._progress_bar, w.btn_back, w.btn_next
        assert _inside(w, bar)
        assert bar.winfo_rootx() == back.winfo_rootx() == w._progress_label.winfo_rootx()
        assert bar.winfo_rootx() + bar.winfo_width() == start.winfo_rootx() + start.winfo_width()


def test_the_summary_says_where_to_verify_an_email_and_names_the_provider(wizard):
    """B-203: the wizard verifies no address, so an address typed is said as
    not verified yet, with where and why to verify it, in sight (not behind
    ⓘ); F6: a Codex pick is named, not printed raw."""
    w = wizard
    _summary(w, provider="codex")
    said = _texts(w.content_frame)
    assert "owner@example.org — not verified yet" in said
    assert setup_words.EMAIL_SUMMARY in said
    assert "OpenAI Codex" in said and "codex" not in said
    _summary(w, email="")
    assert not any("verified" in t for t in _texts(w.content_frame))


MANIFEST = {"node": {"username": "owner"}, "created_at": "2026-12-01T00:00:00Z",
            "database": {"tables": {"media_files": 1200, "tracks": 1100, "listening_history": 30}}}


@pytest.mark.parametrize("brought, says", [
    (None, "owner — any device with the password"),
    ({}, "This machine is owner#AAAA-BBBB-CCCC now."),
    ({"path": "/b.sbk", "manifest": MANIFEST},
     "This machine is owner#AAAA-BBBB-CCCC; restoring owner · 2026-12-01 · 1,200 files · 1,100 tracks · 30 listens"),
], ids=["an account", "an identity file", "an identity file and its backup"])
def test_the_summary_is_drawn_for_every_way_in(wizard, brought, says):
    """An identity brought by its file has no typed name: the page read one,
    and the set-up ended there, its button without a word (until
    2026-12-23)."""
    w = wizard
    if brought is None:
        w._account = {"username": "owner", "password": "x", "anonymous": False, "email": ""}
    else:
        w._restore = {"identity": {"invite_code": "owner#AAAA-BBBB-CCCC", "public_key_hex": "ab" * 32}, **brought}
        _goto(w, "_step_account")
        assert w._validate_step()
    _goto(w, "_step_summary")
    assert says in _texts(w.content_frame)
    assert w.btn_next.cget("text") == "Start"
    _nav_in_window(w, says)


@pytest.fixture
def set_up(wizard, monkeypatch):
    """The wizard on its last step with its installation run at once:
    `answers`, what each try at the database gives; `made`, what each try was
    made with; `saved`, the settings file."""
    from desktop import config_manager, db_init, restore
    from desktop import wizard as wz
    from desktop.p2p import birth_cert
    it = types.SimpleNamespace(w=wizard, answers=[], made=[], began=[], done=[],
                               saved=lambda: json.loads(config_manager.get_config_path().read_text(encoding="utf-8")))
    monkeypatch.setattr(wz, "threading", types.SimpleNamespace(
        Thread=lambda target, **kw: types.SimpleNamespace(start=target)))
    monkeypatch.setattr(db_init, "ensure_media_tools", lambda progress: {})
    monkeypatch.setattr(db_init, "stop_postgres", lambda: True)
    monkeypatch.setattr(birth_cert, "ensure_certificate", lambda: object())
    monkeypatch.setattr(wizard, "_make_account", lambda account, progress: it.made.append(account))

    def full_init(*args, **kw):
        it.began.append(wizard._installing)
        wizard._on_close()                      # the X while it works: nothing
        if (answer := it.answers.pop(0)) is not None:
            raise answer
    monkeypatch.setattr(db_init, "full_init", full_init)
    monkeypatch.setattr(restore, "restore_launcher_node",
                        lambda path, **kw: it.made.append(path) or {"fit": {"notes": []}})
    monkeypatch.setattr(wizard, "_init_complete", lambda: it.done.append(1))
    return it


NO_NETWORK = RuntimeError("PostgreSQL did not download: check the internet connection, then press Try Again.")
WAYS_IN = pytest.mark.parametrize("backup", [None, "b.sbk"], ids=["an account", "a restore"])


def _choose(w, backup) -> object:
    """The account step answered; what each try is to be made with."""
    if backup:
        w._restore = {"identity": {"invite_code": "owner#AAAA-BBBB-CCCC", "public_key_hex": "ab" * 32},
                      "path": backup, "manifest": MANIFEST}
    _goto(w, "_step_account")
    if not backup:
        _type_account(w, "correct horse battery staple crane")
        w._account_keep.set(True)
    w._go_next()
    assert w._step_name() == "_step_provider"
    _goto(w, "_step_summary")
    return backup or w._account


def _failed(w) -> None:
    _settle(w)
    w._drain_ui_queue()
    assert w._progress_label.cget("text") == f"Error: {NO_NETWORK}"
    assert (w.btn_next.cget("text"), w.btn_next.cget("state"), w.btn_back.cget("state")) == (
        "Try Again", "normal", "normal")
    _nav_in_window(w, "the installation failed")


@WAYS_IN
def test_a_set_up_that_failed_is_tried_again_by_the_same_button(set_up, backup):
    """Start stayed grey for good (until 2026-12-23), and the second launcher
    a person starts only brings this window forward."""
    w = set_up.w
    chosen = _choose(w, backup)
    set_up.answers = [NO_NETWORK, None]
    w.btn_next.invoke()
    _failed(w)
    assert set_up.saved()["restore_pending"] == (backup or "")
    w.btn_next.invoke()
    w._drain_ui_queue()
    assert set_up.done == [1] and set_up.began == [True, True]
    assert set_up.made == ([chosen] if backup else [chosen, chosen])
    assert set_up.saved()["restore_pending"] == "" and not w._report_row.winfo_manager()


def test_neither_the_settings_nor_a_support_report_holds_the_answer_after_a_failed_step(set_up, monkeypatch):
    """The account stays in the wizard between two tries: a file under the
    data folder outlives the window, and a report is sent to somebody."""
    from desktop import config_manager, diag_bundle, utils
    w, password = set_up.w, "correct horse battery staple crane"
    collected = []

    def facts(sources):
        collected.append(repr(sources))
        return {}
    monkeypatch.setattr(utils, "show_in_file_manager", lambda path: None)
    monkeypatch.setattr(diag_bundle, "launcher_sources", lambda config, *a, **kw: json.dumps(config, default=str))
    monkeypatch.setattr(diag_bundle, "system_facts", facts)
    _choose(w, None)
    assert w._account["password"] == password           # it was typed, and the next try has it
    set_up.answers = [NO_NETWORK]
    w.btn_next.invoke()
    _failed(w)
    w._report_button.invoke()
    w._drain_ui_queue()
    folder = config_manager.get_data_dir()
    [report] = (folder / "reports").iterdir()
    assert str(NO_NETWORK) in report.read_text(encoding="utf-8")
    settings = config_manager.get_config_path()
    for said in (settings.read_text(encoding="utf-8"), report.read_text(encoding="utf-8"), *collected):
        assert password not in said and "_account" not in said
    written = [p for p in (*folder.rglob("*"), *settings.parent.rglob("*")) if p.is_file()]
    assert settings in written and not [p for p in written if password.encode() in p.read_bytes()]


@pytest.mark.parametrize("password", ["correct horse battery staple crane", ""], ids=["a password", "a random key"])
def test_an_address_corrected_after_a_failed_step_is_the_accounts(tmp_path, monkeypatch, password):
    """The second try took the first one's account for the same, and kept the
    mistyped address the summary no longer showed."""
    from desktop import node_identity
    from desktop.p2p import birth_cert
    if password:
        pytest.importorskip("argon2")
    from desktop.wizard import SetupWizard
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setattr(birth_cert, "ensure_certificate", lambda: object())
    window = types.SimpleNamespace(ui_call=lambda fn: None,         # its key, made in the background: not here
                                   master=types.SimpleNamespace(_birth=types.SimpleNamespace(state=lambda: None)))
    typed = {"username": "owner", "password": password, "anonymous": not password, "email": "owner@exmaple.org"}
    SetupWizard._make_account(window, typed, lambda words: None)
    first = node_identity.read_account(node_identity._identity_dir())
    SetupWizard._make_account(window, {**typed, "email": "owner@example.org"}, lambda words: None)
    folder = node_identity._identity_dir()
    assert node_identity.read_account(folder) == {**first, "email": "owner@example.org"}
    if not password:
        said = node_identity.get_account_info()
        assert (said["email"], said["email_verified"]) == ("owner@example.org", False)
        assert list(folder.glob("replaced-*")) == []                # the same key


@WAYS_IN
def test_a_set_up_that_failed_is_gone_through_again(set_up, backup):
    """Back, Next and Start: the summary names the same account, and the try
    is made with it."""
    w = set_up.w
    chosen = _choose(w, backup)
    set_up.answers = [NO_NETWORK, None]
    w.btn_next.invoke()
    _failed(w)
    w.btn_back.invoke()
    assert w._step_name() == "_step_catalog" and w.btn_next.cget("text") == "Next"
    w.btn_next.invoke()
    said = " ".join(_texts(w.content_frame))
    assert ("restoring owner" if backup else "owner — any device with the password") in said
    assert w.btn_next.cget("text") == "Start"
    w.btn_next.invoke()
    w._drain_ui_queue()
    assert set_up.done == [1] and set_up.made[-1] == chosen


@WAYS_IN
def test_a_set_up_that_failed_closes_and_the_next_start_goes_on(set_up, backup, monkeypatch):
    """The X did nothing (until 2026-12-23). The next start is the launcher's,
    which makes the same installation: the settings are saved, a restore still
    owed among them, and never the password."""
    from desktop import config_manager, launcher, restore
    w, closed, offered = set_up.w, [], []
    _choose(w, backup)
    set_up.answers = [NO_NETWORK]
    w.btn_next.invoke()
    _failed(w)
    with monkeypatch.context() as patched:
        patched.setattr(w, "destroy", lambda: closed.append("the set-up"))
        patched.setattr(w.master, "destroy", lambda: closed.append("the launcher"))
        w._on_close()
    assert closed == ["the set-up", "the launcher"]

    assert "correct horse" not in config_manager.get_config_path().read_text(encoding="utf-8")
    config = config_manager.load_config()
    assert config["first_run_complete"]
    monkeypatch.setattr(restore, "RestoreDialog", lambda parent, **kw: offered.append(str(kw["unfinished"])))
    next_start = types.SimpleNamespace(config=config, _restore_offered=False, _restore_from_backup=None,
                                       _forget_unfinished_restore=None)
    launcher.LauncherApp._offer_unfinished_restore(next_start)
    assert offered == ([backup] if backup else [])


def test_a_restore_that_did_not_finish_is_kept_until_it_did(wizard, monkeypatch, tmp_path):
    """"First run done" is saved before the restore: one that failed, or the
    app closed under it, was forgotten by the next start (until 2026-12-23)."""
    from desktop import db_init, restore, wizard as wz
    from desktop.p2p import birth_cert
    w, saved = wizard, []
    monkeypatch.setattr(wz, "save_config", lambda config: saved.append(config["restore_pending"]))
    monkeypatch.setattr(wz, "threading", types.SimpleNamespace(
        Thread=lambda target, **kw: types.SimpleNamespace(start=target)))
    monkeypatch.setattr(db_init, "ensure_media_tools", lambda progress: {})
    monkeypatch.setattr(db_init, "full_init", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "stop_postgres", lambda: True)
    monkeypatch.setattr(birth_cert, "ensure_certificate", lambda: object())
    answers = [OSError(28, "No space left on device"), {"fit": {"notes": []}}]

    def restored(path, **kw):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(restore, "restore_launcher_node", restored)
    backup = tmp_path / "b.sbk"
    w._restore = {"identity": {"invite_code": "owner#AAAA-BBBB-CCCC"}, "path": backup, "manifest": MANIFEST}
    for left in (str(backup), ""):
        w._account = {"restore": True}
        _goto(w, "_step_summary")
        w._finish()
        assert saved[-1] == w.config["restore_pending"] == left
    assert saved == [str(backup)] * 4 + [""]        # the settings and "first run done" of two tries, the restore's end


CUTS = ["the settings saved", "the account made", "the account written", "the key placed", "told", "the media tools",
        "the birth certificate", "the database"]


@pytest.mark.parametrize("password", ["correct horse battery staple crane", ""], ids=["a password", "a random key"])
@pytest.mark.parametrize("at", CUTS)
def test_a_cut_after_start_never_leaves_a_first_run_done_without_its_account(wizard, monkeypatch, at, password):
    """The first run was called done as Start was pressed, and the account
    written after the media tools were fetched, minutes later on a slow line:
    a power cut or a kill in between, and the next start asked nothing and
    made itself a random identity (until 2026-12-29)."""
    if password:
        pytest.importorskip("argon2")
    from desktop import config_manager, db_init, node_identity
    from desktop import wizard as wz
    from desktop.p2p import birth_cert
    w = wizard
    w.master._birth = types.SimpleNamespace(state=lambda: None)
    monkeypatch.setattr(wz, "threading", types.SimpleNamespace(
        Thread=lambda target, **kw: types.SimpleNamespace(start=target)))
    monkeypatch.setattr(w, "_init_complete", lambda: None)
    steps = []

    def cut_after(where, name, step, does=None):
        real = does or getattr(where, name)

        def done(*args, **kw):
            answer = real(*args, **kw)
            steps.append(step)
            if step == at and steps.count(step) == 1:
                raise PowerCut(step)
            return answer
        monkeypatch.setattr(where, name, done)
    cut_after(wz, "save_config", "the settings saved")
    cut_after(node_identity, "new_account", "the account made")
    cut_after(node_identity, "write_account", "the account written")
    cut_after(node_identity, "place_account_key", "the key placed")
    cut_after(w, "_first_run_told", "told")
    cut_after(db_init, "ensure_media_tools", "the media tools", lambda progress: {})
    cut_after(birth_cert, "ensure_certificate", "the birth certificate", lambda: object())
    cut_after(db_init, "full_init", "the database", lambda *a, **k: None)

    w._account = {"username": "owner" if password else w._minted_username(), "password": password,
                  "anonymous": not password, "email": ""}
    _goto(w, "_step_summary")
    if password and at in ("the key placed", "the birth certificate"):
        w._finish()                         # the launcher's, in the background
        assert at not in steps
        return
    with pytest.raises(PowerCut):
        w._finish()

    def account():
        return node_identity.read_account(node_identity._identity_dir())
    told = config_manager.load_config()["first_run_complete"]
    assert told == (CUTS.index(at) >= CUTS.index("told"))
    if told:
        assert account()["username"] == w._account["username"] and node_identity.has_identity() == (not password)
        return
    # The next start asks again; the same is chosen
    w._minted = None
    w._account = {**w._account, "username": "owner" if password else w._minted_username()}
    left = account()
    w._finish()
    assert config_manager.load_config()["first_run_complete"] and account()["username"] == w._account["username"]
    if password:
        assert node_identity.signin_matches(account()["signin"], password)
    else:
        assert node_identity.has_identity() and (left is None or account()["username"] == left["username"])
        assert node_identity.get_account_info()["username"] == account()["username"]


def test_a_first_run_that_was_told_stays_so_at_another_try(set_up, monkeypatch):
    """The account is made and the database does not download; Back, another
    account, Start: refused, for the first one stands. The window closed there,
    the next start goes on with the first, and does not ask again what it can
    only refuse."""
    from desktop import node_identity
    from desktop import wizard as wz
    w = set_up.w
    monkeypatch.setattr(w, "_make_account", types.MethodType(wz.SetupWizard._make_account, w))
    w._account = {"username": w._minted_username(), "password": "", "anonymous": True, "email": ""}
    _goto(w, "_step_summary")
    set_up.answers = [NO_NETWORK]
    w.btn_next.invoke()
    _failed(w)
    first = node_identity.get_account_info()["username"]
    assert set_up.saved()["first_run_complete"] is True
    w._account = {"username": "another", "password": "correct horse battery staple crane", "anonymous": False,
                  "email": ""}
    w.btn_next.invoke()
    w._drain_ui_queue()
    assert f"This machine holds the identity {first} already" in w._progress_label.cget("text")
    assert set_up.saved()["first_run_complete"] is True


def test_a_settings_file_that_cannot_be_written_after_the_account_is_said(set_up, monkeypatch):
    from desktop import wizard as wz
    from desktop.config_manager import SettingsError
    w = set_up.w
    _choose(w, None)
    real, tries = wz.save_config, []

    def full_disk(config):
        tries.append(config["first_run_complete"])
        if len(tries) == 2:
            raise SettingsError("The settings were not saved: the disk is full.")
        real(config)
    monkeypatch.setattr(wz, "save_config", full_disk)
    w.btn_next.invoke()
    w._drain_ui_queue()
    assert w._progress_label.cget("text") == "Error: The settings were not saved: the disk is full."
    assert tries == [False, True] and set_up.saved()["first_run_complete"] is False
    assert set_up.began == []
    set_up.answers = [None]
    w.btn_next.invoke()                                 # Try Again
    w._drain_ui_queue()
    assert set_up.done == [1] and set_up.saved()["first_run_complete"] is True


def test_an_unfinished_restore_is_offered_with_its_file(wizard, tmp_path):
    from desktop.restore import RestoreDialog
    gone, left = tmp_path / "gone.sbk", []
    dialog = RestoreDialog(wizard, on_ready=None, confirm_replace=True, unfinished=gone,
                           on_leave=lambda: left.append(1))
    said = _texts(dialog)
    assert "gone.sbk" in said and any(t.startswith("The backup you chose in the set-up was not restored.") for t in said)
    assert dialog._status.cget("text_color") == "#ef4444" and dialog._status.cget("text")       # why it does not open
    assert dialog._btn_go.cget("state") == "disabled"
    dialog._leave()
    assert left == [1] and not dialog.winfo_exists()


def test_a_double_click_on_info_opens_it_once(wizard):
    """The second click of a double-click repeats the wish to open (the Web
    UI's e.detail > 1): the ⓘ stays open."""
    w = wizard
    _settle(w)
    button = next(c for c in _all(w.content_frame) if isinstance(c, ctk.CTkButton) and c.cget("text") == "ⓘ")
    for event in ("<ButtonPress-1>", "<ButtonRelease-1>", "<ButtonPress-1>", "<ButtonRelease-1>"):
        button._canvas.event_generate(event, x=5, y=5, when="now")
    _settle(w)
    opened = [c for c in _all(w.content_frame) if isinstance(c, ctk.CTkLabel) and c.winfo_ismapped()
              and c.cget("text").startswith("Search your music by sound")]
    assert len(opened) == 1


def _all(widget) -> list:
    out = []
    for child in widget.winfo_children():
        out += [child] + _all(child)
    return out


def _welcome(wizard, monkeypatch, fitted, **hw) -> list:
    """The first step's texts on a machine of `hw` with `fitted` GiB in it,
    every ⓘ open."""
    from desktop import machine_tier
    from desktop import wizard as wz
    monkeypatch.setattr(machine_tier, "installed_memory_gib", lambda: fitted)
    monkeypatch.setattr(wz, "detect_hardware_profile",
                        lambda: types.SimpleNamespace(**{**vars(HW), "name": "lite", **hw}))
    w = wz.SetupWizard(wizard.master)
    w.geometry("640x680+0+0")
    try:
        _settle(w)
        assert _open_every_info(w.content_frame)
        _nav_in_window(w, "welcome, every ⓘ open")
        monkeypatch.setattr(wz, "save_config", lambda config: None)
        monkeypatch.setattr(wz.threading, "Thread", lambda **kw: types.SimpleNamespace(start=lambda: None))
        said = _texts(w.content_frame)
        w._finish()
        return said + [w.config["birth_preset"]]
    finally:
        w.destroy()


def test_a_machine_with_too_little_memory_is_told_its_models_are_off(wizard, monkeypatch):
    """The owner's words (2026-12-22), a row of the first step on such a
    machine alone; the disk's and the first run's figures are without the
    models, and the node is born with the switch off. A Mac no model exists
    for has its own row."""
    said = _welcome(wizard, monkeypatch, fitted=4.0, ram_gb=4.0)
    at = said.index("AI models:")
    assert said[at + 1] == "Off: this computer has under 8 GB of memory"
    assert ("The models need 8 GB of memory or more. Your library, playback and streaming work without them, "
            "and sound analysis comes from other Sautium nodes. You can turn them on later in "
            "More › This machine.") in said
    assert any(t.startswith("~1 GB to install") for t in said)
    everything = " ".join(t for t in said if "The models need" not in t)
    assert "Audio analysis runs locally" not in everything and "The AI models (about" not in everything
    assert said[-1] == "models_off"

    for hw in ({"fitted": 8.0, "ram_gb": 5.9}, {"fitted": 4.0, "ram_gb": 4.0, "ml_available": False}):
        said = _welcome(wizard, monkeypatch, **hw)
        assert "AI models:" not in said and said[-1] == ""
