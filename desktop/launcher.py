"""
Main launcher window for Sautium.

Shows service status, QR code for mobile access, and controls.
Minimizes to system tray on close.
"""

import gc
import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter
import webbrowser
from contextlib import closing
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog
from typing import Optional

import customtkinter as ctk

from desktop import vc_runtime
from desktop.api_client import BackendAPIClient, library_wake, models_stage_word
from desktop.backup_task import WAIT_FOR_JOB
from desktop.config_manager import START_NOTES, SettingsError, load_config, save_config
from desktop.downloads import TRY_AGAIN
from desktop.node_identity import IdentitySettling
from desktop.one_launcher import OneLauncher
from desktop.service_manager import ServiceManager
from desktop import home_network
from desktop.utils import (get_project_root, get_tailscale_ip,
                           generate_qr_ctk, watch_session_end, watch_signals)

logger = logging.getLogger(__name__)


def models_stage_line(answer: dict) -> str:
    """The launcher's line for GET /api/settings/hardware/models/stage."""
    stage = answer.get("stage") or {}
    phase = stage.get("phase")
    if phase == "downloading" and stage.get("total"):
        return (f"Installing AI models in the background — {stage['done'] / 1024 ** 3:.1f} of "
                f"{stage['total'] / 1024 ** 3:.1f} GB")
    if phase in ("waiting", "unpacking", "checking"):
        return "Installing AI models in the background…"
    if phase == "failed":
        return "AI models not installed: see More › This machine in the app"
    if answer["device"] in ("cuda", "mps"):
        return f"GPU: {answer['accel_name']}"
    if answer["models"] == "on":
        return "GPU: not available (CPU mode)"
    if answer["models"] == "off" or not answer["switch"]:
        # Off, or never installed because they were off
        return "AI models: off (see More › This machine in the app)"
    return "GPU: torch not available"

# 636 = the 606 the buttons and QR block needed, plus the folder caption
# (11 px label + 14 px gap) under "Choose Music Folder…"; + 32 for the two
# lines under the QR that say what pairing gives (PAIRED_DEVICE; measured
# drawn, 2026-12-01: the lowest widget 558 → 590 px); + 16 for the firewall's
# words and button with three lines of progress below them (FIREWALL_WORDS).
WINDOW_WIDTH, WINDOW_HEIGHT = 480, 684
# 150, not 180: the window is a fixed height and the Quit button is the
# thing that falls off the bottom. Horizontal room is what we have to
# spend, and a ~30-module code at 150px is still 5px per module — well
# inside what a phone camera reads.
QR_SIZE = 150
# A code, its caption and its address, a line each. What takes the block's
# place keeps its height, or every button below it moves.
QR_LINE = 16
QR_BLOCK_HEIGHT = QR_SIZE + 2 * QR_LINE
WINDOW_SIZE = f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}"
# What pairing gives, under the QR codes: backend/pairing.PAIRED_DEVICE's
# words (tests/test_pairing_words.py holds them equal).
PAIRED_DEVICE = ("A paired device can do everything you can here. Pair your own devices, "
                 "and those of people you trust as yourself.")

# Under the codes while it holds: who the code leads to on the network this
# computer is on, by Windows' firewall (windows_firewall.player_word), and the
# button under the words. It goes by itself once Windows says so.
NETWORK_IS_PUBLIC = (
    "Windows treats this network as Public, so phones and other devices on it cannot open Sautium. "
    "If it is your home network, set it to Private: Settings › Network & internet › Properties.")
FIREWALL_WORDS = {
    "": ("", ""),
    "cancelled": ("Windows' firewall blocks Sautium, so phones and players cannot reach it. "
                  "This comes of “Cancel” in Windows' question about “Python”.", "Let devices in…"),
    "blocked": ("Windows' firewall blocks Sautium, so phones and players cannot reach it.", "Let devices in…"),
    "closed": ("Windows' firewall is not open for Sautium, so phones and players cannot reach it.", "Let devices in…"),
    "shut": ("Windows' firewall blocks every incoming connection on a private network, so phones and players cannot "
             "reach Sautium. The tick is in Windows Security › Firewall & network protection › Private network.", ""),
    "public": (NETWORK_IS_PUBLIC, ""),
    "public, open": ("Windows treats this network as Public, and devices on it can open Sautium's sign-in page. "
                     "If it is not your home network, close it.", "Close it here…"),
    "work": ("Windows says this is a work network. Other devices on it cannot open Sautium.", ""),
}
NO_NETWORK = "This computer is not connected to a network, so no other device can reach it."

# pystray's notification: the body, then the title
TRAY_WORD = ("Closing the window does not stop it. Click this icon to open the window again, "
             "right-click it to quit. While Sautium runs, this computer does not go to sleep by itself.",
             "Sautium is still running")

# What the identity notice says: the identity folder holds none while the
# database says this node had one (node_identity.ensure_identity).
IDENTITY_MISSING = (
    "There is no identity in {folder}, but this node's database says it had one: the key it "
    "signed with is on record (or records it signed, or the key its network last ran on). So no "
    "new identity was made, and the network stays off until the identity is back or you choose "
    "a new one.\n\n"
    "To bring it back:\n"
    "•  put a copy of that folder back, then restart Sautium;\n"
    "•  or import its identity file (Settings & Tools › Backup & Restore › Import identity…), "
    "which Export identity… made on this node or another;\n"
    "•  or, if you chose this node's nickname and password, give the same pair in the web "
    "interface (Open Web UI): the same pair is the same identity. If you changed the nickname "
    "or password before, the record of the identities it replaced comes back only with a copy "
    "of the folder or a backup; without it, what they signed is another author's here. It asks "
    "for the setup code, in setup_code.txt in that folder. Then restart Sautium: its window "
    "makes the key, asking for that password once, for some minutes;\n"
    "Once the identity is back, a backup of it (Settings & Tools › Backup & Restore) opens "
    "and restores its database, the current one kept beside it; a backup never brings an "
    "identity itself.\n"
    "Without a password you chose, only the copy of the folder or the identity file brings it "
    "back.\n\n"
    "A new identity made here has no nickname or password: a browser signs in to it only "
    "through Open Web UI or a QR code here, and chat, friends, the invite code, support "
    "requests and backups are off with it. {costs}")
# What a new identity does to the records the lost one signed, in both states
# of a node: started on this release before its identity went (the records'
# cutover ran with it), or not (its next start runs the cutover with the new
# key — backend/db_migrate). auth.js says the same at the web setup.
NEW_IDENTITY_COSTS = (
    "It makes the records this node signed with the one that is gone another author's. If the "
    "node started on this version of Sautium while it still had its identity, they stay as they "
    "are, under that identity's signatures, and what is analysed or changed from now on is "
    "signed with the new one. If the identity went before that, the next start deletes the "
    "features and instruments it signed, and those of its embeddings mixed with unsigned parts; "
    "the embeddings it signed whole stay, as another author's. What is deleted is analysed again "
    "where the music file is here (instruments only where “Recognise instruments” is on, "
    "which a lite machine's default is not); a streamed track's on its next full stream where "
    "one is still to be had (a provider of your own, or its one demo listen not yet spent), and "
    "otherwise only if a pull from the network brings them back.")
# The status line until the identity is back or the owner chose: asked once a
# start, the progress line says where the choice is.
IDENTITY_MISSING_STATUS = "Network off: this node's identity is missing"
IDENTITY_UNCHECKED_STATUS = "Network off: the identity could not be checked"
IDENTITY_MISSING_HINT = "Bring it back and restart Sautium; a start shows how, and the choice"

# Appearance
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


