"""
First-run setup wizard for Sautium.

A multi-step customtkinter wizard that collects:
1. Welcome — the detected hardware profile, disk and first-run expectations
2. Identity — account name and password (or a restore from a backup)
3. AI provider — Claude Code / Codex sign-in, an API key, or none
4. Last.fm — scrobbling and enrichment (optional)
5. Music catalogue — the MusicBrainz and ListenBrainz dumps (optional)
6. Summary + initialization
"""

import logging
import os
import queue
import secrets
import shutil
import sys
import threading
import webbrowser
from typing import Optional

import tkinter

import customtkinter as ctk

from desktop import password_strength, setup_words
from desktop.agent_login import (
    AgentLogin,
    claude_login_command,
    codex_login_command,
    native_popen_kwargs,
)
from desktop.config_manager import get_data_dir, load_config, save_config
from desktop.utils import (
    PROFILE_DISPLAY_NAMES,
    SITE_URL,
    claude_auth_verified,
    claude_authenticated,
    codex_auth_verified,
    codex_authenticated,
    detect_hardware_profile,
    detect_node_version,
    get_claude_executable,
    get_codex_executable,
    install_claude_runtime,
    install_codex_runtime,
)

logger = logging.getLogger(__name__)

# The text colours the steps share: a hint, a warning a person must not miss,
# a refusal
DIM = "gray"
WARN = "#E8B06F"
REFUSED = "#C1564E"
# The prose column of a step's fields: the 600 px content frame less its
# scrollbar and the column's margins (Tk wraps at a pixel column)
WRAP = 480


def _link_button(parent, text: str, url: str) -> ctk.CTkButton:
    return ctk.CTkButton(
        parent, text=text, width=140,
        command=lambda: webbrowser.open(url),
        fg_color="transparent", border_width=1,
    )


class Info:
    """ⓘ at the end of a sentence: the rest of what it says, unfolded under
    it by a click (or Space / Return once it has the focus) and folded back by
    the next (WIZARD-WORDS-1 §4). `place(more)` puts the unfolded text where
    the sentence's container lays it out — pack or grid — and `reveal(more)`
    scrolls the step to it."""

    def __init__(self, button_master, more_master, text: str, place, reveal, wraplength: int = WRAP):
        self.more = ctk.CTkLabel(more_master, text=text, text_color=DIM, anchor="w", justify="left",
                                 height=0, wraplength=wraplength, font=ctk.CTkFont(size=12))
        self.button = ctk.CTkButton(button_master, text="ⓘ", width=24, height=22, fg_color="transparent",
                                    hover_color=("gray80", "gray25"), text_color=("gray30", "gray70"),
                                    border_width=0, border_color=("gray40", "gray60"),
                                    font=ctk.CTkFont(size=15), command=self.toggle)
        self.button.pack(side="left", padx=(4, 0), anchor="n")
        self._place, self._reveal = place, reveal
        self.shown = False
        # A customtkinter button is a canvas in a frame and takes no focus:
        # the frame takes it, shows that it has it, and answers a button's keys
        tkinter.Frame.configure(self.button, takefocus=1)
        for key in ("<space>", "<Return>"):
            tkinter.Misc.bind(self.button, key, lambda _e: self.toggle())
        # The second click of a double-click repeats the wish to open: a
        # double-click binding is the more specific one, so that press is its
        # and not the button's (Tk picks one binding per event and tag)
        self.button.bind("<Double-Button-1>", lambda _e: "break")
        tkinter.Misc.bind(self.button, "<FocusIn>", lambda _e: self.button.configure(border_width=1))
        tkinter.Misc.bind(self.button, "<FocusOut>", lambda _e: self.button.configure(border_width=0))

    def toggle(self):
        self.shown = not self.shown
        if self.shown:
            self._place(self.more)
            self._reveal(self.more)
        else:
            self._fold()

    def offer(self, on: bool, text: Optional[str] = None):
        """The ⓘ shown, or not where its sentence has nothing more now — then
        folded; `text` replaces what it unfolds."""
        if text is not None:
            self.more.configure(text=text)
        if on and not self.button.winfo_manager():
            self.button.pack(side="left", padx=(4, 0), anchor="n")
        elif not on:
            self.button.pack_forget()
            if self.shown:
                self.shown = False
                self._fold()

    def _fold(self):
        if self.more.winfo_manager() == "grid":
            self.more.grid_remove()
        else:
            self.more.pack_forget()


class _StepFrame(ctk.CTkScrollableFrame):
    """A step's content. It scrolls when it is taller than the window, so
    nothing a step says can push the navigation out (B-202), and its bar is
    drawn only then — customtkinter 5 draws it always. The canvas and the bar
    are the pinned customtkinter's own (desktop/requirements.txt, < 6)."""

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        # Hidden from the start and judged only once the canvas is on screen:
        # a bar gridded and removed again before its window was first mapped
        # stayed drawn (Tk 8.6 under X)
        self._scrollbar.grid_remove()
        self.bind("<Configure>", self._fit, add="+")
        self._parent_canvas.bind("<Configure>", self._fit, add="+")

    def _fit(self, _event=None):
        if not self._parent_canvas.winfo_ismapped():
            return
        if self.winfo_reqheight() > self._parent_canvas.winfo_height():
            self._scrollbar.grid()
        else:
            self._scrollbar.grid_remove()

    def top(self):
        self._parent_canvas.yview_moveto(0)

    def reveal(self, widget):
        """Scroll so that `widget`, just unfolded, is in view."""
        self.update_idletasks()
        total = max(self.winfo_height(), 1)
        seen = self._parent_canvas.winfo_height()
        first = self._parent_canvas.yview()[0] * total
        y = widget.winfo_rooty() - self.winfo_rooty()
        bottom = y + widget.winfo_height()
        if bottom > first + seen:
            self._parent_canvas.yview_moveto(min(y, bottom - seen) / total)
        elif y < first:
            self._parent_canvas.yview_moveto(y / total)