class LauncherApp(ctk.CTk):
    """Main Sautium launcher window."""

    def __init__(self, one: OneLauncher):
        """`one`: this process's hold on the data folder, taken (main)."""
        super().__init__()
        self._one = one

        self.title("Sautium")
        if sys.platform == "win32":
            self.iconbitmap()   # the mark, and the default for every dialog (desktop/icon.py)
        self._pin_window_size()

        self.config = load_config()
        self.service_manager = ServiceManager(self.config)
        self.api_client = BackendAPIClient()
        # The client defaults to port 8000; this node is configured elsewhere.
        # Waiting for the services-ready event to say so left every earlier
        # call pointed at a port nothing answers — including the pairing code
        # behind "Open Web UI", which then opened the page with no credential
        # in it and the browser asked for a password instead.
        self.api_client.set_port(self.config.get("ports", {}).get("web", 8000))
        self.p2p_manager = None
        # Set while _start_p2p's background thread is between "thread
        # launched" and "self.p2p_manager assigned". Prevents a second
        # _on_services_ready call (from a Scan-driven backend restart) from
        # launching a parallel P2PManager that races on the same listen port.
        self._p2p_starting = False
        self._restore_offered = False
        # The identity P2P starts on, settled one operation at a time — a
        # check at a backend start, or the owner's choice of a new one — and
        # P2P starts on its "ready" alone (node_identity.IdentitySettling).
        # Not while quitting: a completion then shows nothing and starts nothing.
        self._identity = IdentitySettling(
            self._get_local_db_dsn,
            lambda work: threading.Thread(target=work, daemon=True, name="node-identity").start(),
            self.ui_call, lambda: self._shutting_down,
            ready=self._identity_ready, unborn=self._identity_unborn, missing=self._identity_missing,
            unsettled=self._identity_unsettled, failed=self._identity_failed,
            told=lambda words: self._show_notes("Sautium", [words]))
        # The account's key, made in this process (desktop/identity_birth):
        # by the wizard's account step, or by this window when a stop came
        # before it was made. One process makes a node's key — in launcher
        # mode its backend makes none (device_auth.births_here).
        from desktop.identity_birth import Birth
        self._birth = Birth()
        self._key_asked = False       # the password asked once a start for a key not made
        # The key's words while it is made: said where the window shows them,
        # and by the window it builds after the wizard (_build_ui)
        self._key_words = ""
        # Held by a P2P start from "not quitting?" through P2PManager.start(),
        # and by the quit's P2P stop: the start either finished before the
        # stop and is stopped, or sees the quit and does not begin.
        self._p2p_lifecycle = threading.Lock()
        self.tray = None
        self._wizard = None           # the set-up's window while it is the one there is
        self._update_thread = None
        self._update_in_progress = False
        self._tree_moved = False      # an update moved the tree under this process and stopped there
        self._shutting_down = False   # gates the stats worker from touching Tk after the loop is torn down
        self._quit_asked = False      # a quit came: an update relaunch under way ends instead
        # Cross-thread UI marshaling (see ui_call): started before any worker
        # thread exists, drained on the Tk thread's own timer. A SimpleQueue:
        # a signal handler puts into it on the Tk thread, maybe in the middle
        # of that thread's own get — a Queue's lock would deadlock there.
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self.after(100, self._drain_ui_queue)
        self._streams_started = False
        self._network_watched = False
        self._scan_active = False     # a Library wake is only ours while a scan we started runs
        self._folders: list = []      # the library's folders as the node last listed them
        self._qr_timer = None
        self._node_down = False       # _show_node_down's panel holds the QR block
        self._services_ready = False  # _on_services_ready has run, and the node did not go down since
        self._session_start = None    # (data_dir, previous session) until node.started is recorded
        self._jobs: dict = {}         # kind ("backup" | "export" | "import") -> desktop/backup_task.CliRun
        self._job_listeners: list = []  # Settings & Tools windows watching those jobs (Tk thread)
        self._settings_dialog = None
        self._identity_notice = None  # _show_identity_notice's window while it is up
        self._identity_asked = False  # the notice was shown: once a start

        # Check first run
        if not self.config.get("first_run_complete"):
            # On macOS, move offscreen instead of withdraw — withdrawn parent hides transient children
            if sys.platform == "darwin":
                self.minsize(1, 1)   # the pin's floor would clamp the offscreen shrink
                self.geometry("1x1+9999+9999")
                self.overrideredirect(True)
            else:
                self.withdraw()
            self.after(200, self._run_wizard)
        else:
            self._build_ui()
            self._watch_other_starts()
            self.after(100, self._startup_sequence)

        # Close → keep running in the background
        self.protocol("WM_DELETE_WINDOW", self._minimize_to_tray)
        # Windows ends a session by killing its processes: the database
        # stops first (see utils.watch_session_end).
        watch_session_end(self._stop_for_session_end)
        # A kill, a closed terminal, Ctrl+C: said in launcher.log, then the
        # quit Quit makes; the console's close stops the services at once
        # (utils.watch_signals)
        watch_signals(lambda: self.ui_call(self._quit), self._stop_for_session_end)

    def _watch_other_starts(self) -> None:
        """Another start of Sautium shows this launcher's window and ends
        (one_launcher). From the moment there is a window to show: a word
        said earlier waits."""
        def asked():
            logger.info("Sautium was started again: this launcher's window comes forward")
            self.ui_call(self._show_from_tray)
        self._one.watch(asked)

    def _pin_window_size(self):
        """Lock the launcher to its design size — min/max, not just the
        resizable flag: Aqua drops the flag on window rebuilds, the size
        constraints survive."""
        self.geometry(WINDOW_SIZE)
        self.resizable(False, False)
        self.minsize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self.maxsize(WINDOW_WIDTH, WINDOW_HEIGHT)

    def _run_wizard(self):
        from desktop.wizard import SetupWizard

        def on_wizard_complete(config):
            self._wizard = None
            self.config = config
            self.service_manager = ServiceManager(self.config)
            if sys.platform == "darwin":
                self.overrideredirect(False)
            self.deiconify()
            # Toggling overrideredirect makes Aqua rebuild the window with
            # default WM attributes, so the size pin has to be reapplied.
            self._pin_window_size()
            self._build_ui()
            self.lift()
            self.focus_force()
            self.after(100, self._startup_sequence)
            self.after(200, lambda: self._show_notes("Restored from backup", wiz.restore_notes))
            self.after(200, lambda: self._show_notes("Sautium", wiz.start_notes))

        self.update_idletasks()
        wiz = self._wizard = SetupWizard(self, on_complete=on_wizard_complete)
        wiz.after(50, wiz.lift)
        wiz.after(50, wiz.focus_force)
        self._watch_other_starts()

    def _build_ui(self):
        """Build the main launcher UI."""
        if sys.platform == "darwin":
            # The Dock tile is what the tray icon is on Windows, and Tk hands
            # us both halves of it: Finder sends ReopenApplication when the
            # tile is clicked, and Cmd+Q has to reach _quit or the backend and
            # PostgreSQL outlive the window that started them. Registered here
            # rather than in __init__ because both handlers drive widgets this
            # method creates.
            self.createcommand("::tk::mac::ReopenApplication", self._show_from_tray)
            self.createcommand("::tk::mac::Quit", lambda: self._quit_by("macOS' Quit (Cmd+Q, the Dock, a log-out)"))

        # Title
        ctk.CTkLabel(
            self, text="Sautium",
            font=ctk.CTkFont(size=24, weight="bold"),
        ).pack(pady=(15, 5))

        # Status section
        status_frame = ctk.CTkFrame(self)
        status_frame.pack(fill="x", padx=20, pady=10)

        self._status_dot = ctk.CTkLabel(
            status_frame, text="", width=16, height=16,
            fg_color="gray", corner_radius=8,
        )
        self._status_dot.pack(side="left", padx=(10, 5), pady=10)

        self._status_text = ctk.CTkLabel(
            status_frame, text="Starting...",
            font=ctk.CTkFont(size=14),
        )
        self._status_text.pack(side="left", padx=5, pady=10)

        # QR codes. One per reachable address, built lazily by
        # _draw_pairing_qr — the second only exists on hosts that actually run
        # Tailscale, so a user who never heard of it sees exactly what they
        # saw before. Both carry the same pairing code; which one works
        # depends on the scanning phone, which this machine cannot know.
        self._qr_frame = ctk.CTkFrame(self, fg_color="transparent")
        self._qr_frame.pack(pady=5)
        self._qr_labels: dict = {}
        self._qr_drawn: Optional[tuple] = None   # what _reach answered for the row on show
        # The block's height is reserved before the first code is drawn: an
        # empty CTkFrame is 200 px by default and the drawn block is not, so
        # every button below — and Quit's margin — moved the moment the
        # services came up. One blank column, the shape _draw_pairing_qr
        # builds, until it rebuilds the row with the real ones.
        self._code_column("", "")
        # What keeps other devices from this computer's address, while
        # something does, and the way to mend it where Sautium has one
        self._network_words = ctk.CTkLabel(self, text="", font=ctk.CTkFont(size=11),
                                           wraplength=WINDOW_WIDTH - 60, justify="center")
        self._network_button = ctk.CTkButton(self, text="", width=130, height=22, font=ctk.CTkFont(size=11),
                                             command=self._let_devices_in, fg_color="transparent", border_width=1)
        # Whoever scans a code here is this node's owner to it (STEP-UP-PIN-1
        # §7.3): said once, under the codes, whatever their count
        ctk.CTkLabel(self, text=PAIRED_DEVICE, text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=WINDOW_WIDTH - 60, justify="center").pack(padx=20, pady=(0, 4))

        # Buttons
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=5)

        self._btn_open = ctk.CTkButton(
            btn_frame, text="Open Web UI", width=200,
            command=self._open_web_ui, state="disabled",
        )
        self._btn_open.pack(pady=3)

        self._btn_scan = ctk.CTkButton(
            btn_frame, text=self._scan_button_label(), width=200,
            command=self._scan_library, state="disabled",
            fg_color="transparent", border_width=1,
        )
        self._btn_scan.pack(pady=3)
        # What the button above will act on: the folder, or the fact that
        # none is needed. A caption of its own — the progress line below
        # the buttons is an event line and holds nothing longer than the
        # next event.
        self._folder_caption = ctk.CTkLabel(
            btn_frame, text=self._folder_caption_text(), text_color="gray",
            font=ctk.CTkFont(size=11),
        )
        # Tight above, roomy below: the caption belongs to the button it
        # continues, not to the one after it.
        self._folder_caption.pack(pady=(0, 14))

        # Settings AND the node's tools (backup, restore, identity papers)
        # live behind one button — the label says both.
        self._btn_settings = ctk.CTkButton(
            btn_frame, text="Settings & Tools", width=200,
            command=self._open_settings,
            fg_color="transparent", border_width=1,
        )
        self._btn_settings.pack(pady=3)

        from desktop.updater import installed_build
        packaged = installed_build()
        if packaged:
            self.title(f"Sautium {packaged}")
        self._update_idle_label = "Check for Updates"
        self._btn_update = ctk.CTkButton(
            btn_frame,
            text=self._update_idle_label,
            width=200,
            command=self._check_updates,
            fg_color="transparent", border_width=1,
        )
        self._btn_update.pack(pady=3)

        # Progress / status message
        # Wrapped: a start that stops says why here, and a reason longer than
        # the window (pgvector's download, a migration's error) was cut at
        # both ends, its way out with it
        self._progress_text = ctk.CTkLabel(
            self, text="", text_color="gray",
            font=ctk.CTkFont(size=11), wraplength=WINDOW_WIDTH - 40, justify="center",
        )
        self._progress_text.pack(pady=(5, 0))
        if self._key_words:
            self._progress_text.configure(text=self._key_words)

        # Quit button
        ctk.CTkButton(
            self, text="Quit", width=100,
            command=lambda: self._quit_by("Quit in the window"),
            fg_color="#8B0000", hover_color="#A52A2A",
        ).pack(pady=(5, 15))

    def _code_column(self, caption: str, address: str):
        """One code's column: the picture's label, which the caller fills, over
        what it achieves — not the technology: the person holding the phone
        knows where they will be, not which interface the packet leaves by —
        and the address, for a device that has nothing to scan with."""
        column = ctk.CTkFrame(self._qr_frame, fg_color="transparent")
        column.pack(side="left", padx=8)
        picture = ctk.CTkLabel(column, text="", width=QR_SIZE, height=QR_SIZE)
        picture.pack()
        for text, look in ((caption, {"text_color": "gray"}), (address, {})):
            ctk.CTkLabel(column, text=text, height=QR_LINE, font=ctk.CTkFont(size=11), **look).pack()
        return picture

    def _say_network(self, words: str, button: str = "") -> None:
        """Between the codes and what pairing gives; no room is taken while
        there is nothing to say."""
        self._network_words.configure(text=words)
        self._network_button.configure(text=button)
        self._network_button.pack_forget()
        self._network_words.pack_forget()
        if words:
            self._network_words.pack(after=self._qr_frame, padx=20, pady=(0, 4))
        if button:
            self._network_button.pack(after=self._network_words, pady=(0, 6))

    def _let_devices_in(self) -> None:
        """Windows' firewall, by the administrator's prompt a press asks for.
        The words above the button go by the firewall's own change
        (_network_moved)."""
        self._network_button.configure(state="disabled")

        def _done(said: str):
            self._network_button.configure(state="normal")
            if said:
                self._progress_text.configure(text=said)

        def _run():
            said = self.service_manager.let_devices_in()
            self.ui_call(lambda: _done(said))

        threading.Thread(target=_run, daemon=True, name="firewall").start()

    def ui_call(self, fn):
        """THE way a worker thread touches the UI. Tcl binds its interpreter
        to the thread that created it: widget.after() from any other thread
        enters Tcl off-apartment and can deadlock both threads — seen live
        on macOS 2026-08-20 (frozen window + frozen asyncio loop, first ^C
        ignored, non-deterministic). tkinter exposes no thread-safe event
        primitive (event_generate enters Tcl the same way), so the sanctioned
        pattern is a queue drained by the Tk thread's own timer — a UI pump,
        not a state-settling poll. Callable from the Tk thread too (the
        callback then runs ≤100 ms later)."""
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
        self._collect_garbage()
        # The pump outlives _shutting_down ON PURPOSE: the quit worker's
        # LAST act is ui_call(self._final_quit) — a pump that stopped on the
        # flag left that callback queued forever and the window hung on Quit
        # (Mac, 2026-08-20). Only the window's death ends the pump.
        try:
            if self.winfo_exists():
                self.after(100, self._drain_ui_queue)
        except Exception:
            pass                       # Tcl interp already torn down

    def _collect_garbage(self):
        """Python's cyclic collector, on the Tk thread alone: _run turns the
        automatic one off, which works on whichever thread's allocation comes
        next. There it met what a closed window left, a variable or an image
        whose __del__ calls Tcl and so waits for this thread — while that
        thread held the import lock and this one was importing: a window that
        never answered again (a Mac, 2026-12-27). By its own thresholds."""
        for generation, (count, threshold) in reversed(list(enumerate(zip(gc.get_count(), gc.get_threshold())))):
            if threshold and count > threshold:
                gc.collect(generation)
                return

    def report_callback_exception(self, exc, val, tb):
        """Tk prints a callback's error to stderr, which a launch from Finder
        or Explorer does not have: the log keeps it, and with it the report."""
        logger.error("Tk callback failed", exc_info=(exc, val, tb))

    def _keep_config(self) -> None:
        """The launcher's own bookkeeping onto the disk. A save the disk
        refuses costs that note, never the start or the update it is part of."""
        try:
            save_config(self.config)
        except SettingsError as e:
            logger.warning("Kept in this session alone: %s", e)

    def _show_pending_changelog(self):
        """An update that restarted the launcher left its changelog behind
        (_restart_self) — this process is the one with a window to show it
        in. Cleared as it is read, so it appears exactly once."""
        changelog = self.config.get("_pending_changelog")
        if not changelog:
            return
        self.config["_pending_changelog"] = None
        self._keep_config()
        self._show_changelog(changelog)

    def _startup_sequence(self):
        """Start all services in a background thread."""
        self._show_pending_changelog()
        self.service_manager.on_backend_event = self._on_backend_event
        self.service_manager.on_backend_state = self._on_backend_state

        def _start():
            from desktop.config_manager import get_data_dir
            from desktop.p2p import diag_events
            self.ui_call(lambda: self._set_status("starting", "Starting services..."))
            data_dir = get_data_dir()
            # Left behind by a session that never reached _shutdown → the
            # previous run ended uncleanly; node.started carries that. The
            # session's first "up" records it, however late it comes. A
            # marker the disk refused costs that note, never the start — it
            # used to end this thread behind "Starting services..." with no
            # way out (record_or_spool's rule: the event, not the work).
            try:
                previous = diag_events.write_session_marker(data_dir)
            except OSError as e:
                logger.warning(f"diag: session marker not written — {e}")
                previous = None
            self._session_start = (data_dir, previous)
            self._agents_to_pin(self._say_progress)
            self._start_services()

        threading.Thread(target=_start, daemon=True).start()

        # Check for updates in background (non-blocking)
        self._check_updates_background()

    def _say_progress(self, msg: str) -> None:
        self.ui_call(lambda: self._progress_text.configure(text=msg))

    def _start_services(self, start=None) -> None:
        """Every service, on the caller's worker thread, by the manager's
        whole start or the `start` given; one that did not start is on the
        panel and in the diagnostics' spool."""
        from desktop.config_manager import get_data_dir
        from desktop.p2p import diag_events
        if self._mend_tree():
            return
        data_dir = get_data_dir()
        try:
            success = (start or self.service_manager.start_all)(progress_cb=self._say_progress)
        except Exception as e:
            logger.error(f"Startup failed: {e}", exc_info=True)
            err_msg = str(e)[:200]
            # The panel before the spool: the spool writes to the disk
            # that may be what failed.
            self.ui_call(lambda: self._show_node_down("Startup failed", err_msg))
            diag_events.spool(data_dir, "service.start_failed",
                              {"step": "start_all", "error": str(e)[:500]})
            return
        if not success:
            diag_events.spool(data_dir, "service.start_failed",
                              {"step": "start_all",
                               "error": self.service_manager.last_failure
                               or "a service did not start"})

    def _mend_tree(self) -> bool:
        """An update that was cut left the program's files of two versions:
        finished or undone before anything starts on them, and this process,
        which has loaded some of the mix, comes back as a new one. Whether
        the start ends here."""
        from desktop.updater import FINISHING, TreeCut, settle, tree_cut
        if not tree_cut():
            return False
        self._say_progress(FINISHING)
        try:
            if settle() is None:
                return False            # a git that was at work a moment ago, and no move
        except TreeCut as e:
            logger.error(f"A cut update could not be settled: {e}")
            words = e.words
            self.ui_call(lambda: self._show_node_down("Update failed", words))
        else:
            self.ui_call(self._restart_self)
        return True

    def _try_again(self, button) -> None:
        """The node-down panel's own start. Closing the window and clicking
        the shortcut is none: that shows this same window (one_launcher)."""
        if self._tree_moved:
            self._restart_self()
            return
        button.configure(state="disabled")
        self._set_status("starting", "Starting services...")
        self._progress_text.configure(text="")
        threading.Thread(target=self._start_services, daemon=True, name="start-again").start()

    def _agents_to_pin(self, progress) -> None:
        """An update that moved an agent CLI's pin, or a prefix without the
        program this machine runs (an install made before 2026-12-15 that
        left Claude Code's placeholder, B-462): the CLI installed in its
        prefix is installed again at this release's version, before the
        backend that runs it starts (B-174). A CLI never installed here is
        left to the person's pick; a failed install (offline) leaves the
        one in place and says so in the log — the next start tries again."""
        from desktop import utils
        from desktop.agent_login import at_pin, native_binary
        for cli, name, prefix, install in (
                ("claude-code", "Claude Code", utils.get_claude_prefix(), utils.install_claude_runtime),
                ("codex", "Codex", utils.get_codex_prefix(), utils.install_codex_runtime)):
            try:
                if not (prefix / "node_modules").is_dir():
                    continue
                if at_pin(prefix, cli) and native_binary(prefix / "node_modules", cli) is not None:
                    continue
                progress(f"Installing this release's {name}...")
                ok, msg = install()
            except OSError as e:
                logger.error(f"{name} was not installed at this release's pin: {e}")
                continue
            if ok:
                logger.info(f"{name} installed at this release's pin")
            else:
                logger.warning(f"{name} was not installed at this release's pin: {msg}")

    def _record_node_started(self, data_dir: Path, previous_session: Optional[dict]) -> None:
        """Support diagnostics: the node's start-of-life note — build,
        machine, agent states, whether the last session ended cleanly —
        plus whatever the wizard or a failed start left in the spool. The
        launcher's diag worker ships it to the master once P2P is up."""
        import psycopg2

        from desktop import diag_bundle
        from desktop.p2p import diag_events
        try:
            conn = psycopg2.connect(self._get_local_db_dsn(), connect_timeout=5)
        except psycopg2.Error as e:
            logger.warning(f"diag: node.started not recorded — {e}")
            return
        try:
            conn.autocommit = True
            spooled = diag_events.drain_spool(conn, data_dir)
            detail = diag_bundle.system_facts(diag_bundle.launcher_sources(self.config, data_dir), conn)
            detail["unclean_shutdown"] = previous_session is not None
            detail["previous_session"] = previous_session
            detail["spooled_events"] = spooled
            diag_events.record(conn, "node.started", detail)
            diag_events.prune(conn)
        except Exception as e:
            logger.warning(f"diag: node.started failed — {e}")
        finally:
            conn.close()

    def _on_backend_event(self, state: str, message: str):
        """Watchdog callback (backend-watchdog thread) — marshal to Tk. The
        crash alone: what comes of it, "restarted" or "gave_up", reaches the
        window as on_backend_state."""
        if self._shutting_down or state != "crashed":
            return

        def apply():
            self._set_status("starting", "Backend crashed — restarting...")
            self._progress_text.configure(text=message)
        self.ui_call(apply)

    def _on_backend_state(self, up: bool, status: str, detail: str):
        """ServiceManager's word on the backend, from whichever thread started
        it — the first start, every restart (settings, restore, update, a new
        music folder, the watchdog's, a failed relaunch's) and a start that
        answered after its window — and the one place the window follows it.
        The session's first "up" records node.started."""
        if up:
            session, self._session_start = self._session_start, None
            if session is not None:
                self._record_node_started(*session)
            self.ui_call(self._on_services_ready)
        else:
            self.ui_call(lambda: self._show_node_down(status, detail))

    def _on_services_ready(self):
        """Called when all services are running. Not while quitting: a flow
        that was in flight when Quit came (settings applied, a restore)
        still reports in, and turning the node back on — buttons, P2P, the
        wizard's pending downloads — is the one thing it must not do."""
        if self._shutting_down:
            return
        self._node_down = False
        self._services_ready = True
        port = self.config.get("ports", {}).get("web", 8000)

        self._set_status("running", "All services running")
        self._btn_open.configure(state="normal")
        self._btn_scan.configure(state="normal", text=self._scan_button_label())
        self._folder_caption.configure(text=self._folder_caption_text())
        self._progress_text.configure(text="")
        # What the start did that is said once (the database's move, a data
        # folder moved aside): in a window of its own, as a restore's notes —
        # the line here is the models' (_on_models_stage)
        kept = self.config.pop(START_NOTES, [])
        if kept:
            self._keep_config()
        self._show_notes("Sautium", kept + self.service_manager.take_start_notes())

        # Connect API client to the right port
        self.api_client.set_port(port)
        # The GPU line, or the AI models on their way in: the backend's word,
        # read now and at each move of the stack (_on_models_stage)
        self._on_models_stage()
        threading.Thread(target=self._read_folders, daemon=True, name="library-folders").start()

        # QRs carry a pairing code so scanning the phone straight into a
        # signed-in session needs no typing. They keep themselves current
        # from here on, scheduled against the code's own deadline.
        self._start_event_streams()
        self._refresh_pairing_qr()
        if not self._network_watched:
            self._network_watched = True
            home_network.watch(self._network_moved)

        # Start P2P services only if not already running, and only on an
        # identity — the check starts them once one is on disk (_identity_ready);
        # one already running refuses a second.
        # _on_services_ready also follows a restart of the backend
        # (_on_settings_saved), but P2P is independent of the backend
        # process — its only DB-side dependency is the database's address,
        # and a change of that stops it first (_on_settings_saved).
        # Re-running stop+start here used to race with the still-mounting
        # first P2PManager (its background thread hadn't yet assigned
        # self.p2p_manager) and bound two managers to the same port. Update
        # path explicitly nulls p2p_manager itself before calling
        # _on_services_ready.
        if self.p2p_manager is None and not self._p2p_starting:
            self._identity.check()

        self._start_wished_downloads()
        self._offer_unfinished_restore()

    def _offer_unfinished_restore(self):
        """The backup the set-up was to restore and did not — a failure, the
        app closed under it — offered until the owner answers, once a start."""
        path = self.config.get("restore_pending")
        if not path or self._restore_offered:
            return
        self._restore_offered = True
        from desktop.restore import RestoreDialog
        RestoreDialog(self, on_ready=self._restore_from_backup, confirm_replace=True, unfinished=Path(path),
                      on_leave=self._forget_unfinished_restore)

    def _forget_unfinished_restore(self):
        if self.config.get("restore_pending"):
            self.config["restore_pending"] = ""
            self._keep_config()

    def _start_wished_downloads(self):
        """The offline databases the wizard was asked for, the catalogue
        first (the backend queues the statistics behind it: two bulk loads on
        one volume never run at once). A wish the node took is the node's: it
        keeps it until the download begins (dump_job._wished), hours of music
        and a restart away as that may be. One the node refused (no room, say)
        is asked again at the next start."""
        wished = [(section, ask, name) for section, ask, name in (
            ("mb_slice", self.api_client.mb_dump_start, "music catalogue"),
            ("lb_slice", self.api_client.lb_dump_start, "listening statistics"))
            if self.config.get(section, {}).get("download_dump")]

        def answered(section: str, name: str, answer: dict):
            if answer.get("success"):
                self.config[section]["download_dump"] = False
                self._keep_config()
                self._progress_text.configure(text=f"Downloading the {name} in the background…")
            else:
                why = answer.get("detail") or "Sautium's node did not answer"
                logger.warning("The %s did not start downloading: %s", name, why)
                self._progress_text.configure(
                    text=f"The {name} did not start downloading: {why.rstrip('.')}. Sautium asks again at its next start.")

        def asking():
            # Off the Tk thread: the node looks at its disks and its database first
            for section, ask, name in wished:
                answer = ask() or {}
                self.ui_call(lambda s=section, n=name, a=answer: answered(s, n, a))

        if wished:
            threading.Thread(target=asking, daemon=True, name="wished-downloads").start()

    def _start_event_streams(self):
        """Subscribe to the backend's wake channels — once per process, not
        once per backend start: the reader reconnects on its own, which is
        exactly what a scan's backend restart needs."""
        if self._streams_started:
            return
        self._streams_started = True

        def _consume(path: str, handler, wake):
            for _ in self.api_client.stream(path, wake=wake):
                if self._shutting_down:
                    return
                try:
                    self.ui_call(handler)
                except RuntimeError:
                    return          # main loop gone

        # The Library's wakes ride the page's one stream (routers/player.py
        # events_stream) among its other messages
        threading.Thread(target=_consume,
                         args=("/api/events", self._on_library_event, library_wake),
                         daemon=True).start()
        # ...and so does the model stack's word on its way in (backend/ml_stack.py)
        threading.Thread(target=_consume,
                         args=("/api/events", self._on_models_stage, models_stage_word),
                         daemon=True).start()

    def _on_models_stage(self):
        """The window's line under the buttons: the AI models installing in
        the background while they do, the accelerator the node runs on
        otherwise. Read off the Tk thread."""
        def read():
            answer = self.api_client.models_stage()
            if answer is None or self._shutting_down:
                return
            try:
                self.ui_call(lambda: self._progress_text.configure(text=models_stage_line(answer)))
            except RuntimeError:
                pass

        threading.Thread(target=read, daemon=True, name="models-stage").start()

    def _on_library_event(self):
        """A scan or enrich worker reached a checkpoint. Only a scan this
        window started has a progress line on screen to move; everything
        else — a Web UI scan, the analysis run — reports itself there."""
        if self._scan_active:
            self._refresh_scan()

    def _network_moved(self):
        """The system's word that a network came, went or changed, or Windows'
        firewall did (home_network.watch, on its thread): the codes are drawn
        again where they are not what they were."""
        if self._shutting_down or not self._services_ready:
            return                          # the next services-ready draws them
        seen = self._reach()
        if seen != self._qr_drawn:
            self.ui_call(lambda: self._services_ready and self._refresh_pairing_qr(seen))

    def _refresh_pairing_qr(self, seen: Optional[tuple] = None):
        """Draw the QR with a code that is current, and arrange to redraw it
        before that stops being true: expiry is a deadline the server hands
        us, so we schedule against it — no polling, we are not asking whether
        anything happened. Nothing else ends a code: a wrong one burns
        nothing (device_auth.redeem_pin)."""
        if self._qr_timer is not None:
            self.after_cancel(self._qr_timer)
            self._qr_timer = None

        def _fetch():
            # Both halves off the Tk thread: asking Tailscale whether it is up
            # spawns a process, and a frozen window is a worse bug than a
            # slightly late QR. The code last: its life runs from here, and
            # the firewall's word waits for as long as Windows' prompt stands
            # (firewall_word).
            reach = seen or self._reach()
            info = self.api_client.request_pairing_code() or {}
            if self._shutting_down:
                return
            try:
                self.ui_call(lambda: self._draw_pairing_qr(info, reach))
            except RuntimeError:
                pass

        threading.Thread(target=_fetch, daemon=True).start()

    def _draw_pairing_qr(self, info: dict, reach: tuple):
        # A fetch in flight when the node went down lands after the panel:
        # codes for a backend that is gone must not draw over the way out.
        if self._shutting_down or self._node_down:
            return
        code = info.get("code")
        port = self.config.get("ports", {}).get("web", 8000)
        fragment = f"#pair={code}" if code else ""
        targets, words = reach

        # Rebuild whenever the set of addresses changes, rather than adding to
        # what is there. The addresses are not fixed: Tailscale can be
        # installed (or stopped) while the launcher runs, and a DHCP renewal
        # or a Wi-Fi/Ethernet switch moves the LAN one. Growing the row only
        # ever forwards left a column for a tunnel that was gone.
        if reach != self._qr_drawn:
            for child in self._qr_frame.winfo_children():
                child.destroy()
            self._qr_labels = {ip: self._code_column(caption, f"http://{ip}:{port}") for ip, caption in targets}
            if not targets:
                self._code_column("", "")
            self._say_network(*words)
            self._qr_drawn = reach

        for ip, widget in self._qr_labels.items():
            img = generate_qr_ctk(f"http://{ip}:{port}/{fragment}", size=QR_SIZE)
            if img:
                widget.configure(image=img)

        # Redraw at 80% of the code's life, so what is on screen is never the
        # code that just died.
        ttl = int(info.get("expires_in") or 0)
        if ttl > 0:
            self._qr_timer = self.after(int(ttl * 800), self._refresh_pairing_qr)

    def _reach(self) -> tuple:
        """The ways other devices reach this node, [(address, caption), …],
        and what keeps them from it: words and a button's, "" for none.

        Tailscale is offered only when it is actually up, so the second code
        appears for the people who set it up and for nobody else — which is
        also why no switch is needed: the state that would need explaining
        only exists for someone who built it. Home first: it works for more
        devices, including the ones with no Tailscale at all."""
        home = home_network.reach()
        if home.address is None:
            return [], (NO_NETWORK, "")
        targets = [(home.address, "In this network")]
        ts = get_tailscale_ip()
        if ts:
            targets.append((ts, "From anywhere (Tailscale)"))
        return targets, FIREWALL_WORDS[self.service_manager.firewall_word(home.network)]

    def _identity_ready(self):
        """An identity is on disk: the notice has nothing left to say, the
        status line drops what it said of the network, and P2P starts on it
        — while the services are up: one that came back down keeps its own
        line, and their next start checks again and starts P2P."""
        notice, self._identity_notice = self._identity_notice, None
        if notice is not None and notice.winfo_exists():
            notice.destroy()
        if self._node_down:
            return
        if self._status_text.cget("text") in (IDENTITY_MISSING_STATUS, IDENTITY_UNCHECKED_STATUS):
            self._set_status("running", "All services running")
            self._progress_text.configure(text="")
        self._start_p2p()

    def make_key(self, account: dict, password: str) -> bool:
        """The key of `account`, whose password `password` is, derived in the
        background and placed beside its file (Tk thread). False when one is
        being made already. The password's edge is read now, while it is in
        hand: a key that turns out another identity than the records name is
        made only on the owner's word, and not from a password under the
        setup's edge."""
        from desktop import node_identity, password_strength
        username = account["username"]
        verdict = password_strength.verdict(password, (username, account.get("email") or ""))
        weak = verdict if (verdict["zone"] == "refused"
                           or (verdict["zone"] == "word" and not account.get("kept"))) else None
        return self._birth.start(
            username, password, purpose="create",
            done=lambda seed: self._key_derived(node_identity.key_from_seed(seed), weak, account),
            said=lambda state: self.ui_call(lambda: self._key_said(state)),
            failed=lambda e: self.ui_call(lambda: self._key_failed(e)))

    def _make_random_key(self, account: dict) -> None:
        """The key of an account with no password: at once, off the Tk thread."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        threading.Thread(target=self._key_derived, args=(Ed25519PrivateKey.generate(), None, account),
                         daemon=True, name="key-random").start()

    def _key_derived(self, key, weak, account: dict) -> None:
        """A key's end, in the worker's thread (or a random key's): placed —
        unless the database names another identity as this node's, which is
        the owner's question first (_ask_another) — then the node settles on
        it: the backend told (a launcher's backend makes no key of its own,
        and its notary and records wait for this one), P2P started by the
        check's ready."""
        from desktop import node_identity
        d = node_identity._identity_dir()
        if node_identity.another_identity_at(self._get_local_db_dsn(),
                                             node_identity.public_hex(key)):
            self.ui_call(lambda: self._ask_another(key, weak, account))
            return
        try:
            node_identity.place_account_key(d, key, account)
        except node_identity.AccountReplaced:
            logger.info("The account was started over while its key was being made: the key is dropped")
            return
        self.ui_call(self._key_placed)

    def _ask_another(self, key, weak, account: dict):
        """The key made is not the identity this node's database names: made
        on the owner's word (the records the lost one signed become another
        author's), or the account taken back — the identity notice offers
        the ways in again. An account begun anew meanwhile (Settings &
        Tools), or one that had a key before, stays, and the window says so."""
        from desktop import node_identity, setup_words
        self._key_words = ""
        dialog = ctk.CTkToplevel(self)
        dialog.title("Another identity")
        dialog.geometry("560x420")
        dialog.resizable(False, False)
        dialog.transient(self)
        body = ctk.CTkTextbox(dialog, wrap="word")
        body.pack(fill="both", expand=True, padx=18, pady=(16, 6))
        body.insert("1.0", (
            "The key this nickname and password make is an identity other than the one this node "
            "signed with: a typo, another nickname, a password changed since, or an identity made "
            "before this version of Sautium, which no password makes again.\n\n" + NEW_IDENTITY_COSTS
            + ("\n\n" + weak["door"] + " A new identity is not made from it: set up again with "
               "another." if weak else "")))
        body.configure(state="disabled")
        btns = ctk.CTkFrame(dialog, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=(4, 14))

        def stays(words: str):
            body.configure(state="normal")
            body.delete("1.0", "end")
            body.insert("1.0", words)
            body.configure(state="disabled")
            for button in btns.winfo_children():
                button.destroy()
            ctk.CTkButton(btns, text="Close", width=140, command=dialog.destroy).pack(side="right")
            dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)

        def again():
            d = node_identity._identity_dir()
            if node_identity.take_account_back(d, account["account_id"]):
                dialog.destroy()
                self._identity.check()
                return
            held = node_identity.read_account(d)
            stays(setup_words.ANEW_HAD_KEY.format(username=account["username"])
                  if held is not None and held["account_id"] == account["account_id"]
                  else setup_words.ANEW_KEY_UNUSED)

        def make():
            try:
                node_identity.place_account_key(node_identity._identity_dir(), key, account)
            except node_identity.AccountReplaced:
                stays(setup_words.ANEW_KEY_UNUSED)
                return
            dialog.destroy()
            logger.warning("A new identity was made on the owner's word, over records the identity "
                           "of record signed")
            self._key_placed()

        ctk.CTkButton(btns, text="Set up again", width=140, command=again).pack(side="right")
        if weak is None:
            ctk.CTkButton(btns, text="Make a new identity", width=170, command=make,
                          fg_color="transparent", border_width=1).pack(side="right", padx=(0, 8))
        dialog.protocol("WM_DELETE_WINDOW", again)

    def _key_placed(self):
        self._key_words = ""
        if hasattr(self, "_progress_text"):
            self._progress_text.configure(text="")
        if not self._services_ready:
            return                     # the services' next start settles it
        threading.Thread(target=self._tell_backend, daemon=True, name="key-born").start()
        self._identity.check()

    def begin_anew(self):
        """The password of an account whose key was never made is lost ("Finish
        your identity", Settings & Tools): another account in its place, at
        this window — which is the machine itself, so no code is asked. The
        database is read first: where its records name an identity, the form
        brings that one back. Tk thread."""
        import psycopg2

        from desktop import node_identity, setup_words
        from desktop.settings import AccountAnewDialog

        def ask():
            try:
                named = node_identity.another_identity_at(self._get_local_db_dsn(), "")
            except psycopg2.Error as e:
                logger.error("The account was not started over, the database could not be read: %s", e)
                words = f"This node's database could not be read: {str(e)[:160]}"
                self.ui_call(lambda: self._progress_text.configure(text=words))
                return
            account = node_identity.read_account(node_identity._identity_dir())
            if account is None:                    # "Another identity" took it back meanwhile
                self.ui_call(lambda: self._progress_text.configure(text=setup_words.ANEW_TAKEN_BACK))
                return
            self.ui_call(lambda: AccountAnewDialog(self, account=account, named=named,
                                                   ui_call=self.ui_call, on_begun=self._begun_anew))

        threading.Thread(target=ask, daemon=True, name="account-anew").start()

    def _begun_anew(self, account: dict, password: str):
        """The new account is in the folder: the key being made for the one
        before is let go, the backend hears that its browsers are signed out,
        and the new one's key is made."""
        self._birth.let_go()
        self._key_asked = True
        self._key_words = ""
        self._progress_text.configure(text="")
        if self._services_ready:
            threading.Thread(target=self._tell_backend, daemon=True, name="account-anew-said").start()
        if account["anonymous"]:
            self._make_random_key(account)
        else:
            self.make_key(account, password)

    def _tell_backend(self) -> None:
        """The backend follows the identity folder as it is now: a key laid,
        an account begun anew (device_auth._born_elsewhere)."""
        import psycopg2
        conn = psycopg2.connect(self._get_local_db_dsn(), connect_timeout=10)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("NOTIFY sautium_identity_born")
        finally:
            conn.close()

    def _key_said(self, state: dict):
        minutes = max(1, round((state.get("expected_s") or 0) / 60))
        self._key_words = (f"Making your identity's key — about {minutes} min on this machine. "
                           "Sautium plays and scans meanwhile; sharing and chat start when it is ready.")
        if hasattr(self, "_progress_text"):            # the main window, once the wizard has gone
            self._progress_text.configure(text=self._key_words)

    def _key_failed(self, error):
        self._key_words = f"Your identity's key could not be made: {str(error)[:160]}"
        if hasattr(self, "_status_text"):
            self._set_status("error", "Your identity's key could not be made")
            self._progress_text.configure(text=self._key_words)

    def _identity_unborn(self):
        """The account is here and its key is not: being made in this
        process (its words are said), or its making was stopped, or the Web
        UI's setup made the account (a launcher's backend makes no key) —
        then the password is asked once a start, checked by the account's
        sign-in hash, and the key made (SEC-S5 Q5); an account with no
        password gets its random key at once."""
        from desktop import node_identity
        if self._node_down or self._birth.state() is not None:
            return
        account = node_identity.read_account(node_identity._identity_dir())
        if account.get("anonymous"):
            self._make_random_key(account)
            return
        if not self._key_asked:
            self._key_asked = True
            self._ask_key_password()

    def _ask_key_password(self):
        from desktop import node_identity, setup_words
        account = node_identity.read_account(node_identity._identity_dir())
        dialog = ctk.CTkToplevel(self)
        dialog.title("Finish your identity")
        anew = node_identity.key_never_existed(node_identity._identity_dir())
        dialog.geometry("480x340" if anew else "480x260")
        dialog.resizable(False, False)
        dialog.transient(self)
        ctk.CTkLabel(dialog, wraplength=430, justify="left", text=(
            f"The key of your identity ({account['username']}) is not made yet — Sautium stopped "
            "before it was, or the account was made in the web interface. Type its password to "
            "make it now: it takes a few minutes, and Sautium plays and scans meanwhile.")).pack(
            padx=20, pady=(18, 8))
        field = ctk.CTkEntry(dialog, show="*", placeholder_text="password", width=300)
        field.pack(pady=4)
        caption = ctk.CTkLabel(dialog, text="", text_color="gray", wraplength=430)
        caption.pack()
        btns = ctk.CTkFrame(dialog, fg_color="transparent")
        btns.pack(pady=10)

        def checked(password: str, ok: bool):
            if not dialog.winfo_exists():
                return
            if not ok:
                go.configure(state="normal")
                caption.configure(text="That is not this account's password.")
                return
            dialog.destroy()
            self.make_key(account, password)

        def finish():
            password = field.get()
            if not password:
                return
            go.configure(state="disabled")
            caption.configure(text="Checking…")
            threading.Thread(target=lambda: (lambda ok: self.ui_call(lambda: checked(password, ok)))(
                node_identity.signin_matches(account["signin"], password)), daemon=True,
                name="key-password").start()

        go = ctk.CTkButton(btns, text="Make the key", width=140, command=finish)
        go.pack(side="right", padx=4)
        ctk.CTkButton(btns, text="Later", width=100, command=dialog.destroy,
                      fg_color="transparent", border_width=1).pack(side="right", padx=4)
        if anew:
            def lost():
                dialog.destroy()
                self.begin_anew()

            ctk.CTkLabel(dialog, wraplength=430, text_color="gray", font=ctk.CTkFont(size=12),
                         text=setup_words.ANEW_LOST).pack(padx=20, pady=(2, 4))
            ctk.CTkButton(dialog, text="Start over…", width=140, command=lost,
                          fg_color="transparent", border_width=1).pack()
        field.bind("<Return>", lambda _e: finish())
        field.focus()

    def _identity_missing(self):
        """No identity, while the database says this node had one: nothing is
        made on its own. The owner is asked once a start; until he chooses,
        the status line says the network is off and why. Not while the
        services are down: their line stays, and their next start asks."""
        if self._node_down:
            return
        self._set_status("error", IDENTITY_MISSING_STATUS)
        self._progress_text.configure(text=IDENTITY_MISSING_HINT)
        if not self._identity_asked:
            self._identity_asked = True
            self._show_identity_notice()

    def _identity_unsettled(self, error):
        """The check decided nothing (its error is logged): P2P stays off
        until the next backend start checks again. Not over the line of
        services that went down meanwhile."""
        if self._node_down:
            return
        self._set_status("error", IDENTITY_UNCHECKED_STATUS)
        self._progress_text.configure(text=str(error)[:200])

    def _identity_failed(self, error):
        """The owner's new identity could not be made (logged): the notice
        says so and offers the choice again."""
        self._show_identity_notice(f"A new identity could not be made: {error}")

    def _show_identity_notice(self, caption: str = ""):
        """How to bring the identity back, and the one way to a new one, which
        makes the records the lost one signed another author's. Out of the
        tray: this is the start's one question."""
        notice = self._identity_notice
        if notice is None or not notice.winfo_exists():
            notice = self._identity_notice = self._build_identity_notice()
            self.deiconify()
            self.lift()
        notice.lift()
        notice.caption.configure(text=caption)
        notice.make.configure(state="normal")

    def _build_identity_notice(self):
        from desktop.node_identity import _identity_dir
        dialog = ctk.CTkToplevel(self)
        dialog.title("Identity missing")
        dialog.geometry("600x640")
        dialog.resizable(False, False)
        dialog.transient(self)
        # The buttons first: what does not fit is the text's to scroll
        btns = ctk.CTkFrame(dialog, fg_color="transparent")
        btns.pack(fill="x", padx=24, pady=(4, 14), side="bottom")
        caption = ctk.CTkLabel(dialog, text="", text_color="gray", wraplength=550, justify="left")
        caption.pack(padx=24, anchor="w", side="bottom")
        ctk.CTkLabel(dialog, text="This node's identity is missing",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(pady=(16, 8))
        body = ctk.CTkTextbox(dialog, wrap="word")
        body.pack(fill="both", expand=True, padx=18)
        body.insert("1.0", IDENTITY_MISSING.format(folder=_identity_dir(), costs=NEW_IDENTITY_COSTS))
        body.configure(state="disabled")

        def later():
            self._identity_notice = None
            dialog.destroy()

        def make_new():
            if self._identity.make_new():
                make.configure(state="disabled")
                caption.configure(text="Making a new identity…")
            else:
                caption.configure(text="A check of this node's identity is running — "
                                       "try again in a moment.")

        dialog.protocol("WM_DELETE_WINDOW", later)
        ctk.CTkButton(btns, text="Not now", width=110, command=later).pack(side="right")
        make = ctk.CTkButton(btns, text="Make a new identity", width=170, command=make_new,
                             fg_color="transparent", border_width=1)
        make.pack(side="right", padx=(0, 8))
        dialog.caption, dialog.make = caption, make
        return dialog

    def _on_identity_rotated(self):
        """The backend rotated this node's key (Profile → name / password).
        Everything the P2P manager holds is built on the old one — the chat
        boxes, the TLS binding, the DHT announces, the certificate — so it
        comes down and up on the new identity; its start-up check tells the
        friends. Called from the P2P thread; stop() belongs to the launcher
        thread, so the restart is marshalled there first."""
        def _restart():
            manager, self.p2p_manager = self.p2p_manager, None
            if manager is not None:
                manager.stop()
            self.ui_call(self._start_p2p)

        self.ui_call(lambda: threading.Thread(
            target=_restart, daemon=True, name="p2p-rotate").start())

    def _start_p2p(self):
        """Start P2P services unconditionally: sync server, DHT + LAN
        discovery, chat, MB slice loop. A privacy connect/disconnect
        switch (don't announce/serve) is future work — the old
        p2p.enabled config flag was dead and got removed."""
        if self._p2p_starting or self.p2p_manager is not None:
            return
        self._p2p_starting = True

        def _start():
            try:
                def progress(msg):
                    self.ui_call(lambda: self._progress_text.configure(text=msg),
                    )

                # libtorrent imports Microsoft's msvcp140, which the installer's
                # runtime lacks: beside it before the DHT's first import. A
                # node without it runs on the LAN alone, said in the log
                runtime = vc_runtime.launcher_runtime()
                if runtime is not None:
                    try:
                        vc_runtime.place(runtime, vc_runtime.LAUNCHER, progress)
                    except (vc_runtime.Unavailable, OSError) as e:
                        logger.error("The launcher's C++ runtime is not in %s: %s", runtime, e)
                from desktop.p2p.p2p_manager import P2PManager, settled_port
                from desktop.node_identity import get_node_id

                node_id = get_node_id() or ""

                sync_port = settled_port(self.config)
                with self._p2p_lifecycle:
                    if self._shutting_down:
                        return
                    self.p2p_manager = P2PManager(self._get_local_db_dsn(), self.config,
                                                  self.service_manager.loops_stopped)
                    self.p2p_manager.set_identity_rotated_callback(
                        self._on_identity_rotated)
                    self.p2p_manager.start(
                        node_id=node_id, progress_cb=progress, port=sync_port,
                    )
            except Exception as e:
                logger.error(f"P2P startup failed: {e}", exc_info=True)
                from desktop.config_manager import get_data_dir
                from desktop.p2p import diag_events
                diag_events.record_or_spool(
                    self._get_local_db_dsn(), get_data_dir(), "p2p.start_failed",
                    {"error": str(e)[:500]})
            finally:
                self._p2p_starting = False

        threading.Thread(target=_start, daemon=True).start()

    def _set_status(self, state: str, text: str):
        """Update status indicator."""
        colors = {
            "running": "#22c55e",
            "starting": "#f59e0b",
            "error": "#ef4444",
            "updating": "#3b82f6",
        }
        self._status_dot.configure(fg_color=colors.get(state, "gray"))
        self._status_text.configure(text=text)

    def _show_node_down(self, status: str, detail: str):
        """The services are down, and with them every way to ask this node
        from outside: no backend, often no PostgreSQL, no P2P for a support
        warrant to arrive on. The QR block has nothing to show without a
        backend, so it becomes the way out: a report the user sends by hand.
        The next services-ready draw puts the codes back over it. Not while
        quitting: a start that close() refused is no failure."""
        if self._shutting_down:
            return
        self._node_down = True
        self._services_ready = False
        # Out of the tray: a node that went down while the window was put
        # away (the watchdog gave up, a restart failed) is seen, with its way out.
        self.deiconify()
        self.lift()
        self._set_status("error", status)
        self._progress_text.configure(text=detail)
        self._btn_open.configure(state="disabled")
        self._btn_scan.configure(state="disabled")
        if self._qr_timer is not None:
            self.after_cancel(self._qr_timer)
            self._qr_timer = None
        for child in self._qr_frame.winfo_children():
            child.destroy()
        self._qr_labels = {}
        self._qr_drawn = None
        self._say_network("")
        panel = ctk.CTkFrame(self._qr_frame, fg_color="transparent",
                             width=WINDOW_WIDTH - 40, height=QR_BLOCK_HEIGHT)
        panel.pack_propagate(False)
        panel.pack()
        ctk.CTkLabel(
            panel, font=ctk.CTkFont(size=12), justify="center",
            wraplength=WINDOW_WIDTH - 80,
            text=("Sautium is not running. If trying again does not help, save a "
                  "report (the logs, without passwords or keys) and send it to "
                  "support by email or any messenger."),
        ).pack(pady=(16, 10))
        # The report's outcome has a line of its own: the progress line
        # keeps the failure it explains.
        note = ctk.CTkLabel(panel, text="", text_color="gray", font=ctk.CTkFont(size=11),
                            wraplength=WINDOW_WIDTH - 80, justify="center")
        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack()
        again = ctk.CTkButton(row, text=TRY_AGAIN, width=110)
        again.configure(command=lambda: self._try_again(again))
        again.pack(side="left", padx=(0, 8))
        button = ctk.CTkButton(row, text="Save Report for Support", width=200,
                               fg_color="transparent", border_width=1)
        button.configure(command=lambda: self._save_report(status, detail, button, note))
        button.pack(side="left")
        note.pack(pady=(6, 0))

    def _save_report(self, status: str, detail: str, button, note) -> None:
        """Off the Tk thread (the system facts probe the tools), then shown
        selected in the file manager, one drag away from a mail or a chat.
        One report at a time: the button waits for it."""
        button.configure(state="disabled")
        note.configure(text="Collecting the report…")

        def _run():
            from desktop import diag_bundle
            from desktop.config_manager import get_data_dir
            try:
                line = diag_bundle.save_and_show(data_dir=get_data_dir(), config=self.config,
                                                 state=status, detail=detail)
            except Exception as e:
                logger.error("Diagnostic report failed: %s", e, exc_info=True)
                line = f"Report not saved: {e}"

            def show():
                # The panel goes when the services come back, which can
                # happen while the report is being written.
                if note.winfo_exists():
                    note.configure(text=line)
                    button.configure(state="normal")
            self.ui_call(show)

        threading.Thread(target=_run, daemon=True).start()

    def _pairing_fragment(self) -> str:
        """`#pair=<code>` to append to a Web UI URL, or "" if unavailable.

        The code is never shown to anyone: it rides inside the button and the
        QR, so signing in a device costs one click or one scan. It goes in the
        FRAGMENT rather than the query on purpose — fragments are not sent to
        the server, so the one-time code stays out of access logs and out of
        any Referer header. It expires in minutes, so a stale copy in browser
        history is inert."""
        try:
            resp = self.api_client.request_pairing_code()
        except Exception as e:
            logger.warning("pairing code unavailable: %s", e)
            return ""
        code = (resp or {}).get("code")
        return f"#pair={code}" if code else ""

    def _open_web_ui(self):
        port = self.config.get("ports", {}).get("web", 8000)
        fragment = self._pairing_fragment()
        if not fragment:
            # The fragment IS the sign-in. Without it the page falls back to
            # asking for the account password, and meeting that prompt with no
            # explanation reads as "the app forgot who I am".
            self._progress_text.configure(
                text="No pairing code — the browser will ask for your password")
            self.after(8000, lambda: self._progress_text.configure(text=""))
        webbrowser.open(f"http://localhost:{port}/{fragment}")

    def _scan_button_label(self) -> str:
        """The button picks a folder first: one inside a folder of the
        library is scanned, any other is added to it (LIBRARY-FOLDERS-1: the
        library is every folder given, several at once). Before any folder
        is there adding is the whole act."""
        return "Add or Scan Folder…" if self._folders else "Add Music Folder…"

    def _folder_caption_text(self) -> str:
        """The library's folder, or how many there are — or, while there is
        none, that a node without one is a working node: Home, streaming
        and friends run without a single file."""
        if not self._folders:
            return "or stream music now"
        if len(self._folders) > 1:
            return f"{len(self._folders)} music folders"
        path = self._folders[0]
        if len(path) <= 48:
            return path
        # Cut at a separator, so the tail starts with a whole folder name.
        tail = path[-47:]
        cut = max(tail.find("\\"), tail.find("/"))
        return "…" + (tail[cut:] if cut >= 0 else tail)

    def _scan_library(self):
        """The OS's own folder dialog — the person at this machine: a folder
        inside one of the library's is scanned alone, any other is added to
        the library (the node watches it and scans it). Nothing is replaced
        and nothing restarts: the library is every folder given."""
        selected = filedialog.askdirectory(
            title="Add a music folder, or scan one",
            initialdir=self._folders[0] if self._folders else "",
        )
        if not selected:
            return
        chosen = Path(selected).resolve()
        inside = next((f for f in self._folders if self._is_subpath(chosen, Path(f))), None)

        self._btn_scan.configure(text="Cancel Scan",
                                 command=self._cancel_scan,
                                 fg_color="#8B0000", hover_color="#A52A2A")
        self._progress_text.configure(text="Starting scan...")

        def _do_start():
            if inside is not None:
                result = self.api_client.start_scan(str(chosen))
            else:
                result = self.api_client.add_folder(str(chosen))
                if result and result.get("folder"):
                    result = {"success": True}
                    self._read_folders()
            if result and result.get("success"):
                self._scan_active = True
                self.ui_call(self._refresh_scan)
            else:
                # A refusal carries its reason (the folder unreachable, one
                # already in the library, a scan already running) — show it,
                # not a bare failure.
                self.ui_call(lambda: self._progress_text.configure(
                    text=(result or {}).get("detail") or "Failed to start scan"))
                self.ui_call(self._scan_done)

        threading.Thread(target=_do_start, daemon=True).start()

    def _read_folders(self):
        """The library's folders as the node lists them (off the UI thread).
        Once, the folder this launcher kept in its config before the library
        had several: the node made it the library's first folder at its
        start (db_migrate's library_folders_v1), and the config forgets it —
        a folder the node does not list yet is added first."""
        folders = self.api_client.library_folders()
        if folders is None:
            return
        old = self.config.get("music_path", "")
        if old:
            # the node's spelling: forward slashes, a drive's root keeping its own
            stored = old.replace("\\", "/").rstrip("/")
            stored = stored + "/" if len(stored) == 2 and stored[1] == ":" else stored
            listed = lambda: any(f.casefold() == stored.casefold() for f in folders)
            if not listed():
                self.api_client.add_folder(old)
                folders = self.api_client.library_folders() or folders
            if listed():                  # forgotten only once the node holds it
                self.config["music_path"] = ""
                self._keep_config()
        self._folders = folders
        self.ui_call(lambda: (self._btn_scan.configure(text=self._scan_button_label())
                              if not self._scan_active else None,
                              self._folder_caption.configure(text=self._folder_caption_text())))

    def _refresh_scan(self):
        """Read scan status once. Called when the Library channel says the
        worker moved — the worker itself wakes it at every checkpoint, so
        this lands on real transitions instead of on a clock."""
        def _check():
            status = self.api_client.scan_status()
            if not status:
                self.ui_call(self._scan_done)
                return

            progress = status.get("progress", "")
            running = status.get("running", False)

            self.ui_call(lambda: self._progress_text.configure(text=progress))
            if not running:
                self.ui_call(self._scan_done)

        threading.Thread(target=_check, daemon=True).start()

    def _cancel_scan(self):
        """Request cancellation of running scan."""
        self.api_client.scan_cancel()
        self._progress_text.configure(text="Cancelling...")
        self._btn_scan.configure(state="disabled")

    def _scan_done(self):
        """Restore UI after scan completes. The folders are read again: the
        Web UI may have added or forgotten one meanwhile."""
        self._scan_active = False
        threading.Thread(target=self._read_folders, daemon=True, name="library-folders").start()
        self._btn_scan.configure(
            text=self._scan_button_label(), command=self._scan_library,
            state="disabled" if self._node_down else "normal", fg_color="transparent",
            hover_color=("gray75", "gray25"),
        )
        self._folder_caption.configure(text=self._folder_caption_text())

    def _get_local_db_dsn(self) -> str:
        """Build DSN for the launcher's local PostgreSQL."""
        from desktop.config_manager import local_db_dsn
        return local_db_dsn(self.config)

    @staticmethod
    def _is_subpath(child: Path, parent: Path) -> bool:
        """Check if child is inside parent directory."""
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    def _set_status_safe(self, state: str, text: str):
        """Thread-safe version of _set_status."""
        self.ui_call(lambda: self._set_status(state, text))

    def _open_settings(self):
        from desktop.settings import SettingsDialog
        self._settings_dialog = SettingsDialog(
            self, self.config, on_save=self._on_settings_saved,
            api_client=self.api_client,
            on_restore=self._restore_from_backup,
            on_backup=self._create_backup,
            on_cancel=self._cancel_job,
            backup_state=self._backup_state,
            on_export=self._export_share,
            on_export_plan=self._export_plan,
            on_import=self._import_share,
            on_merge=self._merge_life,
            subscribe_job=self._subscribe_job,
            identity_ops={"ui_call": self.ui_call, "another_identity": self._another_identity,
                          "place": self._place_identity, "begin_anew": self.begin_anew})

    def _subscribe_job(self, cb):
        """`cb(kind, event)` on the Tk thread for every event of a running
        backup-CLI job; returns the unsubscribe."""
        self._job_listeners.append(cb)
        return lambda: cb in self._job_listeners and self._job_listeners.remove(cb)

    def _dialog_parent(self):
        """A dialog opened by a job belongs over the Settings & Tools window
        when it is open — that is where the user is."""
        dlg = self._settings_dialog
        return dlg if (dlg is not None and dlg.winfo_exists()) else self

    def _run_cli(self, kind: str, run, on_terminal=None) -> None:
        """One backup-CLI child per KIND (desktop/backup_task.CliRun) — a
        backup, a merge, an export and an import may overlap: pg_dump reads
        its own snapshot, the export reads, the import writes through the
        gate with per-category commits, the merge adds keyed rows in one
        transaction, so none can corrupt another; the machine just works
        harder. Events reach the progress line, every subscribed
        Settings & Tools window (the job's own row) and, for the terminal
        one, the log and `on_terminal` — all on the Tk thread."""
        from desktop.backup_task import describe_event
        current = self._jobs.get(kind)
        if current is not None and current.running:
            return                                      # the button is its Cancel now

        def dispatch(ev):
            text = describe_event(ev, run.job)
            self._progress_text.configure(text=text)
            for cb in list(self._job_listeners):
                try:
                    cb(kind, ev)
                except Exception as e:                  # a closed window must not stop the job
                    logger.debug(f"job listener failed: {e}")
            if ev.get("phase") in ("done", "plan", "cancelled", "error"):
                logger.info(text)
                if on_terminal:
                    on_terminal(ev)

        run._on_event = lambda ev: self.ui_call(lambda: dispatch(ev))
        self._jobs.pop(kind, None)                      # dict order = start order (the dialog relies on it)
        self._jobs[kind] = run
        try:
            run.start()
        except OSError as e:
            logger.error(f"{run.job} could not start: {e}")
            self._jobs.pop(kind, None)
            dispatch({"phase": "error", "message": f"could not start: {e}"})

    def _create_backup(self):
        """Settings & Tools › Backup & Restore › Create backup: the CLI on the backend
        interpreter, its events in the tab's row and on the progress line.
        The backend keeps serving — pg_dump reads a snapshot."""
        from desktop.backup_task import CliRun
        self._run_cli("backup", CliRun.backup(self.service_manager, lambda _ev: None))

    def _merge_life(self, path: str):
        """Settings & Tools › Backup & Restore › Merge from backup…: `backup merge`
        on the backend interpreter — the keyed union of this account's life
        data out of another machine's backup. The backend keeps serving: the
        merge only adds rows and recomputes play stats from history."""
        from desktop.backup_task import CliRun
        self._run_cli("merge", CliRun.merge(self.service_manager, path, lambda _ev: None))

    def _export_plan(self, on_plan):
        """`export --plan` for the export dialog: how many albums each broad
        scope covers here. Its own kind, so the Export row stays idle."""
        from desktop.backup_task import CliRun
        self._run_cli("export-plan", CliRun.plan_export(self.service_manager, lambda _ev: None),
                      on_terminal=on_plan)

    def _export_share(self, scope: str, artists: list):
        from desktop.backup_task import CliRun
        self._run_cli("export", CliRun.export(self.service_manager, scope, artists, lambda _ev: None))

    def _import_share(self, path: str):
        """Two runs of the CLI: a dry run that verifies the file and says what
        it holds, a confirmation (with the carry budget in view), the import."""
        from desktop.backup_task import CliRun, left_out_words

        def planned(ev):
            if ev.get("phase") != "plan":
                return
            summ = ev.get("summary") or {}
            ex = ev.get("exporter") or {}
            have, named = ev.get("existing") or {}, ev.get("named") or {}
            lines = [f"Packed by {ex.get('username')} ({str(ex.get('pubkey'))[:12]}…) on "
                     f"{str(ex.get('created_at'))[:10]}.",
                     f"{summ.get('albums', 0):,} albums, {summ.get('tracks', 0):,} tracks, "
                     f"{summ.get('analysed_tracks', 0):,} with audio analysis. Already here: "
                     f"{have.get('artists', 0):,} of {named.get('artists', 0):,} artists, "
                     f"{have.get('albums', 0):,} of {named.get('albums', 0):,} albums."]
            if ev.get("left_out"):
                lines.append(left_out_words(ev["left_out"]))
            if ev.get("needs_confirm"):
                lines.append(f"More than this node's carry budget of {ev.get('budget', 0):,} "
                             "analysed tracks — import anyway?")
            self._confirm_import(path, "\n".join(lines),
                                 layer_off=bool(ev.get("phantom_layer_off")))

        self._run_cli("import", CliRun.plan_import(self.service_manager, path, lambda _ev: None),
                      on_terminal=planned)

    def _confirm_import(self, path: str, message: str, *, layer_off: bool):
        """The two ways in: add the file's artists and albums (phantoms, the
        default) or enrich only what is already here. With the streaming
        library switched off only the second is possible."""
        from desktop.backup_task import CliRun
        parent = self._dialog_parent()
        dialog = ctk.CTkToplevel(parent)
        dialog.title("Import enrichment")
        dialog.geometry("480x360")
        dialog.resizable(False, False)
        dialog.transient(parent)
        dialog.grab_set()
        ctk.CTkLabel(dialog, text="Import enrichment",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(pady=(16, 4))
        ctk.CTkLabel(dialog, text=message, justify="left", wraplength=430,
                     text_color="gray").pack(padx=24, anchor="w")
        mode = ctk.StringVar(value="existing" if layer_off else "add")
        ctk.CTkRadioButton(
            dialog, variable=mode, value="add",
            text="Add new artists and albums beyond my library",
            state="disabled" if layer_off else "normal").pack(padx=24, anchor="w", pady=(10, 0))
        ctk.CTkRadioButton(
            dialog, variable=mode, value="existing",
            text="Enrich only what I already have").pack(padx=24, anchor="w", pady=(6, 0))
        if layer_off:
            ctk.CTkLabel(dialog, text="Discover new is off (More › Beyond your library), so "
                                      "nothing new can be added.", text_color="gray",
                         font=ctk.CTkFont(size=11), wraplength=430,
                         justify="left").pack(padx=24, anchor="w", pady=(6, 0))
        btns = ctk.CTkFrame(dialog, fg_color="transparent")
        btns.pack(fill="x", padx=24, pady=(4, 14), side="bottom")

        def go():
            existing_only = mode.get() == "existing"
            dialog.destroy()
            self._run_cli("import", CliRun.apply_import(self.service_manager, path, lambda _ev: None,
                                                        existing_only=existing_only))

        ctk.CTkButton(btns, text="Import", width=120, command=go).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=100, command=dialog.destroy,
                      fg_color="transparent", border_width=1).pack(side="right", padx=(0, 8))

    def _cancel_job(self, kind: str):
        run = self._jobs.get(kind)
        if run is not None and run.running:
            run.cancel()

    def _backup_state(self) -> dict:
        """{kind: {"running", "last_event"}} for every job started this session."""
        return {kind: {"running": run.running, "last_event": run.last_event}
                for kind, run in self._jobs.items()}

    def _restore_from_backup(self, path, manifest):
        """Settings & Tools › Backup & Restore: this node's database becomes
        the backup's — a backup of this node's identity, opened by the keys
        it holds. The database is renamed under whoever holds a connection
        to it, so everything that talks to it stops first — P2P, the backend
        — and comes back on the restored database. Beside another restore of
        it, a console's, this one is refused with nothing stopped."""
        if any(run.running for run in self._jobs.values()):
            self._progress_text.configure(text=WAIT_FOR_JOB)
            return
        self._set_status("starting", "Restoring from backup...")
        for btn in (self._btn_open, self._btn_scan, self._btn_settings):
            btn.configure(state="disabled")

        def progress(msg):
            self.ui_call(lambda: self._progress_text.configure(text=msg))

        def _refused(why):
            self._set_status("error", "Restore failed")
            self._progress_text.configure(text=why)
            for btn in (self._btn_open, self._btn_scan):
                btn.configure(state="normal" if self._services_ready else "disabled")
            self._btn_settings.configure(state="normal")

        def _run():
            from desktop import node_backup
            from desktop.restore import launcher_target, restore_launcher_node
            try:
                place = node_backup.hold_restore(launcher_target(self.config))
            except node_backup.FAILURES as e:
                logger.error(f"Restore refused: {e}")
                why = node_backup.said_failure(e, "read", path)[:200]
                self.ui_call(lambda: _refused(why))
                return
            failure = None
            with closing(place):
                if self.p2p_manager:
                    try:
                        self.p2p_manager.stop()
                    except Exception as e:
                        logger.debug(f"P2P stop error: {e}")
                    self.p2p_manager = None
                self.service_manager.stop_backend()
                try:
                    result = restore_launcher_node(path, config=self.config, replace=True,
                                                   progress=progress, place=place)
                except Exception as e:
                    logger.error(f"Restore failed: {e}", exc_info=True)
                    failure = node_backup.said_failure(e, "read", path)[:200]
                    self.ui_call(lambda: self._set_status("error", "Restore failed"))
                    self.ui_call(lambda: self._progress_text.configure(text=failure))
                else:
                    who = manifest["node"]["username"]
                    note = (f"Restored {who}'s node from {manifest['created_at'][:10]}"
                            + (" — the previous database is kept as sautium__previous"
                               if result.get("previous") else ""))
                    logger.info(note)
                    self.ui_call(self._forget_unfinished_restore)
                    self.ui_call(lambda: self._progress_text.configure(text=note))
                    self.ui_call(lambda: self._show_notes("Restored from backup", result["fit"]["notes"]))
            self.service_manager.start_backend(progress_cb=progress)
            if failure:
                # Whatever the restart made of the window, the restore's own
                # failure stays in view — not "All services running".
                self.ui_call(lambda: self._set_status("error", "Restore failed"))
                self.ui_call(lambda: self._progress_text.configure(text=failure))
            self.ui_call(lambda: self._btn_settings.configure(state="normal"))

        threading.Thread(target=_run, daemon=True).start()

    def _show_notes(self, title: str, lines):
        """What a restore did not bring and what stayed this machine's
        (node_backup.fit_to_machine) — a dump to load again, an HQPlayer to
        pick again — or what a start did to the database (a data folder moved
        aside, the move off Homebrew's PostgreSQL): said once, in a window
        that stays until it is closed."""
        if not lines:
            return
        dialog = ctk.CTkToplevel(self)
        dialog.title(title)
        dialog.resizable(False, False)
        dialog.transient(self)
        ctk.CTkLabel(dialog, wraplength=430, justify="left", text="\n\n".join(lines)).pack(
            padx=20, pady=(18, 8))
        ctk.CTkButton(dialog, text="OK", width=100, command=dialog.destroy).pack(pady=(4, 14))

    def _another_identity(self, pubkey: str) -> bool:
        """Whether this node's database names an identity other than
        `pubkey` as its own — the owner's question before an identity file's
        import (desktop/identity_file's caller's duty). Off the Tk thread."""
        from desktop.node_identity import another_identity_at
        return another_identity_at(self._get_local_db_dsn(), pubkey)

    def _place_identity(self, contents):
        """Settings & Tools › Import identity…, once the file is open and the
        owner said yes: everything built on the identity stops — P2P, the
        backend — the file's identity is placed, and the services start on
        it; their start's identity check starts P2P on the new key."""
        if any(run.running for run in self._jobs.values()):
            self._progress_text.configure(text=WAIT_FOR_JOB)
            return
        self._set_status("starting", "Bringing the identity here...")
        for btn in (self._btn_open, self._btn_scan, self._btn_settings):
            btn.configure(state="disabled")

        def progress(msg):
            self.ui_call(lambda: self._progress_text.configure(text=msg))

        def _run():
            from desktop import identity_file
            from desktop.node_identity import _identity_dir
            manager, self.p2p_manager = self.p2p_manager, None
            if manager is not None:
                try:
                    manager.stop()
                except Exception as e:          # the services must come back up whatever P2P did
                    logger.warning(f"P2P did not stop cleanly before the identity's import: {e}",
                                   exc_info=True)
            self.service_manager.stop_backend()
            failure = None
            try:
                placed = identity_file.place(_identity_dir(), contents)
            except (identity_file.IdentityFileError, OSError) as e:
                logger.error(f"The identity file was not placed: {e}")
                failure = str(e)[:300]
            else:
                note = f"This node is {placed['invite_code'] or placed['public_key_hex'][:16]} now"
                logger.info(note)
                self.ui_call(lambda: self._progress_text.configure(text=note))
            self.service_manager.start_backend(progress_cb=progress)
            if failure:
                self.ui_call(lambda: self._set_status("error", "The identity was not brought here"))
                self.ui_call(lambda: self._progress_text.configure(text=failure))
            self.ui_call(lambda: self._btn_settings.configure(state="normal"))

        threading.Thread(target=_run, daemon=True, name="identity-import").start()

    def _on_settings_saved(self, new_config):
        """The services on the ports saved in Settings & Tools
        (ServiceManager.restart). A database that moves to another port is
        left first by what this process holds on it: P2P, which the services'
        start starts again on the new address (_on_services_ready)."""
        moved = new_config["ports"]["postgres"] != self.config["ports"]["postgres"]
        self.config = new_config
        self.service_manager.config = new_config
        port = new_config.get("ports", {}).get("web", 8000)
        self.api_client.set_port(port)
        self._set_status("starting", "Applying settings...")
        for btn in (self._btn_open, self._btn_scan, self._btn_settings):
            btn.configure(state="disabled")

        def _restart():
            if moved:
                with self._p2p_lifecycle:
                    manager, self.p2p_manager = self.p2p_manager, None
                    if manager is not None:
                        try:
                            manager.stop()
                        except Exception as e:      # the services must come back up whatever P2P did
                            logger.warning(f"P2P did not stop cleanly before the database's move: {e}",
                                           exc_info=True)
            self._start_services(self.service_manager.restart)
            self.ui_call(lambda: self._btn_settings.configure(state="normal"))

        threading.Thread(target=_restart, daemon=True, name="settings-saved").start()

    # The update button IS the update flow's state: one flow at a time, and
    # every entry — the button, the tray menu, the startup check — moves it
    # on the Tk thread. Without that a second "Update Now", clicked while the
    # first was still stopping services, ran two `git pull`s at once: one died
    # on the FETCH_HEAD both fetches had written and the node showed "Update
    # failed" for an update that had succeeded (2026-09-12).
    def _update_flow_busy(self, label: str) -> None:
        self._update_in_progress = True
        self._btn_update.configure(state="disabled", text=label)

    def _update_flow_idle(self, label: Optional[str] = None, highlight: bool = False) -> None:
        self._update_in_progress = False
        self._btn_update.configure(
            state="normal", text=label or self._update_idle_label,
            fg_color="#3b82f6" if highlight else "transparent")

    def _note_update_available(self, survey) -> None:
        """The startup check's verdict — only worth painting while nothing
        else owns the button; a flow in progress paints its own."""
        from desktop.updater import survey_button
        label = survey_button(survey)
        if label and not self._update_in_progress:
            self._update_flow_idle(label, highlight=True)

    def _check_updates(self):
        """Manual update check — the button and the tray menu."""
        if self._update_in_progress:
            return
        self._update_flow_busy("Checking...")

        def _check():
            from desktop.updater import CHECK_FAILED, NOTHING_SIGNED_YET, ToldAsItIs, check_for_updates

            try:
                survey = check_for_updates()
                if survey is None:
                    raise RuntimeError("the releases could not be fetched")
                if survey.offered or survey.rewrite or survey.refused:
                    self.ui_call(lambda: self._show_update_dialog(survey))
                else:
                    verdict = ("You're up to date!" if survey.installed or survey.held
                               else NOTHING_SIGNED_YET)
                    self.ui_call(self._update_flow_idle)
                    self.ui_call(lambda: self._progress_text.configure(text=verdict))
                    self.ui_call(lambda: self.after(
                        3000, lambda: self._progress_text.configure(text="")))
            except Exception as e:
                # git itself failing (a timeout, no git on PATH) used to kill
                # this thread and leave the button on "Checking..." for good.
                logger.error(f"Update check failed: {e}")
                words = str(e) if isinstance(e, ToldAsItIs) else CHECK_FAILED
                self.ui_call(self._update_flow_idle)
                self.ui_call(lambda: self._progress_text.configure(text=words))
                return

            # Same button also freshens the measurement registries —
            # best-effort: needs a running backend, and the server-side
            # import guardrails already refuse degraded datasets.
            try:
                self.ui_call(lambda: self._progress_text.configure(
                    text="Refreshing gear registries..."))
                reg = self.api_client.refresh_gear_registries()
                if reg:
                    # Each registry by name: one that failed beside one that
                    # refreshed is said, never hidden behind the other's count.
                    units = {"spinorama": "speakers", "autoeq": "headphone curves"}
                    msg = "Registries: " + "; ".join(
                        f"{name}: {v['entries']} {units[name]}" if v.get("entries") is not None
                        else f"{name}: {v.get('error') or v.get('skipped')}"
                        for name, v in reg.items() if name in units)
                else:
                    msg = "Registries skipped (backend offline)"
                self.ui_call(lambda m=msg: self._progress_text.configure(text=m))
                self.ui_call(lambda: self.after(
                    8000, lambda: self._progress_text.configure(text="")))
            except Exception as e:
                logger.debug(f"Registry refresh failed: {e}")

        threading.Thread(target=_check, daemon=True).start()

    def _check_updates_background(self):
        """Background update check at startup."""
        def _check():
            try:
                from desktop.updater import check_for_updates
                survey = check_for_updates()
                if survey:
                    self.ui_call(lambda: self._note_update_available(survey))
            except Exception as e:
                logger.debug(f"Background update check failed: {e}")

        self._update_thread = threading.Thread(target=_check, daemon=True)
        self._update_thread.start()

    def _show_update_dialog(self, survey):
        """What the check found: a release to install (Update Now / Later),
        or only what was refused (OK). The button stays taken until the
        dialog resolves — "Later", "OK" and the window's close button hand it
        back, "Update Now" hands it to the update."""
        from desktop.updater import survey_button, survey_words
        heading, paragraphs = survey_words(survey)
        self._update_flow_busy("Update available" if survey.offered else "Checked")

        dialog = ctk.CTkToplevel(self)
        dialog.title("Update Available" if survey.offered else "Updates")
        dialog.geometry(f"440x{150 + 55 * len(paragraphs)}")
        dialog.transient(self)
        dialog.grab_set()

        ctk.CTkLabel(
            dialog,
            text=heading,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(pady=(20, 10))

        for paragraph in paragraphs:
            ctk.CTkLabel(
                dialog, text=paragraph, text_color="gray",
                wraplength=400, justify="left",
            ).pack(padx=20, pady=5)

        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(pady=20)

        def _do_update():
            dialog.destroy()
            self._perform_update()

        def _later():
            dialog.destroy()
            label = survey_button(survey)
            self._update_flow_idle(label, highlight=bool(label))

        dialog.protocol("WM_DELETE_WINDOW", _later)

        if survey.offered:
            ctk.CTkButton(
                btn_frame, text="Update Now", width=120,
                command=_do_update,
            ).pack(side="left", padx=10)

        ctk.CTkButton(
            btn_frame, text="Later" if survey.offered else "OK", width=120,
            command=_later,
            fg_color="transparent", border_width=1,
        ).pack(side="left", padx=10)

    def _perform_update(self):
        """Execute the update."""
        self._update_flow_busy("Updating...")
        self._set_status("updating", "Updating...")

        def _update():
            from desktop.updater import UpdateStopped, perform_update

            def progress(msg):
                self.ui_call(lambda: self._progress_text.configure(text=msg))

            # P2P first — it holds the sync port — and emptied only once it
            # has stopped: the update's restart reports "up", and
            # _on_services_ready starts P2P into an empty slot. Emptied any
            # earlier, an "up" from elsewhere (the watchdog's, a late answer)
            # started a second manager on the port the first still held.
            progress("Stopping services for update...")
            with self._p2p_lifecycle:
                if self.p2p_manager:
                    try:
                        self.p2p_manager.stop()
                    except Exception as e:
                        logger.warning(f"P2P stop during update: {e}")
                self.p2p_manager = None
            try:
                success, changelog, relaunch, services_up = perform_update(
                    self.service_manager, self.config, progress_cb=progress)
            except UpdateStopped as stopped:
                self._tree_moved = stopped.moved
                words = str(stopped)
                self.ui_call(lambda: self._show_node_down("Update failed", words))
                self.ui_call(self._update_flow_idle)
                return

            if relaunch:
                self.ui_call(lambda: self._restart_self(changelog))
                return
            if not success:
                self.ui_call(lambda: self._set_status("error", "Update failed"))
            elif services_up:
                self.ui_call(lambda: self._show_changelog(changelog))
            else:
                def keep_changelog():
                    # Installed but not running: the next start shows it.
                    self.config["_pending_changelog"] = changelog
                    self._keep_config()
                self.ui_call(keep_changelog)
            self.ui_call(self._update_flow_idle)

        threading.Thread(target=_update, daemon=True).start()

    def _show_changelog(self, changelog: list):
        """Show changelog after update."""
        if not changelog:
            return

        dialog = ctk.CTkToplevel(self)
        dialog.title("Update Complete")
        dialog.geometry("500x350")
        dialog.transient(self)

        ctk.CTkLabel(
            dialog, text="Update Complete!",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(pady=(15, 5))

        ctk.CTkLabel(dialog, text="Changes:").pack(anchor="w", padx=20)

        textbox = ctk.CTkTextbox(dialog, width=450, height=180)
        textbox.pack(padx=20, pady=5)
        textbox.insert("1.0", "\n".join(changelog))
        textbox.configure(state="disabled")

        ctk.CTkButton(
            dialog, text="OK", width=100,
            command=dialog.destroy,
        ).pack(pady=10)
        dialog.after(50, dialog.lift)
        dialog.after(50, dialog.focus_force)

    def _minimize_to_tray(self):
        """Hide the window instead of closing — the services keep running.

        No tray icon on macOS: pystray's AppKit backend has to own the main
        thread, which Tk already does, and the Dock tile is the same
        affordance by another name (see the handlers in _build_ui).
        """
        self.withdraw()
        # Quitting: a tray icon now would offer the menu of a node that is
        # going away.
        if sys.platform == "darwin" or self._shutting_down:
            return
        if self.tray is None:
            from desktop.tray import create_tray
            # pystray fires these on its own thread; Tk is only ever touched
            # from the Tk thread (ui_call).
            self.tray = create_tray(
                on_show=lambda: self.ui_call(self._show_from_tray),
                on_open_ui=lambda: self.ui_call(self._open_web_ui),
                on_check_updates=lambda: self.ui_call(self._check_updates),
                on_quit=lambda: self.ui_call(lambda: self._quit_by("Quit in the tray")),
                first_word=None if self.config.get("tray_word_said") else self._say_in_tray,
            )

    def _say_in_tray(self, icon) -> None:
        """The first time the X puts the launcher away, once ever: it runs on,
        and where. On the icon's own thread (tray.create_tray)."""
        if not icon.HAS_NOTIFICATION:
            return
        icon.notify(*TRAY_WORD)

        def said():
            self.config["tray_word_said"] = True
            self._keep_config()
        self.ui_call(said)

    def _show_from_tray(self):
        """The window there is, in front: the set-up's while it runs (this
        one stays hidden behind it), else this one — out of the tray, or with
        the cover of a quit or a restart on it."""
        window = self._wizard or self
        window.deiconify()
        window.lift()
        window.focus_force()

    def _quit_by(self, way: str) -> None:
        """A person's quit, by the way it came: said in launcher.log before
        anything stops — a node that went away with no line of why read as a
        crash (2026-12-22). A signal says its own (utils.watch_signals), and
        a second quit is the first one's (_quit)."""
        if not self._quit_asked:
            logger.info("%s: the launcher stops its services and ends", way)
        self._quit()

    def _quit(self):
        """Full quit: stop services and exit. Every way in — the button,
        Cmd+Q and the Dock, the tray, a signal — lands here, and a second one
        while the first is stopping things is the same quit; one during an
        update relaunch ends it there unless its successor's start had
        begun."""
        self._quit_asked = True
        if self._shutting_down:
            return
        self._shutting_down = True   # stop the stats worker from rescheduling onto a dying loop
        # At once, not after the goodbyes: a backend that stops by itself
        # meanwhile (a session's end signals each of its processes) is no
        # crash
        self.service_manager.closing()
        self._cover("Shutting down — stopping services…")
        # SSE readers block on a socket that is never going to close by
        # itself — unblock them before anything waits on their threads.
        self.api_client.close_streams()
        self.update()

        def _shutdown():
            try:
                self._stop_everything()
            finally:
                # The window goes whatever the stop met: one that raised (no
                # PostgreSQL to stop, at the first-run wizard) left a process
                # with no window, which only the same signal again would end
                self.ui_call(self._final_quit)

        threading.Thread(target=_shutdown, daemon=True).start()

    def _cover(self, message: str) -> None:
        """Quitting or relaunching: the window can start nothing any more.
        Its controls go under a cover, the dialogs close and the tray icon
        goes, because a scan, a tool, a restore or an update begun now would
        run into services being stopped under it — or start them again
        behind the closed window. A cover rather than disabling buttons:
        flows still in flight re-enable theirs when they finish."""
        for window in self.winfo_children():
            if isinstance(window, tkinter.Toplevel):
                window.destroy()
        self._wizard = None
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        self._cover_frame = ctk.CTkFrame(self, corner_radius=0,
                                         fg_color=self.cget("fg_color"))
        self._cover_frame.place(relx=0, rely=0, relwidth=1, relheight=1)
        self._cover_frame.lift()
        ctk.CTkLabel(self._cover_frame, text="Sautium",
                     font=ctk.CTkFont(size=24, weight="bold")).pack(pady=(15, 5))
        ctk.CTkLabel(self._cover_frame, text=message,
                     text_color="gray").pack(pady=10)

    def _uncover(self) -> None:
        self._cover_frame.destroy()
        self._cover_frame = None

    def _stop_everything(self) -> None:
        """Stop P2P and every service, then clear the session marker so the
        next start does not report an unclean shutdown. Worker-thread only —
        both quitting and the update relaunch go through it."""
        running = [run for run in self._jobs.values() if run.running]
        for run in running:
            # A child removes its .part on cancel; give it the moment that
            # takes before PostgreSQL goes away under its pg_dump.
            run.cancel()
        for run in running:
            run.wait(15)
        with self._p2p_lifecycle:
            if self.p2p_manager:
                try:
                    self.p2p_manager.stop()
                except Exception as e:
                    logger.debug(f"P2P stop error: {e}")
        self.service_manager.close()
        from desktop.config_manager import get_data_dir
        from desktop.p2p import diag_events
        diag_events.clear_session_marker(get_data_dir())

    def _stop_for_session_end(self) -> None:
        """Windows is ending the session, or closing the launcher's console:
        the backend and PostgreSQL stop before its processes are terminated.
        Runs on the session-end thread inside WM_ENDSESSION, or the thread
        Windows calls the console's close in on, and never touches Tk.
        Windows waits seconds, not the 17 a P2P goodbye can take — the rest
        dies with the process."""
        self._quit_asked = True       # a relaunch under way ends, starts nothing again
        self._shutting_down = True
        self.service_manager.close()
        from desktop.config_manager import get_data_dir
        from desktop.p2p import diag_events
        diag_events.clear_session_marker(get_data_dir())

    def _restart_self(self, changelog: Optional[list] = None) -> None:
        """Come back as a NEW process — the only way launcher-side code from
        an update takes effect. Python cannot swap the module a live object
        was built from, and the object that would have to do the swapping is
        this app: importlib.reload only ever reached a hand-written list of
        P2P modules, never launcher.py itself, and silently missed anything
        the list forgot.

        Stop first. That releases the sync and media ports and clears the
        session marker, so the successor starts clean and its node.started
        does not report an unclean shutdown; by the time it reaches Tk and
        binds anything, this process is long gone.

        A packaged install comes back through its bootstrap (SAUTIUM_BOOTSTRAP
        — desktop/macos/bootstrap.py, desktop/windows/bootstrap.py), which
        installs a changed desktop/requirements.txt before the new launcher
        code imports from it; a checkout comes back as `python -m desktop`,
        its owner keeps that environment. On macOS the bootstrap is reached
        through LaunchServices (`open -n` on the bundle), as Finder starts
        it: a process this one spawns is a bare python3 to macOS — a Dock
        tile and an app name of its own while the Sautium tile disappears,
        which read as "the launcher closed" (2026-09-25)."""
        if changelog:
            logger.info("Update applied: %s", "; ".join(changelog))
            # The successor is the one that can show it: a dialog here would
            # hold the node down — services already stopped — until somebody
            # walked back and clicked OK.
            self.config["_pending_changelog"] = changelog
            self._keep_config()
        if self._shutting_down:
            return      # Quit came during the update and wins; the next start shows the changelog
        self._shutting_down = True
        logger.info("The update restarts the launcher: it stops its services first")
        self.service_manager.closing()      # as a quit does: see _quit
        self._cover("Restarting Sautium…")
        self.api_client.close_streams()
        self.update()

        def _relaunch():
            try:
                self._stop_everything()
            except Exception:
                # The successor would start beside what did not stop: this
                # process stays, or quits if a quit came (_stay_after_all)
                logger.exception("Relaunch given up: the stop before it failed")
                self.ui_call(self._stay_after_all)
                return
            if self._quit_asked:
                # A quit came meanwhile — a signal, a Quit the cover hid: this
                # process ends here, and the next start shows the changelog
                logger.info("Relaunch given up: a quit came during it")
                self.ui_call(self._final_quit)
                return
            bootstrap = os.environ.get("SAUTIUM_BOOTSTRAP")
            if bootstrap and sys.platform == "darwin":
                # .../Sautium.app/Contents/Resources/bootstrap.py; -n because
                # this instance of the app is still running.
                cmd = ["open", "-n", str(Path(bootstrap).parents[2])]
            elif bootstrap:
                cmd = [sys.executable, bootstrap]
            else:
                cmd = [sys.executable, "-m", "desktop"]
            logger.info("Relaunching: %s (cwd=%s)", " ".join(cmd),
                        get_project_root())
            self._one.let_go()          # the successor asks for the folder as it starts
            try:
                if cmd[0] == "open":
                    # `open` returns once LaunchServices took the launch, and
                    # says so in its exit code — a moved bundle fails here.
                    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
                else:
                    subprocess.Popen(cmd, cwd=str(get_project_root()),
                                     start_new_session=True)
            except (OSError, subprocess.SubprocessError) as e:
                logger.error(f"Relaunch failed: {e}")
                self.ui_call(self._stay_after_all)
                return
            self.ui_call(self._final_quit)

        threading.Thread(target=_relaunch, daemon=True).start()

    def _stay_after_all(self) -> None:
        """An update relaunch that started no successor — its stop or the
        start failed: this process stays, unless a quit came meanwhile, which
        goes on as the quit it is. On the Tk thread, where _quit runs: one
        of the two comes first, and a quit after this is an ordinary one.
        _stop_everything closed the services (PostgreSQL included, which the
        backend needs), P2P and the session marker, or what it got to before
        it failed, _restart_self the event streams: all of it comes back as at
        a start — not quitting any more first, so the start's "up" or "down"
        meets a window that knows it."""
        if self._quit_asked:
            logger.info("Relaunch failed, and a quit came during it: the launcher ends")
            self._final_quit()
            return
        if not self._one.take():
            logger.info("Relaunch failed, and Sautium was started again meanwhile: this launcher ends")
            self._final_quit()
            return
        self._watch_other_starts()
        from desktop.config_manager import get_data_dir
        from desktop.p2p import diag_events
        self._shutting_down = False
        try:
            diag_events.write_session_marker(get_data_dir())
        except OSError as e:
            logger.warning(f"diag: session marker not written — {e}")
        self.service_manager.reopen()
        self._streams_started = False
        self.p2p_manager = None

        def _shown():
            if not self._shutting_down:         # a quit meanwhile keeps its own cover
                self._uncover()

        def _start():
            try:
                ok = self.service_manager.start_all()
            except Exception as e:
                logger.error(f"Start after a failed relaunch failed: {e}", exc_info=True)
                detail = str(e)[:200]
                self.ui_call(_shown)
                self.ui_call(lambda: self._show_node_down("Restart failed", detail))
                self.ui_call(self._update_flow_idle)
                # Last, as at a start: the spool writes to the disk that may be what failed
                diag_events.spool(get_data_dir(), "service.start_failed",
                                  {"step": "start_all", "error": str(e)[:500]})
                return
            self.ui_call(_shown)
            if ok:
                self.ui_call(lambda: self._set_status(
                    "error", "Restart failed — the update applies on the next start"))
            self.ui_call(self._update_flow_idle)

        threading.Thread(target=_start, daemon=True).start()

    def _final_quit(self):
        if self._qr_timer:
            try:
                self.after_cancel(self._qr_timer)
            except Exception:
                pass
            self._qr_timer = None
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        # Everything is stopped and no window can be shown from here: a start
        # of Sautium is a start again
        self._one.let_go()
        # Cancel ALL pending Tcl after-events to avoid
        # "invalid command name" errors from CustomTkinter internals
        try:
            self.tk.eval('foreach id [after info] {after cancel $id}')
        except Exception:
            pass
        self.destroy()


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is not SystemExit:
        logger.error("Thread %s ended on an error", args.thread.name if args.thread else "?",
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def main():
    """Entry point for the launcher (`python -m desktop`, whose __main__
    shows what stopped it before its window could)."""
    from desktop.config_manager import get_data_dir

    # Before anything in the data folder is touched, its log included: two
    # processes rotating one file lose each other's lines
    data_dir = get_data_dir()
    one = OneLauncher(data_dir)
    if not one.take():
        one.show_the_first()
        return
    try:
        _run(one, data_dir)
    finally:
        # A launcher that broke offers its report (__main__), a window that
        # shows nothing else: the next start is a start
        one.let_go()


def _run(one: OneLauncher, data_dir: Path) -> None:
    # A GUI launch (Finder .app, Explorer shortcut) inherits stdout/stderr on
    # /dev/null — or, on a windowed interpreter, nothing at all — so every P2P
    # line — the only record of sync, DHT and relay work, which no other
    # process keeps — used to vanish. The file handler is the launcher's log;
    # the stream handler still serves a terminal run.
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    try:
        handlers.append(RotatingFileHandler(
            data_dir / "launcher.log",
            maxBytes=8 * 1024 * 1024, backupCount=3, encoding="utf-8",
        ))
    except OSError as e:
        print(f"launcher.log unavailable: {e}", file=sys.stderr)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        handlers=handlers,
    )
    # Nor is there a console for a worker thread's last words: one that ends
    # on an error (the start sequence, P2P, a flow) leaves them in the log.
    threading.excepthook = _log_thread_exception

    # Before anything looks for a tool: a GUI launch has neither Sautium's own
    # tools nor Homebrew on PATH.
    from desktop.utils import claim_windows_app_identity, fail_critical_errors, repair_gui_path
    repair_gui_path()
    # Before the first child: one that cannot load a DLL ends with its
    # status rather than wait behind a dialog
    fail_critical_errors()
    # Before the first window: the taskbar identity the installer's shortcut
    # carries, the mutex Setup waits on, the icon every window gets.
    claim_windows_app_identity()
    from desktop.icon import brand_windows
    brand_windows(data_dir)

    gc.disable()        # LauncherApp._collect_garbage is the collector here
    app = LauncherApp(one)
    try:
        app.mainloop()
    except BaseException:
        # The folder is let go of next: nothing of this launcher's may run on it
        app.service_manager.close()
        raise


if __name__ == "__main__":
    main()