class SetupWizard(ctk.CTkToplevel):
    """First-run setup wizard."""

    def __init__(self, parent, on_complete=None):
        super().__init__(parent)

        self.title("Sautium - Setup")
        self.geometry("640x680")
        self.resizable(False, False)
        if sys.platform != "darwin":
            self.transient(parent)
        self.grab_set()
        self.lift()
        self.focus_force()

        self.on_complete = on_complete
        self.config = load_config()
        # Cross-thread UI marshaling — mirrors LauncherApp.ui_call (Tcl is
        # apartment-threaded; after() from a worker thread deadlocks on macOS).
        self._ui_queue: queue.Queue = queue.Queue()
        self.after(100, self._drain_ui_queue)
        self.current_step = 0
        self.steps = [
            self._step_welcome,
            self._step_account,
            self._step_provider,
            self._step_lastfm,
            self._step_catalog,
            self._step_summary,
        ]

        # Detection results
        self._hw = detect_hardware_profile()
        # The name/password this node gets when the human types none — see
        # _minted_credentials.
        self._minted: Optional[dict] = None
        # "Restore from a backup…" on the identity step: {path, password,
        # manifest}. The account then comes from the file, and the restore
        # itself runs in _finish once the fresh cluster exists.
        self._restore: Optional[dict] = None
        # what the restore said it did not bring (node_backup.fit_to_machine),
        # shown by the launcher once its window is up
        self.restore_notes: list = []
        # What the database's set-up did that is said once after the wizard
        # (db_init.initialize_cluster: a data folder moved aside)
        self.start_notes: list = []
        # Claude Code state is computed on-demand via _claude_state()
        # because it can change during the wizard (install, sign-in).
        self._claude_install_thread: Optional[threading.Thread] = None
        self._node_install_thread: Optional[threading.Thread] = None
        # The headless sign-in in flight (desktop/agent_login.py); its
        # changes arrive through ui_call.
        self._claude_login: Optional[AgentLogin] = None
        # Live-probe verdict over stored credentials: None = not checked yet,
        # False = file exists but auth is dead (expired beyond refresh /
        # revoked). Presence of .credentials.json alone proves nothing.
        self._claude_verified: Optional[bool] = None
        self._claude_verify_thread: Optional[threading.Thread] = None
        # Codex mirror of the Claude state machine above.
        self._codex_install_thread: Optional[threading.Thread] = None
        self._codex_login: Optional[AgentLogin] = None
        self._codex_verified: Optional[bool] = None
        self._codex_verify_thread: Optional[threading.Thread] = None

        # Main container
        self.container = ctk.CTkFrame(self, fg_color="transparent")
        self.container.pack(fill="both", expand=True, padx=20, pady=20)

        # The navigation first, at the bottom: pack hands out the room in the
        # order it is asked, so the buttons are never what gives way (B-202)
        self.nav_frame = ctk.CTkFrame(self.container, fg_color="transparent")
        self.nav_frame.pack(side="bottom", fill="x", pady=(10, 0))

        self.btn_back = ctk.CTkButton(
            self.nav_frame, text="Back", width=100,
            command=self._go_back, state="disabled",
        )
        self.btn_back.pack(side="left")

        self.btn_next = ctk.CTkButton(
            self.nav_frame, text="Next", width=100,
            command=self._go_next,
        )
        self.btn_next.pack(side="right")

        # Step indicator
        self.step_label = ctk.CTkLabel(
            self.nav_frame, text="", text_color="gray",
        )
        self.step_label.pack(side="right", padx=20)

        # The step's content, which scrolls when it is taller than the window
        self.body = ctk.CTkFrame(self.container, fg_color="transparent")
        self.body.pack(fill="both", expand=True)
        self.content_frame = _StepFrame(self.body, fg_color="transparent")
        self.content_frame.pack(fill="both", expand=True)

        # Above the navigation and out of the scroll, packed only while it
        # says something: a step's error, the installation's progress, its
        # failure and the report for support — never scrolled out of sight
        self.status_frame = ctk.CTkFrame(self.container, fg_color="transparent")
        self._error = ctk.CTkLabel(self.status_frame, text="", text_color="red", height=0,
                                   wraplength=560, justify="left")
        self._progress_label = ctk.CTkLabel(self.status_frame, text="", text_color="gray", height=0,
                                            wraplength=560, justify="left")
        self._progress_bar = ctk.CTkProgressBar(self.status_frame, width=400)
        self._progress_bar.set(0)
        self._report_row = ctk.CTkFrame(self.status_frame, fg_color="transparent")
        self._report_button = ctk.CTkButton(
            self._report_row, text="Save Report for Support", width=220)
        self._report_button.pack(side="left")
        self._report_note = ctk.CTkLabel(
            self._report_row, text="", text_color="gray", font=ctk.CTkFont(size=12),
            wraplength=330, justify="left")
        self._report_note.pack(side="left", padx=(12, 0))

        # Show first step
        self._show_step()

        # Handle close
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _clear_content(self):
        for widget in self.content_frame.winfo_children():
            widget.destroy()

    def _status(self, widget, shown: bool, **pack):
        """A line of the status row shown or not; the row is packed while
        any of its lines is, between the step and the navigation."""
        if shown:
            if not widget.winfo_manager():
                widget.pack(**pack)
        else:
            widget.pack_forget()
        # its own lines: a CTkFrame's children include the canvas it paints on
        any_shown = any(w.winfo_manager() for w in (self._error, self._progress_label,
                                                     self._progress_bar, self._report_row))
        if any_shown and not self.status_frame.winfo_manager():
            self.status_frame.pack(side="bottom", fill="x", pady=(8, 0), before=self.body)
        elif not any_shown:
            self.status_frame.pack_forget()

    def _say_error(self, text: str):
        self._error.configure(text=text)
        self._status(self._error, bool(text), anchor="w")

    def _show_step(self):
        self._cancel_claude_login()
        self._cancel_codex_login()
        self._clear_content()
        self._say_error("")
        self._progress_label.configure(text="", text_color="gray")
        for line in (self._progress_label, self._progress_bar, self._report_row):
            self._status(line, False)
        self.content_frame.top()
        self.steps[self.current_step]()
        self.step_label.configure(
            text=f"Step {self.current_step + 1} of {len(self.steps)}"
        )
        self.btn_back.configure(
            state="normal" if self.current_step > 0 else "disabled"
        )

        is_last = self.current_step == len(self.steps) - 1
        self.btn_next.configure(text="Start" if is_last else "Next")

    def _sentence(self, parent, text: str, more: Optional[str] = None, color=DIM, size: int = 12,
                  wraplength: int = WRAP, **pack) -> tuple:
        """One sentence a person needs to act, packed in `parent`, and its ⓘ
        when there is more: the rest unfolds under it. → (label, Info|None)"""
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", **pack)
        label = ctk.CTkLabel(row, text=text, text_color=color, anchor="w", justify="left", height=0,
                             wraplength=wraplength, font=ctk.CTkFont(size=size))
        label.pack(side="left")
        info = None
        if more:
            info = Info(row, parent, more, lambda m: m.pack(fill="x", pady=(2, 6), after=row),
                        self.content_frame.reveal, wraplength=wraplength + 20)
        return label, info

    def _grid_sentence(self, fields, row: int, text: str, more: Optional[str] = None, color=DIM,
                       wraplength: int = WRAP, pady=(0, 8)) -> tuple:
        """As _sentence, in a grid column: the sentence at `row`, what its ⓘ
        unfolds at `row + 1`."""
        line = ctk.CTkFrame(fields, fg_color="transparent")
        line.grid(row=row, column=0, sticky="ew", pady=pady)
        label = ctk.CTkLabel(line, text=text, text_color=color, anchor="w", justify="left", height=0,
                             wraplength=wraplength, font=ctk.CTkFont(size=12))
        label.pack(side="left")
        info = None
        if more is not None:
            info = Info(line, fields, more,
                        lambda m: m.grid(row=row + 1, column=0, sticky="ew", pady=(0, 8)),
                        self.content_frame.reveal, wraplength=wraplength + 20)
        return label, info

    def _go_back(self):
        if self.current_step > 0:
            self.current_step -= 1
            self._show_step()

    def _go_next(self):
        # Validate current step
        if not self._validate_step():
            return

        if self.current_step < len(self.steps) - 1:
            self.current_step += 1
            self._show_step()
        else:
            self._finish()

    def ui_call(self, fn):
        """Thread-safe UI marshaling — see LauncherApp.ui_call for the why."""
        self._ui_queue.put(fn)

    def _drain_ui_queue(self):
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                logger.error("ui_call callback failed", exc_info=True)
        if self.winfo_exists():
            self.after(100, self._drain_ui_queue)

    def _step_name(self) -> str:
        """Which step we are on, by name. Positional indices used to decide this,
        so removing a step silently shifted every later step's save code onto
        the wrong screen."""
        return self.steps[self.current_step].__name__

    def _validate_step(self) -> bool:
        if self._step_name() == "_step_account":
            if self._restore:
                # The identity is here already, from its file; its backup,
                # if one was chosen, is restored once the database exists
                self.config["_account"] = {"restore": True}
                return True

            # Phase 1: account fields
            username = self._account_user.get().strip()
            password = self._account_pass.get()
            password2 = self._account_pass2.get()
            email = self._account_email.get().strip()

            # Persist values for re-render
            self._account_user_val = username
            self._account_pass_val = password
            self._account_pass2_val = password2
            self._account_email_val = email
            self._account_keep_val = self._account_keep.get()

            if email and "@" not in email:
                self._say_error("Invalid email address")
                return False

            if username:
                from desktop.node_identity import validate_new_username
                try:
                    validate_new_username(username)
                except ValueError as e:
                    self._say_error(str(e))
                    return False

            if password:
                if not username:
                    # A minted name is half of a pair nobody could ever
                    # retype on another device — the password would buy
                    # nothing.
                    self._say_error("Choose a nickname to go with the password")
                    return False
                # The edge every door holds (desktop/password_strength):
                # under an hour of one GPU refused, under a year kept only
                # on the person's own word
                verdict = password_strength.verdict(password, (username, email))
                # The box beside the meter follows the words as validated
                # now (the email may have been typed after the password)
                self._account_measure()
                if verdict["zone"] == "refused":
                    self._say_error(verdict["door"] + " Use the phrase above, or another.")
                    return False
                if verdict["zone"] == "word" and not self._account_keep.get():
                    self._say_error(verdict["door"] + " Tick “I understand, keep it” to keep it, or choose another.")
                    return False
                if password != password2:
                    self._say_error("Passwords don't match")
                    return False

            # Every path yields a real account: without one `_get_identity()`
            # returns None downstream, which hides the invite code and leaves
            # Friends / chat / P2P sync silently broken. `anonymous` names the
            # property device_auth reads — no password, a random key, the
            # pairing code the only door — and a chosen name with no
            # password has exactly that property.
            self.config["_account"] = {
                "username": username or self._minted_username(),
                "password": password,
                "anonymous": not password,
                # Kept on the account, unverified: nothing here sends its
                # code — Profile's Verify does, and the summary says so (B-203)
                "email": email,
            }
            return True

        if self._step_name() == "_step_provider":
            provider = self._provider_var.get()
            self.config["provider"] = provider

            if provider == "anthropic":
                key = self._anthropic_key_var.get().strip()
                if not key:
                    self._say_error("API key is required")
                    return False
                self.config["api_keys"]["anthropic"] = key
            elif provider == "openai":
                key = self._openai_key_var.get().strip()
                if not key:
                    self._say_error("API key is required")
                    return False
                self.config["api_keys"]["openai"] = key
            elif provider == "claude_code":
                if self._claude_state() != "ready" or self._claude_verified is not True:
                    self._say_error("Verifying Claude sign-in — give it a few seconds."
                                    if self._claude_state() == "ready" and self._claude_verified is None
                                    else "Finish Claude setup above (or pick another provider).")
                    return False
                self.config["claude_code_available"] = True
            elif provider == "codex":
                if self._codex_state() != "ready" or self._codex_verified is not True:
                    self._say_error("Verifying Codex sign-in — give it a few seconds."
                                    if self._codex_state() == "ready" and self._codex_verified is None
                                    else "Finish Codex setup above (or pick another provider).")
                    return False
                self.config["codex_available"] = True

            return True

        if self._step_name() == "_step_lastfm":
            self.config.setdefault("lastfm", {})
            if self._lastfm_enabled_var.get():
                self.config["lastfm"]["pending_auth"] = True
            else:
                self.config["lastfm"]["pending_auth"] = False
            return True

        return True

    # ================================================================
    # Step implementations
    # ================================================================

    # What the tier buys, in the terms the first screen can honour. The
    # backend re-detects the same profile at every start (Settings shows it),
    # so nothing here is a promise the running node can contradict.
    _PROFILE_DETAIL = {
        "full": "Analysis, search and the models all run locally — a "
                "30,000-track library takes hours, not days.",
        "standard": "Analysis, search and the models all run locally; a large "
                    "library analyses overnight.",
        "lite": "Audio analysis runs locally at its lighter setting; the "
                "instruments come from the network unless you switch them on. "
                "Library, player, search and streaming are unaffected.",
    }
    # A Mac PyTorch has no build for: the loss in sight, the why behind ⓘ
    _NO_ML = "Audio analysis and sound search stay off on this Mac."
    _NO_ML_DETAIL = "PyTorch has no build for this Mac. Library, player, streaming and text search work."

    # Fresh-install footprint, measured (FIRST-RUN-1 § 1.1): the runtime, the
    # core's packages, PostgreSQL's server and the media tools ~0.8 GB; the
    # model stack as this platform's lock unpacks it (CUDA 4.6 GB, the
    # processor's 0.8); the models once each has run: CLAP 0.62 + BGE-M3 2.29
    # on every tier, plus the instruments' AST + PaSST 0.7 and MADLAD 3.0
    # where they run by default (lite fetches the tagger only once its owner
    # switches the instruments on, and never translates).
    def _stack_variant(self):
        from desktop import locks
        return locks.ml_variant(cuda=self._hw.device == "cuda") if self._hw.ml_available else None

    def _install_gb(self) -> int:
        from desktop import locks
        variant = self._stack_variant()
        if variant is None:
            return 1
        stack = sum(e.unpacked for e in locks.entries(locks.load(variant), "ml")) / 1e9
        models = 2.9 if self._hw.name == "lite" else 6.6
        return round(0.8 + stack + models)

    def _first_run_detail(self) -> str:
        """What ⓘ of "First run" says: what the app waits for, and what
        follows it in the background (the stack's wheels and the profile's
        pre-warm set, desktop/locks.stage2_bytes)."""
        from desktop import locks
        first = "0.7" if sys.platform == "win32" else "0.5"
        said = (f"PostgreSQL and the Python runtime download once, right after setup — about {first} GB "
                "— and the app opens.")
        variant = self._stack_variant()
        if variant is None:
            return said
        gb = locks.stage2_bytes(variant, self._hw.name) / 1e9
        return (said + f" The AI models (about {gb:.1f} GB more on this machine) follow in the background: "
                "search by sound and analysis start when they land; the library, the player, HQPlayer "
                "and friends work from the first minute.")

    def _step_welcome(self):
        ctk.CTkLabel(
            self.content_frame,
            text="Sautium",
            font=ctk.CTkFont(size=28, weight="bold"),
        ).pack(pady=(16, 6))
        head = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        head.pack(fill="x", padx=24)
        self._sentence(
            head, "A music companion for the collection you own. It runs on this computer, free for "
                  "personal use.",
            "Search your music by sound, mood or lyrics, ask the assistant about it, and play from your "
            "phone — through HQPlayer, a DLNA renderer or this computer.",
            color=("gray10", "gray90"), size=14, wraplength=500)
        _link_button(self.content_frame, "Read the guides",
                     f"{SITE_URL}/guides/").pack(pady=(8, 0))

        hw = self._hw
        install = self._install_gb()
        free = self._free_gb()
        # The install plus the database a mid-size library builds: 10 GB
        # covers a library in the tens of thousands of tracks and its
        # streaming layer. The catalogue is excluded — its own step prices it.
        room = free >= install + 10
        accel = (f"{hw.accel_name} · {hw.accel_gb:.0f} GB VRAM"
                 if hw.device == "cuda" else hw.accel_name or "CPU only")

        # (label, value, its colour, a warning in sight, what ⓘ unfolds)
        items = [
            ("Hardware profile", PROFILE_DISPLAY_NAMES[hw.name], None,
             None if hw.ml_available else self._NO_ML,
             f"Chosen from this machine: {accel} · {hw.ram_gb:.0f} GB RAM · {hw.cores} cores. "
             + (self._PROFILE_DETAIL[hw.name] if hw.ml_available else self._NO_ML_DETAIL)),
            ("Disk space", f"~{install} GB to install · {free:.0f} GB free",
             None if room else "#C86450",
             None if room else f"This drive is tight: ~{install + 10} GB is comfortable.",
             "The runtime, the AI models and the database. Your own library adds about 2 GB per "
             "10,000 tracks; the music catalogue is priced at its own step."),
            ("First run", "A few minutes", None, None, self._first_run_detail()),
            ("Music folder", "Optional — add it in the launcher", None, None,
             "Home, streaming and friends work without one. Your files are only read: never moved, "
             "renamed or re-tagged."),
            ("Network", "Peer-to-peer, on", None, None,
             "Nodes trade audio analysis and catalogue facts, so a fresh library does not start from "
             "zero. Peers learn which music this computer holds and which artists it asks about — "
             "never your files, or when and how often you listen (that goes to Last.fm or "
             "ListenBrainz only if you connect one). Switch the network off in Settings."),
        ]

        info_frame = ctk.CTkFrame(self.content_frame)
        info_frame.pack(fill="x", pady=(12, 0), padx=24)
        for label, value, value_color, warning, detail in items:
            row = ctk.CTkFrame(info_frame, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=(8, 0))
            ctk.CTkLabel(row, text=f"{label}:", width=130, anchor="w",
                         font=ctk.CTkFont(weight="bold")).pack(side="left")
            ctk.CTkLabel(row, text=value, anchor="w",
                         text_color=value_color).pack(side="left", padx=5)
            # The detail unfolds under its row; a warning stays in sight
            # under it whatever ⓘ says
            after = row
            if warning:
                after = ctk.CTkLabel(info_frame, text=warning, text_color="#C86450", anchor="w",
                                     justify="left", height=0, wraplength=470, font=ctk.CTkFont(size=12))
                after.pack(fill="x", padx=24)
            Info(row, info_frame, detail,
                 lambda m, a=after: m.pack(fill="x", padx=24, pady=(1, 4), after=a),
                 self.content_frame.reveal, wraplength=470)
        # The frame's bottom margin
        ctk.CTkFrame(info_frame, height=10, fg_color="transparent").pack()

    def _minted_username(self) -> str:
        """The name this node gets when the human types none — its key is a
        random one (no password makes it). Minted once per wizard and reused
        across re-renders, so the placeholder shown is the name made."""
        if self._minted is None:
            self._minted = "anonymous-" + secrets.token_hex(2)
        return self._minted

    def _restore_text(self) -> str:
        if not self._restore:
            return ""
        from desktop.restore import describe
        placed = self._restore["identity"]
        who = placed["invite_code"] or placed["public_key_hex"][:16] + "…"
        if self._restore.get("manifest"):
            return f"This machine is {who}; restoring {describe(self._restore['manifest'])}"
        return f"This machine is {who} now."

    def _pick_identity(self):
        """The other way in: an existing identity, by its file (the identity
        first — SEC-S5 §16), placed at once; a backup of it may follow. A new
        installation's database names no identity, so nothing is asked."""
        from desktop.settings import IdentityImportDialog
        IdentityImportDialog(self, ops={"ui_call": self.ui_call, "another_identity": lambda _pubkey: False,
                                        "place": self._identity_placed},
                             on_placed=lambda: None)

    def _identity_placed(self, contents):
        from desktop import identity_file, node_identity
        self._restore = {"identity": identity_file.place(node_identity._identity_dir(), contents)}
        self._show_step()

    def _pick_backup(self):
        """A backup of the identity just brought, opened by its key."""
        from desktop.restore import RestoreDialog

        def ready(path, manifest):
            self._restore.update(path=path, manifest=manifest)
            self._show_step()

        RestoreDialog(self, on_ready=ready, confirm_replace=False)

    def _step_account(self):
        ctk.CTkLabel(
            self.content_frame,
            text="Identity",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(pady=(20, 5))

        # In a deterministic KDF creating an identity and signing back into
        # it are the same act, so the crypto never says "new" or "returning"
        # — the copy has to, or four fields read as a sign-up wall to the
        # newcomer and as a login to a stranger's account to everyone else.
        head = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        head.pack(fill="x", padx=40)
        self._sentence(head, "Your nickname and password are your identity — nothing is signed up anywhere.",
                       "Typing the same pair on another device is not a login to a server: it makes the "
                       "same identity again.", color=("gray10", "gray90"), size=13, pady=(0, 6))

        fields = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        fields.pack(fill="x", padx=40, pady=6)
        fields.grid_columnconfigure(0, weight=1)

        def label(row, text):
            widget = ctk.CTkLabel(fields, text=text, height=0)
            widget.grid(row=row, column=0, sticky="w", pady=(6, 2))
            return widget

        # No textvariable: CTkEntry never shows a placeholder on an entry
        # bound to one, and the placeholders here carry the copy. The
        # widgets own their text; validation reads them and keeps the
        # `_account_*_val` copies that survive a re-render.
        def entry(row, saved, **kw):
            widget = ctk.CTkEntry(fields, **kw)
            widget.grid(row=row, column=0, sticky="ew", pady=(0, 2))
            if saved:
                widget.insert(0, saved)
            return widget

        # An empty field invites a name; one pre-filled with the minted
        # value invites accepting it — and an anonymous friend is a cost
        # every one of their friends pays in chat.
        label(0, "Nickname (what friends see)")
        self._account_user = entry(
            1, getattr(self, "_account_user_val", ""),
            placeholder_text=f"{self._minted_username()} if left empty")
        # The alphabet is stated where the typing happens: a human name in
        # Cyrillic is the natural thing to try, and "letters" in an error
        # afterwards reads as a contradiction.
        nick, nick_more = setup_words.NICKNAME
        self._grid_sentence(fields, 2, nick, f"{nick_more} {setup_words.NICKNAME_MINTED}")

        label(4, "Password — optional")
        # A phrase drawn for the person first (desktop/password_strength:
        # four words of EFF's list by `secrets`), the draw's own count behind ⓘ
        self._phrase = getattr(self, "_phrase", None) or password_strength.phrase_offer()
        _, phrase_info = self._grid_sentence(fields, 5, setup_words.PHRASE, self._phrase["count"], pady=(0, 2))
        offer = ctk.CTkFrame(fields, fg_color="transparent")
        offer.grid(row=7, column=0, sticky="ew", pady=(0, 6))
        offer_text = ctk.CTkLabel(offer, anchor="w", height=0, text=self._phrase["phrase"],
                                  font=ctk.CTkFont(size=13, weight="bold"))
        offer_text.pack(side="left")

        def another():
            self._phrase = password_strength.phrase_offer()
            offer_text.configure(text=self._phrase["phrase"])
            phrase_info.offer(True, self._phrase["count"])
            measure()

        def use_phrase():
            for widget in (self._account_pass, self._account_pass2):
                widget.delete(0, "end")
                widget.insert(0, self._phrase["phrase"])
            show_var.set(True)
            toggle_show()
            sync_confirm()
            measure()

        ctk.CTkButton(offer, text="Another", width=70, command=another,
                      fg_color="transparent", border_width=1).pack(side="right", padx=(4, 0))
        ctk.CTkButton(offer, text="Use it", width=60, command=use_phrase,
                      fg_color="transparent", border_width=1).pack(side="right")

        pass_row = ctk.CTkFrame(fields, fg_color="transparent")
        pass_row.grid(row=8, column=0, sticky="ew", pady=(0, 2))
        pass_row.grid_columnconfigure(0, weight=1)
        self._account_pass = ctk.CTkEntry(pass_row, show="*", placeholder_text="password")
        self._account_pass.grid(row=0, column=0, sticky="ew")
        if getattr(self, "_account_pass_val", ""):
            self._account_pass.insert(0, self._account_pass_val)
        show_var = ctk.BooleanVar(value=False)

        def toggle_show():
            mask = "" if show_var.get() else "*"
            self._account_pass.configure(show=mask)
            self._account_pass2.configure(show=mask)

        ctk.CTkCheckBox(pass_row, text="Show", variable=show_var, command=toggle_show,
                        width=60).grid(row=0, column=1, padx=(8, 0))

        # The time one GPU would take, as every door reads it — on each key
        # released: an event, a few milliseconds of zxcvbn. Its sentence is
        # the time and the door's word; how it is counted is behind ⓘ
        meter, meter_info = self._grid_sentence(fields, 9, "", password_strength.METER_MORE, pady=(2, 2))
        self._account_keep = ctk.BooleanVar(value=getattr(self, "_account_keep_val", False))
        keep_box = ctk.CTkCheckBox(fields, text="I understand, keep it", variable=self._account_keep)
        keep_box.grid(row=11, column=0, sticky="w", pady=(0, 4))

        # Which identity the field makes (SEC-S5 §20), said under it as typed
        random_says, random_more = setup_words.random_key(setup_words.WIZARD)
        what, what_info = self._grid_sentence(fields, 12, "", random_more)

        def measure(_event=None):
            text = self._account_pass.get()
            what.configure(text=setup_words.PASSWORD_MAKES if text else random_says,
                           text_color=DIM if text else WARN)
            what_info.offer(not text)
            zone = ""
            if not text:
                meter.configure(text="")
            elif text == self._phrase["phrase"]:
                zone = "clear"
                meter.configure(text=self._phrase["meter"], text_color=DIM)
            else:
                v = password_strength.verdict(text, (self._account_user.get().strip(),
                                                     self._account_email.get().strip()))
                zone = v["zone"]
                meter.configure(text=v["meter"], text_color={"refused": REFUSED, "word": WARN}.get(zone, DIM))
            meter_info.offer(bool(text))
            if zone == "word":
                keep_box.grid()
            else:
                self._account_keep.set(False)
                keep_box.grid_remove()

        confirm_label = label(14, "Confirm password")
        self._account_pass2 = entry(
            15, getattr(self, "_account_pass2_val", ""), show="*")

        label(16, "Email — optional")
        self._account_email = entry(
            17, getattr(self, "_account_email_val", ""),
            placeholder_text="you@example.com")
        self._grid_sentence(fields, 18, setup_words.EMAIL_WIZARD, setup_words.email_more(setup_words.WIZARD))

        # The other way in: an existing identity, by its identity file, and a
        # backup of it if there is one. It replaces whatever the fields above
        # would have created.
        restore_row = ctk.CTkFrame(fields, fg_color="transparent")
        restore_row.grid(row=20, column=0, sticky="ew", pady=(8, 0))
        if self._restore:
            ctk.CTkLabel(restore_row, anchor="w", height=0, font=ctk.CTkFont(size=12), justify="left",
                         wraplength=300, text=self._restore_text(),
                         text_color="#22c55e").pack(side="left", fill="x", expand=True)
        else:
            ctk.CTkLabel(restore_row, text="Already have a Sautium identity?", text_color=DIM, height=0,
                         font=ctk.CTkFont(size=12)).pack(side="left")
            Info(restore_row, fields, "Bring its identity file instead of making one here; a backup of it "
                                      "can follow. It replaces what the fields above would make.",
                 lambda m: m.grid(row=21, column=0, sticky="ew", pady=(4, 0)), self.content_frame.reveal)
        ctk.CTkButton(
            restore_row, width=170,
            text=("Choose another backup…" if self._restore.get("manifest") else "Add a backup…")
            if self._restore else "Bring its identity file…",
            command=self._pick_backup if self._restore else self._pick_identity,
            fg_color="transparent", border_width=1,
        ).pack(side="right")

        # A confirmation means nothing until there is a password, and a
        # login form never asks for one: its arrival is what tells the
        # newcomer and the returning owner alike that they are CREATING
        # this pair. In a KDF a typo mints a different identity, so the
        # returning owner needs it as much as the newcomer.
        def sync_confirm(_event=None):
            show = bool(self._account_pass.get())
            for widget in (confirm_label, self._account_pass2):
                widget.grid() if show else widget.grid_remove()

        self._account_pass.bind("<KeyRelease>", lambda e: (sync_confirm(), measure()))
        # The nickname and email are what the estimate tries first
        for beside in (self._account_user, self._account_email):
            beside.bind("<KeyRelease>", measure)
        self._account_measure = measure
        sync_confirm()
        measure()

    def _step_provider(self):
        ctk.CTkLabel(
            self.content_frame,
            text="AI assistant",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(pady=(20, 5))

        head = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        head.pack(fill="x", padx=40, pady=(0, 4))
        self._sentence(head, "Choose the AI agent the assistant runs on, or none.",
                       "Claude Code and Codex use your subscription, signed in through your browser; an API "
                       "key is billed by its provider for each use. You can change it later in Settings.",
                       color=("gray10", "gray90"), size=13)

        self._provider_var = ctk.StringVar(
            value=self.config.get("provider", "none")
        )

        providers_frame = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        providers_frame.pack(fill="x", padx=20, pady=10)

        # No AI — use built-in semantic search
        ctk.CTkRadioButton(
            providers_frame,
            text="No AI agent (built-in search)",
            variable=self._provider_var,
            value="none",
            command=self._update_provider_fields,
        ).pack(anchor="w", pady=3)

        # Claude Code (subscription) — wizard installs and signs in
        # if not already set up.
        ctk.CTkRadioButton(
            providers_frame,
            text="Claude Code (Claude subscription — recommended)",
            variable=self._provider_var,
            value="claude_code",
            command=self._update_provider_fields,
        ).pack(anchor="w", pady=3)

        # OpenAI Codex (ChatGPT subscription) — same install/sign-in flow.
        ctk.CTkRadioButton(
            providers_frame,
            text="OpenAI Codex (ChatGPT subscription)",
            variable=self._provider_var,
            value="codex",
            command=self._update_provider_fields,
        ).pack(anchor="w", pady=3)

        # Anthropic
        ctk.CTkRadioButton(
            providers_frame,
            text="Anthropic API (key)",
            variable=self._provider_var,
            value="anthropic",
            command=self._update_provider_fields,
        ).pack(anchor="w", pady=3)

        # OpenAI
        ctk.CTkRadioButton(
            providers_frame,
            text="OpenAI API (key)",
            variable=self._provider_var,
            value="openai",
            command=self._update_provider_fields,
        ).pack(anchor="w", pady=3)

        # Dynamic fields container
        self._provider_fields_frame = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        self._provider_fields_frame.pack(fill="x", padx=30, pady=5)

        # Variables for API keys
        self._anthropic_key_var = ctk.StringVar(
            value=self.config.get("api_keys", {}).get("anthropic") or ""
        )
        self._openai_key_var = ctk.StringVar(
            value=self.config.get("api_keys", {}).get("openai") or ""
        )

        self._update_provider_fields()

    def _update_provider_fields(self):
        for widget in self._provider_fields_frame.winfo_children():
            widget.destroy()

        provider = self._provider_var.get()
        self._say_error("")

        if provider == "none":
            self._sentence(self._provider_fields_frame,
                           "The built-in search works without one: by name and genre everywhere, and by "
                           "sound, lyrics and bios where this computer runs the models.",
                           "Add an agent later in Settings.",
                           wraplength=460)

        elif provider == "claude_code":
            self._render_claude_state_ui()

        elif provider == "codex":
            self._render_codex_state_ui()

        elif provider == "anthropic":
            ctk.CTkLabel(
                self._provider_fields_frame, text="API Key:",
            ).pack(anchor="w")
            ctk.CTkEntry(
                self._provider_fields_frame,
                textvariable=self._anthropic_key_var,
                width=400, show="*",
            ).pack(fill="x")

        elif provider == "openai":
            ctk.CTkLabel(
                self._provider_fields_frame, text="API Key:",
            ).pack(anchor="w")
            ctk.CTkEntry(
                self._provider_fields_frame,
                textvariable=self._openai_key_var,
                width=400, show="*",
            ).pack(fill="x")

    # ================================================================
    # Claude Code provider — install + sign-in state machine
    # ================================================================

    def _claude_state(self) -> str:
        """Return one of 'node_missing' | 'claude_missing' | 'not_authed' | 'ready'."""
        from desktop.db_init import NODE_MIN_MAJOR
        node_ver = detect_node_version()
        if node_ver is None or node_ver[0] < NODE_MIN_MAJOR:
            return "node_missing"
        if get_claude_executable() is None:
            return "claude_missing"
        if not claude_authenticated():
            return "not_authed"
        return "ready"

    def _render_claude_state_ui(self):
        """Draw the action UI for whatever stage of Claude setup we're in.
        Called from `_update_provider_fields` and after each state change."""
        for widget in self._provider_fields_frame.winfo_children():
            widget.destroy()
        # Stale validation error from a previous state is no longer relevant.
        self._say_error("")

        state = self._claude_state()

        # Stored credentials are only trusted after a live probe: the file
        # can hold tokens that are expired beyond refresh or revoked, and
        # shipping "ready" on file presence alone let a fresh install skip
        # sign-in and die on the first chat with "OAuth session expired".
        stale_signin = False
        if state == "ready":
            if self._claude_verified is True:
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="✓ Claude Code is ready",
                    text_color="#4CAF50",
                    font=ctk.CTkFont(size=14, weight="bold"),
                ).pack(anchor="w")
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="Signed in via subscription. No API key needed.",
                    text_color="gray",
                ).pack(anchor="w", pady=(2, 0))
                return
            if self._claude_verified is None:
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="Verifying stored sign-in…",
                    text_color="gray",
                    font=ctk.CTkFont(size=13),
                ).pack(anchor="w")
                self._start_claude_verify()
                return
            # Probe said the stored sign-in is dead — walk the user through
            # a fresh /login using the same UI as a first sign-in.
            stale_signin = True
            state = "not_authed"

        if state == "node_missing":
            self._render_node_missing(self._refresh_claude_state)
            return

        if state == "claude_missing":
            ctk.CTkLabel(
                self._provider_fields_frame,
                text="Claude Code is not installed yet.",
                text_color="gray",
                font=ctk.CTkFont(size=13),
            ).pack(anchor="w")
            ctk.CTkLabel(
                self._provider_fields_frame,
                text="Sautium installs this release's version from npm — about 150 MB. Internet connection required.",
                text_color="gray",
                font=ctk.CTkFont(size=12),
            ).pack(anchor="w", pady=(2, 8))

            self._claude_install_status = ctk.CTkLabel(
                self._provider_fields_frame, text="", text_color="gray",
                wraplength=420, justify="left",
            )
            self._claude_install_status.pack(anchor="w", pady=(0, 5))

            self._claude_install_btn = ctk.CTkButton(
                self._provider_fields_frame,
                text="Install Claude Code",
                width=200,
                command=self._install_claude_clicked,
            )
            self._claude_install_btn.pack(anchor="w")
            return

        # state == "not_authed"
        ctk.CTkLabel(
            self._provider_fields_frame,
            text=("Stored sign-in is expired or revoked — sign in again."
                  if stale_signin else "Claude Code installed."),
            text_color="orange" if stale_signin else "gray",
            font=ctk.CTkFont(size=13),
        ).pack(anchor="w")

        ctk.CTkLabel(
            self._provider_fields_frame,
            text="A browser tab opens; authorize there and Sautium finishes by itself.",
            text_color="gray", justify="left",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", pady=(2, 6))

        self._claude_signin_status = ctk.CTkLabel(
            self._provider_fields_frame, text="", text_color="gray",
            wraplength=420, justify="left",
        )
        self._claude_signin_status.pack(anchor="w", pady=(0, 5))

        btn_frame = ctk.CTkFrame(
            self._provider_fields_frame, fg_color="transparent"
        )
        btn_frame.pack(anchor="w")
        self._claude_signin_btn = ctk.CTkButton(
            btn_frame,
            text="Sign in to Claude",
            width=180,
            command=self._signin_claude_clicked,
        )
        self._claude_signin_btn.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_frame,
            text="Refresh",
            width=100,
            command=self._refresh_claude_state,
            fg_color="transparent", border_width=1,
        ).pack(side="left")

        # Packed while a sign-in runs: the printed link for a browser that
        # did not open, the code a browser shows when it cannot come back
        # to the CLI (it goes to the CLI's stdin), and Cancel.
        self._claude_signin_frame = ctk.CTkFrame(
            self._provider_fields_frame,
            fg_color=("#F0F0F0", "#2B2B2B"),
        )
        ctk.CTkLabel(
            self._claude_signin_frame,
            text="Browser didn't open, or shows a code instead of coming back?",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(anchor="w", padx=12, pady=(6, 2))
        row = ctk.CTkFrame(self._claude_signin_frame, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 6))
        ctk.CTkButton(
            row, text="Open sign-in page", width=140,
            command=lambda: self._open_signin_url(self._claude_login),
            fg_color="transparent", border_width=1,
        ).pack(side="left", padx=(0, 8))
        self._claude_code_entry = ctk.CTkEntry(
            row, width=150, placeholder_text="Paste the code")
        self._claude_code_entry.pack(side="left", padx=(0, 8))
        self._claude_code_entry.bind(
            "<Return>", lambda _e: self._submit_claude_code())
        ctk.CTkButton(
            row, text="Submit", width=70,
            command=self._submit_claude_code,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            row, text="Cancel", width=70,
            command=self._cancel_claude_login,
            fg_color="transparent", border_width=1,
        ).pack(side="left")

        if self._claude_login is not None and self._claude_login.running:
            self._on_claude_login_change(self._claude_login.snapshot())

    def _render_node_missing(self, on_refresh) -> None:
        """Both agents are npm packages, so both stall on the same missing
        Node — one panel serves both. Setup installs it the way it installs
        ffmpeg — Homebrew on macOS, the official zip beside the other tools
        on Windows (db_init.install_node) — not by asking the user to open a
        terminal and paste."""
        ctk.CTkLabel(
            self._provider_fields_frame,
            text="Node.js 18+ is required.",
            text_color="orange",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            self._provider_fields_frame,
            text=("Sautium installs it through Homebrew — about a minute."
                  if sys.platform == "darwin" else
                  "Sautium downloads it from nodejs.org — about 35 MB."),
            text_color="gray",
        ).pack(anchor="w", pady=(2, 5))
        self._node_install_status = ctk.CTkLabel(
            self._provider_fields_frame, text="", text_color="gray",
            wraplength=420, justify="left",
        )
        self._node_install_status.pack(anchor="w", pady=(0, 5))
        self._node_install_btn = ctk.CTkButton(
            self._provider_fields_frame,
            text="Install Node.js",
            width=200,
            command=lambda: self._install_node_clicked(on_refresh),
        )
        self._node_install_btn.pack(anchor="w", pady=(0, 5))

        ctk.CTkButton(
            self._provider_fields_frame,
            text="Refresh",
            width=120,
            command=on_refresh,
        ).pack(anchor="w")

    def _install_node_clicked(self, on_refresh):
        """db_init.install_node in a worker thread; re-render when it lands."""
        if self._node_install_thread and self._node_install_thread.is_alive():
            return
        self._node_install_btn.configure(state="disabled", text="Installing...")
        self._node_install_status.configure(
            text="Installing Node.js...", text_color="gray")

        def _worker():
            from desktop.db_init import install_node
            ok = install_node(lambda msg: self.ui_call(
                lambda m=msg: self._node_install_status.configure(text=m)))
            self.ui_call(lambda: self._on_node_install_done(ok, on_refresh))

        self._node_install_thread = threading.Thread(target=_worker, daemon=True)
        self._node_install_thread.start()

    def _on_node_install_done(self, ok: bool, on_refresh):
        if ok:
            on_refresh()
            return
        self._node_install_btn.configure(state="normal", text="Install Node.js")
        self._node_install_status.configure(
            text=("Install failed. Run `brew install node` in Terminal, then Refresh."
                  if sys.platform == "darwin" else
                  "Install failed. Check the connection, or install Node.js 18+ "
                  "from nodejs.org, then Refresh."),
            text_color="red",
        )

    def _install_claude_clicked(self):
        """Run npm install in a worker thread and re-render on completion."""
        if self._claude_install_thread and self._claude_install_thread.is_alive():
            return
        self._claude_install_btn.configure(state="disabled", text="Installing...")
        self._claude_install_status.configure(
            text="Running npm install (may take a minute)...",
            text_color="gray",
        )

        def _worker():
            ok, msg = install_claude_runtime()
            self.ui_call(lambda: self._on_claude_install_done(ok, msg))

        self._claude_install_thread = threading.Thread(
            target=_worker, daemon=True
        )
        self._claude_install_thread.start()

    def _on_claude_install_done(self, ok: bool, msg: str):
        if ok:
            self._render_claude_state_ui()  # transitions to not_authed UI
        else:
            self._claude_install_btn.configure(
                state="normal", text="Install Claude Code"
            )
            self._claude_install_status.configure(
                text=f"Install failed: {msg}", text_color="red",
            )

    def _signin_claude_clicked(self):
        """Start the headless `claude auth login`. The CLI opens the
        browser itself; every change of the sign-in comes back through
        ui_call, the exit included — nothing is polled."""
        if self._claude_login is not None and self._claude_login.running:
            return
        claude = get_claude_executable()
        if claude is None:
            self._claude_signin_status.configure(
                text="Claude Code CLI not installed", text_color="red")
            return
        env = os.environ.copy()
        # The login must bind the subscription the chat turns bill, not a
        # stray API key — the same drop the assistant runner makes.
        env.pop("ANTHROPIC_API_KEY", None)
        login = AgentLogin(
            "claude", claude_login_command(claude), native_popen_kwargs(env),
            on_change=lambda snap: self.ui_call(
                lambda: self._on_claude_login_change(snap)),
            # A run the Cancel or the deadline killed, its credential stored
            # all the same, ends as a completion; the probe then decides.
            # Over a stored sign-in the probe found dead the store reads
            # signed in before the run too, and says nothing: a Cancel there
            # ends in the probe as it always did (no error, the store signed
            # in), and a live turn on every Cancel would cost seconds and a
            # billed turn for the rare run the deadline stopped after it stored
            stored=None if self._claude_verified is False else (lambda started_at: claude_authenticated()),
        )
        try:
            login.start()
        except OSError as e:
            self._claude_signin_status.configure(
                text=f"Could not launch claude: {e}", text_color="red",
            )
            return
        self._claude_login = login
        self._diag_spool("agent.signin_opened", {"agent": "claude"})
        self._on_claude_login_change(login.snapshot())

    def _on_claude_login_change(self, snap: dict):
        """Repaint from the driver's snapshot — only while this provider's
        widgets are on screen; the user may have moved on."""
        if not self._provider_widgets_alive("claude_code", "_claude_signin_status"):
            return
        if snap["running"]:
            self._claude_signin_btn.configure(state="disabled", text="Signing in…")
            self._claude_signin_status.configure(
                text=("Finish signing in in the browser tab." if snap["url"]
                      else "Starting the sign-in…"),
                text_color="gray",
            )
            self._claude_signin_frame.pack(fill="x", pady=(6, 4))
            return
        self._claude_signin_frame.pack_forget()
        self._claude_signin_btn.configure(state="normal", text="Sign in to Claude")
        if snap["timed_out"] and not snap["completed"]:
            self._diag_spool("agent.signin_timeout", {"agent": "claude"})
            self._claude_signin_status.configure(
                text=snap["error"], text_color="orange")
            return
        if snap["error"]:
            self._diag_spool("agent.signin_failed",
                             {"agent": "claude", "error": snap["error"][:300]})
            self._claude_signin_status.configure(
                text=f"Sign-in failed: {snap['error']}", text_color="red")
            return
        if claude_authenticated():
            self._diag_spool("agent.state_changed",
                             {"agent": "claude", "from": "not_authed", "to": "ready"})
            # Fresh credentials just landed — probe them instead of
            # trusting a pre-login verdict.
            self._claude_verified = None
            self._render_claude_state_ui()  # transitions to verifying → ready
            return
        self._claude_signin_status.configure(
            text=("Sign-in cancelled." if snap["cancelled"]
                  else "The sign-in ended without credentials. Try again."),
            text_color="gray",
        )

    def _submit_claude_code(self):
        login = self._claude_login
        if login is None:
            return
        try:
            login.take_code(self._claude_code_entry.get())()
        except (ValueError, RuntimeError) as e:
            self._claude_signin_status.configure(text=str(e), text_color="orange")
            return
        self._claude_signin_status.configure(
            text="Checking the code…", text_color="gray")

    def _cancel_claude_login(self):
        if self._claude_login is not None:
            self._claude_login.cancel()

    def _provider_widgets_alive(self, provider: str, status_attr: str) -> bool:
        """The provider's radio is selected and its status label was not
        destroyed by a later render."""
        try:
            return (self._provider_var.get() == provider
                    and bool(getattr(self, status_attr).winfo_exists()))
        except Exception:
            return False

    @staticmethod
    def _open_signin_url(login: Optional[AgentLogin]) -> None:
        snap = login.snapshot() if login is not None else None
        if snap and snap["url"]:
            webbrowser.open(snap["url"])

    def _start_claude_verify(self):
        """Probe stored credentials with a live CLI turn (worker thread)."""
        if self._claude_verify_thread and self._claude_verify_thread.is_alive():
            return

        def _worker():
            ok = claude_auth_verified()
            self.ui_call(lambda: self._on_claude_verify_done(ok))

        self._claude_verify_thread = threading.Thread(target=_worker, daemon=True)
        self._claude_verify_thread.start()

    def _on_claude_verify_done(self, ok: bool):
        self._claude_verified = ok
        # The probe takes seconds — the user may have navigated to another
        # step (frame destroyed) or to another provider radio (frame now
        # renders codex fields this repaint would clobber). The verdict is
        # cached either way; coming back re-renders from it.
        try:
            alive = bool(self._provider_fields_frame.winfo_exists())
        except Exception:
            alive = False
        if alive and self._provider_var.get() == "claude_code":
            self._render_claude_state_ui()

    def _refresh_claude_state(self):
        """Refresh button: drop the cached probe verdict so a sign-in done
        outside our console (user's own terminal) gets re-checked."""
        self._claude_verified = None
        self._render_claude_state_ui()

    # ================================================================
    # OpenAI Codex provider — mirror of the Claude state machine above
    # ================================================================

    def _codex_state(self) -> str:
        """Return one of 'node_missing' | 'codex_missing' | 'not_authed' | 'ready'."""
        from desktop.db_init import NODE_MIN_MAJOR
        node_ver = detect_node_version()
        if node_ver is None or node_ver[0] < NODE_MIN_MAJOR:
            return "node_missing"
        if get_codex_executable() is None:
            return "codex_missing"
        if not codex_authenticated():
            return "not_authed"
        return "ready"

    def _render_codex_state_ui(self):
        for widget in self._provider_fields_frame.winfo_children():
            widget.destroy()
        self._say_error("")

        state = self._codex_state()

        # Same trust rule as Claude: auth.json existing proves nothing —
        # tokens can be revoked or expired beyond refresh. Only a live
        # probe turns the row green.
        stale_signin = False
        if state == "ready":
            if self._codex_verified is True:
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="✓ Codex is ready",
                    text_color="#4CAF50",
                    font=ctk.CTkFont(size=14, weight="bold"),
                ).pack(anchor="w")
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="Signed in with ChatGPT. No API key needed.",
                    text_color="gray",
                ).pack(anchor="w", pady=(2, 0))
                return
            if self._codex_verified is None:
                ctk.CTkLabel(
                    self._provider_fields_frame,
                    text="Verifying stored sign-in…",
                    text_color="gray",
                    font=ctk.CTkFont(size=13),
                ).pack(anchor="w")
                self._start_codex_verify()
                return
            stale_signin = True
            state = "not_authed"

        if state == "node_missing":
            self._render_node_missing(self._refresh_codex_state)
            return

        if state == "codex_missing":
            ctk.CTkLabel(
                self._provider_fields_frame,
                text="OpenAI Codex is not installed yet.",
                text_color="gray",
                font=ctk.CTkFont(size=13),
            ).pack(anchor="w")
            ctk.CTkLabel(
                self._provider_fields_frame,
                text="Downloads via npm. Internet connection required.",
                text_color="gray",
                font=ctk.CTkFont(size=12),
            ).pack(anchor="w", pady=(2, 8))

            self._codex_install_status = ctk.CTkLabel(
                self._provider_fields_frame, text="", text_color="gray",
                wraplength=420, justify="left",
            )
            self._codex_install_status.pack(anchor="w", pady=(0, 5))

            self._codex_install_btn = ctk.CTkButton(
                self._provider_fields_frame,
                text="Install Codex",
                width=200,
                command=self._install_codex_clicked,
            )
            self._codex_install_btn.pack(anchor="w")
            return

        # state == "not_authed"
        ctk.CTkLabel(
            self._provider_fields_frame,
            text=("Stored sign-in is expired or revoked — sign in again."
                  if stale_signin else "Codex installed."),
            text_color="orange" if stale_signin else "gray",
            font=ctk.CTkFont(size=13),
        ).pack(anchor="w")

        ctk.CTkLabel(
            self._provider_fields_frame,
            text="A browser tab opens; authorize there and Sautium finishes by itself.",
            text_color="gray", justify="left",
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", pady=(2, 6))

        self._codex_signin_status = ctk.CTkLabel(
            self._provider_fields_frame, text="", text_color="gray",
            wraplength=420, justify="left",
        )
        self._codex_signin_status.pack(anchor="w", pady=(0, 5))

        btn_frame = ctk.CTkFrame(
            self._provider_fields_frame, fg_color="transparent"
        )
        btn_frame.pack(anchor="w")
        self._codex_signin_btn = ctk.CTkButton(
            btn_frame,
            text="Sign in to ChatGPT",
            width=180,
            command=self._signin_codex_clicked,
        )
        self._codex_signin_btn.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_frame,
            text="Refresh",
            width=100,
            command=self._refresh_codex_state,
            fg_color="transparent", border_width=1,
        ).pack(side="left")

        # Packed while a sign-in runs: the printed link for a browser
        # that did not open, and Cancel. The callback lands on this
        # machine's localhost:1455, so there is no code to paste.
        self._codex_signin_frame = ctk.CTkFrame(
            self._provider_fields_frame,
            fg_color=("#F0F0F0", "#2B2B2B"),
        )
        ctk.CTkLabel(
            self._codex_signin_frame,
            text="Browser didn't open?",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(anchor="w", padx=12, pady=(6, 2))
        row = ctk.CTkFrame(self._codex_signin_frame, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 6))
        ctk.CTkButton(
            row, text="Open sign-in page", width=140,
            command=lambda: self._open_signin_url(self._codex_login),
            fg_color="transparent", border_width=1,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            row, text="Cancel", width=70,
            command=self._cancel_codex_login,
            fg_color="transparent", border_width=1,
        ).pack(side="left")

        if self._codex_login is not None and self._codex_login.running:
            self._on_codex_login_change(self._codex_login.snapshot())

    def _install_codex_clicked(self):
        if self._codex_install_thread and self._codex_install_thread.is_alive():
            return
        self._codex_install_btn.configure(state="disabled", text="Installing...")
        self._codex_install_status.configure(
            text="Running npm install (may take a minute)...",
            text_color="gray",
        )

        def _worker():
            ok, msg = install_codex_runtime()
            self.ui_call(lambda: self._on_codex_install_done(ok, msg))

        self._codex_install_thread = threading.Thread(
            target=_worker, daemon=True
        )
        self._codex_install_thread.start()

    def _on_codex_install_done(self, ok: bool, msg: str):
        if ok:
            self._render_codex_state_ui()  # transitions to not_authed UI
        else:
            self._codex_install_btn.configure(
                state="normal", text="Install Codex"
            )
            self._codex_install_status.configure(
                text=f"Install failed: {msg}", text_color="red",
            )

    def _signin_codex_clicked(self):
        """Start the headless `codex login` (browser callback on this
        machine's localhost:1455) — mirror of the Claude handler."""
        if self._codex_login is not None and self._codex_login.running:
            return
        codex = get_codex_executable()
        if codex is None:
            self._codex_signin_status.configure(
                text="Codex CLI not installed", text_color="red")
            return
        login = AgentLogin(
            "codex", codex_login_command(codex, device=False),
            native_popen_kwargs(os.environ.copy()),
            on_change=lambda snap: self.ui_call(
                lambda: self._on_codex_login_change(snap)),
            # `codex login` removes auth.json first: one there after a kill
            # is the run's own
            stored=lambda started_at: codex_authenticated(),
        )
        try:
            login.start()
        except OSError as e:
            self._codex_signin_status.configure(
                text=f"Could not launch codex: {e}", text_color="red",
            )
            return
        self._codex_login = login
        self._diag_spool("agent.signin_opened", {"agent": "codex"})
        self._on_codex_login_change(login.snapshot())

    def _on_codex_login_change(self, snap: dict):
        if not self._provider_widgets_alive("codex", "_codex_signin_status"):
            return
        if snap["running"]:
            self._codex_signin_btn.configure(state="disabled", text="Signing in…")
            self._codex_signin_status.configure(
                text=("Finish signing in in the browser tab." if snap["url"]
                      else "Starting the sign-in…"),
                text_color="gray",
            )
            self._codex_signin_frame.pack(fill="x", pady=(6, 4))
            return
        self._codex_signin_frame.pack_forget()
        self._codex_signin_btn.configure(state="normal", text="Sign in to ChatGPT")
        if snap["timed_out"] and not snap["completed"]:
            self._diag_spool("agent.signin_timeout", {"agent": "codex"})
            self._codex_signin_status.configure(
                text=snap["error"], text_color="orange")
            return
        if snap["error"]:
            self._diag_spool("agent.signin_failed",
                             {"agent": "codex", "error": snap["error"][:300]})
            self._codex_signin_status.configure(
                text=f"Sign-in failed: {snap['error']}", text_color="red")
            return
        if codex_authenticated():
            self._diag_spool("agent.state_changed",
                             {"agent": "codex", "from": "not_authed", "to": "ready"})
            self._codex_verified = None
            self._render_codex_state_ui()  # transitions to verifying → ready
            return
        self._codex_signin_status.configure(
            text=("Sign-in cancelled." if snap["cancelled"]
                  else "The sign-in ended without credentials. Try again."),
            text_color="gray",
        )

    def _cancel_codex_login(self):
        if self._codex_login is not None:
            self._codex_login.cancel()

    def _start_codex_verify(self):
        if self._codex_verify_thread and self._codex_verify_thread.is_alive():
            return

        def _worker():
            ok = codex_auth_verified()
            self.ui_call(lambda: self._on_codex_verify_done(ok))

        self._codex_verify_thread = threading.Thread(target=_worker, daemon=True)
        self._codex_verify_thread.start()

    def _on_codex_verify_done(self, ok: bool):
        self._codex_verified = ok
        try:
            alive = bool(self._provider_fields_frame.winfo_exists())
        except Exception:
            alive = False
        if alive and self._provider_var.get() == "codex":
            self._render_codex_state_ui()

    def _refresh_codex_state(self):
        self._codex_verified = None
        self._render_codex_state_ui()

    def _diag_spool(self, kind: str, detail: dict) -> None:
        """Support diagnostics before a database exists: the wizard runs
        first, so its sign-in outcomes wait in the spool the launcher
        drains at its first successful start. An abandoned sign-in is the
        silent failure support most needs to see."""
        from desktop.p2p import diag_events
        diag_events.spool(get_data_dir(), kind, {**detail, "source": "wizard"})

    def _step_lastfm(self):
        ctk.CTkLabel(
            self.content_frame,
            text="Last.fm",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(pady=(20, 5))

        head = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        head.pack(fill="x", padx=40)
        self._sentence(head, "Send what you play to Last.fm, and bring your history in so Home knows your "
                             "taste from day one.",
                       "After setup Last.fm opens in your browser to authorize. Your imported history stays "
                       "on this computer. You can also connect later in Profile › Last.fm.",
                       color=("gray10", "gray90"), size=13)

        lastfm = self.config.get("lastfm", {})
        # `pending_auth` is the wizard's own marker — `username` is filled
        # in only after the OAuth callback returns from Last.fm.
        self._lastfm_enabled_var = ctk.BooleanVar(
            value=bool(lastfm.get("pending_auth") or lastfm.get("username"))
        )

        ctk.CTkCheckBox(
            self.content_frame,
            text="Connect Last.fm",
            variable=self._lastfm_enabled_var,
        ).pack(pady=14)

    # MIRRORS backend/mb_dump_load (ARCHIVE_GB 7.5 + TABLES_GB 21.5 +
    # SPOOL_GB 1.5 + MARGIN_GB 2): what disk_budget() gates a fresh load on,
    # measured 2026-08, the voice tables and their spool 2026-12. The launcher cannot import backend — keep the two in step.
    # Under-promising here invites a 7.5 GB download onto a volume that
    # cannot finish the load.
    _MB_ARCHIVE_GB = 7.5
    _MB_NEEDED_GB = 33
    # MIRRORS backend/lb_dump_load (ARCHIVE_GB 22 + STAGING_GB 6 + TABLES_GB 2
    # + MARGIN_GB 2): the ListenBrainz listening-statistics dump, measured on
    # the master 2026-09-20 (archive 21.8 GB, staging 5.0 GB, tables 0.85 GB).
    _LB_ARCHIVE_GB = 22
    _LB_NEEDED_GB = 32

    def _free_gb(self) -> float:
        try:
            return shutil.disk_usage(get_data_dir()).free / 1e9
        except OSError:
            return 0.0

    def _step_catalog(self):
        """The music-catalogue (MusicBrainz dump) opt-in.

        Pre-ticked when the disk can take it, because the dump is what makes
        the phantom layer — streaming and recommendations beyond the shelf —
        work at all, and a network where nobody holds it starves. Never
        silent: the checkbox is visible, the cost is stated, and Settings
        keeps a Delete button, which is what makes a bold default fair."""
        free = self._free_gb()
        enough = free >= self._MB_NEEDED_GB

        ctk.CTkLabel(
            self.content_frame,
            text="Music catalogue",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(pady=(20, 6))

        f = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        f.pack(fill="x", padx=40)
        self._sentence(f, "The open MusicBrainz catalogue on this computer: every album an artist made, ready "
                          "to stream and recommend.",
                       "It is the database Picard uses. With it releases, editions and recordings are matched "
                       "exactly — search, radio and duplicates behave — and what you own becomes music peers "
                       "can exchange analysis about.", color=("gray10", "gray90"), size=13)

        self._mb_dump_var = ctk.BooleanVar(value=enough)
        chk = ctk.CTkCheckBox(
            f, text=f"Download the catalogue after setup (~{self._MB_ARCHIVE_GB:g} GB)",
            variable=self._mb_dump_var,
        )
        chk.pack(anchor="w", pady=(16, 4))
        if not enough:
            chk.configure(state="disabled")
        self._sentence(
            f, f"Needs ~{self._MB_NEEDED_GB} GB while it installs, ~21 GB kept · {free:.0f} GB free.",
            "It runs in the background after start, and can be removed any time in More › Offline databases."
            if enough else "You can download it later in More › Offline databases.",
            color=DIM if enough else "#C86450")

        # The listening statistics are a second, independent dump (a node
        # may hold either). Pre-ticked only when the disk takes BOTH — the
        # two jobs queue behind each other on one volume.
        lb_enough = free >= self._LB_NEEDED_GB
        self._lb_dump_var = ctk.BooleanVar(
            value=enough and free >= self._MB_NEEDED_GB + self._LB_NEEDED_GB)
        lb_chk = ctk.CTkCheckBox(
            f, text=f"Also ListenBrainz listening statistics (~{self._LB_ARCHIVE_GB:g} GB)",
            variable=self._lb_dump_var,
        )
        lb_chk.pack(anchor="w", pady=(16, 4))
        if not lb_enough:
            lb_chk.configure(state="disabled")
        if lb_enough:
            self._sentence(f, "What ranks an artist's popular tracks — open data (CC0), ~1 GB kept.",
                           "Optional: a node without it receives per-artist statistics from the nodes that "
                           f"hold it. Needs ~{self._LB_NEEDED_GB} GB free while it installs.")
        else:
            self._sentence(f, f"Needs ~{self._LB_NEEDED_GB} GB free while it installs.",
                           "You can download it later in More › Offline databases.", color="#C86450")

    def _step_summary(self):
        ctk.CTkLabel(
            self.content_frame,
            text="Summary",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(pady=(20, 10))

        summary_frame = ctk.CTkFrame(self.content_frame)
        summary_frame.pack(fill="x", padx=20, pady=10)

        account = self.config["_account"]
        if account.get("restore"):
            account_text = f"{account['username']} — restored from backup ({self._restore_text()})"
        else:
            account_text = account["username"] + (
                " — this computer and its identity file" if account["anonymous"]
                else " — any device with the password")
        lastfm_cfg = self.config.get("lastfm", {})
        provider = self.config.get("provider", "none")
        # (label, value, what is said under it, in sight)
        items = [("Identity", account_text, None)]
        # The wizard verifies no address: one typed is not verified yet, and
        # where and why to verify it is said here (B-203)
        if account.get("email"):
            items.append(("Email", f"{account['email']} — not verified yet", setup_words.EMAIL_SUMMARY))
        items += [
            ("AI assistant", setup_words.PROVIDERS.get(provider, provider), None),
            # No HQPlayer line: setup no longer asks about it. Output is chosen
            # in Settings → Audio output, where the alternatives are visible.
            ("Audio output", "This device (change in Settings)", None),
            (
                "Last.fm",
                f"{lastfm_cfg['username']} (connected)"
                if lastfm_cfg.get("username")
                else "Will authorize after start"
                if lastfm_cfg.get("pending_auth")
                else "Disabled",
                None,
            ),
            ("Accelerator", self._hw.accel_name or "CPU mode", None),
            ("Music catalogue",
             f"Download after start (~{self._MB_ARCHIVE_GB:g} GB)"
             if getattr(self, "_mb_dump_var", None)
             and self._mb_dump_var.get() else "Skip for now", None),
            ("Listening statistics",
             f"Download after start (~{self._LB_ARCHIVE_GB:g} GB)"
             if getattr(self, "_lb_dump_var", None)
             and self._lb_dump_var.get() else "Skip for now", None),
        ]

        for label, value, said in items:
            row = ctk.CTkFrame(summary_frame, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=3)
            ctk.CTkLabel(row, text=f"{label}:", width=130, anchor="w",
                         font=ctk.CTkFont(weight="bold")).pack(side="left")
            ctk.CTkLabel(row, text=str(value), anchor="w", justify="left", wraplength=350).pack(
                side="left", padx=5
            )
            if said:
                ctk.CTkLabel(summary_frame, text=said, text_color=DIM, anchor="w", justify="left", height=0,
                             wraplength=370, font=ctk.CTkFont(size=12)).pack(fill="x", padx=(155, 10))

        foot = ctk.CTkFrame(self.content_frame, fg_color="transparent")
        foot.pack(fill="x", padx=24, pady=(12, 0))
        site = SITE_URL.removeprefix("https://")
        self._sentence(foot, "Start sets up the database and the services — a few minutes.",
                       f"Help: {site}/guides · the “Sautium” contact in Friends (in-app chat) · "
                       "github.com/the7oker/sautium/issues", wraplength=520)
        _link_button(self.content_frame, "Open the guides",
                     f"{SITE_URL}/guides/").pack(pady=(8, 10))

    def _check_macos_homebrew(self) -> bool:
        """On macOS, check if Homebrew is installed. Show dialog if not."""
        if sys.platform != "darwin":
            return True

        from desktop.db_init import _find_brew
        if _find_brew():
            return True

        # Homebrew not found — show dialog
        self._show_homebrew_dialog()
        return False

    def _show_homebrew_dialog(self):
        """Show a dialog explaining how to install Homebrew."""
        dialog = ctk.CTkToplevel(self)
        dialog.title("Homebrew Required")
        dialog.geometry("520x310")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()

        ctk.CTkLabel(
            dialog,
            text="Homebrew Required",
            font=ctk.CTkFont(size=20, weight="bold"),
        ).pack(pady=(20, 5))

        ctk.CTkLabel(
            dialog,
            text=(
                "Sautium needs Homebrew to install its audio tools\n"
                "on macOS. It's a one-time setup."
            ),
            justify="center",
        ).pack(pady=5)

        ctk.CTkLabel(
            dialog,
            text="Open Terminal and paste this command:",
            text_color="gray",
        ).pack(pady=(10, 3))

        brew_cmd = '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'

        cmd_frame = ctk.CTkFrame(dialog)
        cmd_frame.pack(fill="x", padx=30, pady=5)

        cmd_entry = ctk.CTkEntry(
            cmd_frame, width=420,
            font=ctk.CTkFont(size=12, family="Courier"),
        )
        cmd_entry.insert(0, brew_cmd)
        cmd_entry.configure(state="readonly")
        cmd_entry.pack(side="left", padx=(10, 5), pady=8)

        def _copy():
            dialog.clipboard_clear()
            dialog.clipboard_append(brew_cmd)
            copy_btn.configure(text="Copied!")
            dialog.after(1500, lambda: copy_btn.configure(text="Copy"))

        copy_btn = ctk.CTkButton(
            cmd_frame, text="Copy", width=60, command=_copy,
        )
        copy_btn.pack(side="right", padx=(0, 10), pady=8)

        ctk.CTkLabel(
            dialog,
            text=(
                "After installing Homebrew, close Terminal\n"
                "and click 'Retry' below."
            ),
            text_color="gray",
            font=ctk.CTkFont(size=12),
            justify="center",
        ).pack(pady=8)

        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(pady=10)

        def _retry():
            from desktop.db_init import _find_brew
            if _find_brew():
                dialog.destroy()
                self._finish()
            else:
                retry_status.configure(
                    text="Homebrew still not found. Check Terminal.",
                    text_color="red",
                )

        ctk.CTkButton(
            btn_frame, text="Retry", width=120, command=_retry,
        ).pack(side="left", padx=10)

        ctk.CTkButton(
            btn_frame, text="Cancel", width=100,
            command=dialog.destroy,
            fg_color="transparent", border_width=1,
        ).pack(side="left", padx=10)

        retry_status = ctk.CTkLabel(dialog, text="", text_color="gray")
        retry_status.pack()

    def _finish(self):
        """Save config and start initialization."""
        # macOS: check Homebrew before proceeding
        if not self._check_macos_homebrew():
            return

        # Create account before saving config (don't persist password)
        account_data = self.config.pop("_account", None)

        if getattr(self, "_mb_dump_var", None) is not None:
            self.config.setdefault("mb_slice", {})["download_dump"] = \
                bool(self._mb_dump_var.get())
        if getattr(self, "_lb_dump_var", None) is not None:
            self.config.setdefault("lb_slice", {})["download_dump"] = \
                bool(self._lb_dump_var.get())

        self.config["first_run_complete"] = True
        save_config(self.config)

        # Show progress, in the status row: never scrolled out of sight
        self._say_error("")
        self._status(self._progress_label, True, anchor="w")
        self._status(self._progress_bar, True, pady=5)
        self._progress_bar.configure(mode="indeterminate")
        self._progress_bar.start()
        self.btn_next.configure(state="disabled")
        self.btn_back.configure(state="disabled")

        def _init_thread():
            try:
                def progress(msg):
                    self.ui_call(lambda: self._progress_label.configure(text=msg))

                # Ensure the media CLI tools (ffmpeg, fpcalc, flac). Non-fatal:
                # setup continues; a missing tool only degrades that step
                # (ffmpeg -> no audio analysis, fpcalc -> no fingerprint).
                from desktop.db_init import ensure_media_tools
                _tools = ensure_media_tools(progress)
                _missing = [b for b, ok in _tools.items() if not ok]
                if _missing:
                    logger.warning(
                        "Media tools not installed: %s — related features "
                        "degraded until present", ", ".join(_missing)
                    )

                # The account identity: the account step yields one on every
                # path (a chosen pair, a random key, or an identity file's,
                # placed already). A start that finds none is the launcher's
                # to settle, once the database it checks is up
                # (node_identity.ensure_identity).
                if account_data and not account_data.get("restore"):
                    self._make_account(account_data, progress)

                # Initialize database
                from desktop.db_init import full_init

                password = self.config.get("postgres_password", "changeme")
                port = self.config.get("ports", {}).get("postgres", 5432)

                full_init(password, port=port, progress_cb=progress, notes=self.start_notes)

                if account_data and account_data.get("restore"):
                    if self._restore.get("path"):
                        from desktop.restore import restore_launcher_node
                        progress("Restoring from backup...")
                        # full_init just created an empty database, so
                        # nothing is replaced; the backup opens by the key
                        # its identity file placed
                        restored = restore_launcher_node(self._restore["path"], config=self.config,
                                                         replace=True, progress=progress)
                        self.restore_notes = restored["fit"]["notes"]
                    progress("Fetching birth certificate...")
                    from desktop.p2p.birth_cert import ensure_certificate
                    if ensure_certificate() is None:
                        logger.warning("Birth certificate fetch failed (offline?) — "
                                       "will retry at P2P start")

                self.ui_call(self._init_complete)
            except Exception as e:
                logger.error(f"Initialization failed: {e}")
                # A partial init may have started PostgreSQL. Stop it so it
                # doesn't outlive the failed wizard and hold the port — a later
                # retry (or a data-dir wipe) would otherwise collide with it
                # ("could not bind ... Address already in use").
                try:
                    from desktop.db_init import stop_postgres
                    stop_postgres()
                except Exception as se:
                    logger.warning(f"Cleanup stop_postgres failed: {se}")
                # Python unbinds `e` at the end of the except block, and the
                # lambda runs later on the UI thread — reading it there raised
                # NameError into ui_call's debug log, leaving the wizard silent
                # about why initialization failed.
                message = str(e)
                self.ui_call(lambda: self._progress_label.configure(
                        text=f"Error: {message}", text_color="red"
                    ),
                )
                self.ui_call(lambda: self._offer_report(message))
                self.ui_call(lambda: self.btn_back.configure(state="normal"))

        threading.Thread(target=_init_thread, daemon=True).start()

    def _make_account(self, account: dict, progress) -> None:
        """The account step's identity, in the installation's thread. With
        no password: a random key, at once (nothing would derive it again).
        With one: the account's file at once — its name, its sign-in hash,
        its id — and its key derived by the launcher in the background
        (desktop/identity_birth: minutes, beside the installation and after
        it); the window never derives. A Finish tried again (the
        installation failed, the step was changed) takes the account the
        first try made when it is the same one, and makes another only
        while no key of the first is placed or being made."""
        from desktop import node_identity
        d = node_identity._identity_dir()
        made = node_identity.read_account(d)
        if made is not None:
            same = made["username"] == account["username"] and (
                made.get("anonymous") if account["anonymous"]
                else bool(made.get("signin")) and node_identity.signin_matches(made["signin"],
                                                                              account["password"]))
            if same:
                if not account["anonymous"] and not node_identity.has_identity():
                    self.ui_call(lambda: self.master.make_key(account["username"], account["password"]))
                return
            if node_identity.has_identity() or self.master._birth.state() is not None:
                raise RuntimeError(f"This machine holds the identity {made['username']} already, from the "
                                   "first try: go on with it, or start Sautium's setup over")
            (d / node_identity.ACCOUNT_FILENAME).unlink()
        if account["anonymous"]:
            progress("Creating account identity...")
            info = node_identity.anonymous_account(d, account["username"], source="wizard",
                                                   email=account.get("email", ""))
            logger.info(f"Account created: {info['invite_code']}")
            # Idempotent: a recreated account gets its original date back
            progress("Fetching birth certificate...")
            from desktop.p2p.birth_cert import ensure_certificate
            if ensure_certificate() is None:
                logger.warning("Birth certificate fetch failed (offline?) — will retry at P2P start")
            return
        progress("Creating account...")
        node_identity.write_account(d, node_identity.new_account(
            account["username"], account["password"], source="wizard", email=account.get("email", "")))
        self.ui_call(lambda: self.master.make_key(account["username"], account["password"]))
        logger.info("Account created: %s — its key is made in the background", account["username"])

    def _offer_report(self, error: str):
        """Initialization failed before anything listens — no backend, no
        P2P — so neither the in-app chat named above nor a support warrant
        can reach this machine. What is left is a report sent by hand. It
        takes the progress bar's place in the status row."""
        self._progress_bar.stop()
        self._status(self._progress_bar, False)
        self._report_note.configure(text="")
        self._report_button.configure(command=lambda: self._save_report(error))
        self._status(self._report_row, True, pady=5)

    def _save_report(self, error: str):
        """Off the Tk thread (the system facts probe the tools), then shown
        selected in the file manager, one drag away from a mail or a chat.
        One report at a time: the button waits for it."""
        button, note = self._report_button, self._report_note
        button.configure(state="disabled")
        note.configure(text="Collecting the report…")

        def _run():
            from desktop import diag_bundle
            from desktop.config_manager import get_data_dir
            try:
                line = diag_bundle.save_and_show(data_dir=get_data_dir(), config=self.config,
                                                 state="Setup failed", detail=error)
            except Exception as e:
                logger.error("Diagnostic report failed: %s", e, exc_info=True)
                line = f"Report not saved: {e}"

            def show():
                # The window may have gone meanwhile (closed): nothing to
                # land on. A Back only hid the row; the line lands there.
                if note.winfo_exists():
                    note.configure(text=line)
                    button.configure(state="normal")
            self.ui_call(show)

        threading.Thread(target=_run, daemon=True).start()

    def _init_complete(self):
        self._progress_bar.stop()
        self._progress_label.configure(text="Initialization complete!")
        if self.on_complete:
            self.on_complete(self.config)
        self.destroy()

    def _on_close(self):
        """Handle window close — quit the whole app if wizard not completed."""
        if self.current_step == len(self.steps) - 1:
            return  # Don't close during init
        self._cancel_claude_login()
        self._cancel_codex_login()
        self.destroy()
        # Quit the parent app since setup was not completed
        if self.master:
            self.master.destroy()
