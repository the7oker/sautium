"""
Service lifecycle manager for Sautium desktop launcher.

Manages two processes:
1. PostgreSQL (pg_ctl)
2. FastAPI backend (uvicorn)
"""

import json
import logging
import os
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Callable

import psutil
import psycopg2

from desktop import vc_runtime, windows_firewall
from desktop.node_stop import STOP_CEILING_S
from desktop.utils import PORT_ADVICE, port_refusal

logger = logging.getLogger(__name__)

BACKEND_MODULE = "desktop.backend_serve"
# In the backend's site-packages from before a pip to the flush of what it
# laid: the packages it was at (_lay_in)
_LAYING = ".sautium-laying"
# A backend that survived this long crashed on its own trouble, not a boot
# loop — the restart budget resets.
_STABLE_UPTIME_SECONDS = 300
_MAX_CRASH_RESTARTS = 3
# The backend announces itself bound (desktop/backend_serve.py). The window
# hears "down" after this patience, but the wait goes on (_await_ready).
_READY_PATIENCE_SECONDS = 120
_AT_A_STEP = "Preparing the database for this version. This can take a while on a large library."
# The wait for the backend's own stop, which ends on an event: open requests
# get two seconds (desktop/backend_serve.py), the event streams end at once
# (backend/serving.py), the lifespan's waits run side by side, the longest a
# benchmark putting HQPlayer back, six (backend/main.py) — and then it waits
# for a pass inside a model to finish the track or batch it is on, joined
# before the interpreter's end, where a thread still inside torch aborted the
# process (B-293). On an accelerator that is seconds; this is the safety net
# every stop path shares (desktop/node_stop.py), past which the kill. Only
# where the stop is a signal: Windows' is a terminate, which runs no lifespan.
_STOP_SECONDS = STOP_CEILING_S
# What the backend left running when it ended: a terminate, this long, a kill
_LEFT_SECONDS = 2
# A process killed is waited for, this long: a child never waited for is left
# a zombie
_KILLED_SECONDS = 5


def _tell(proc: psutil.Process, how: str, *args) -> bool:
    """proc.terminate(), kill() or send_signal(sig), to a process that may
    have ended meanwhile: then it is as it was told to be. One that refuses
    — another user's, or an errno psutil passes on as it is (Windows'
    TerminateProcess) — is said, and False: the waits after it leave it
    out, as Windows refuses its wait too (a process above the launcher's
    integrity level), and the rest of the stop goes on."""
    try:
        getattr(proc, how)(*args)
    except psutil.NoSuchProcess:
        pass
    except (psutil.AccessDenied, OSError) as e:
        logger.warning(f"PID {_named(proc)} refused its {how}: {e!r}")
        return False
    return True


def _named(proc: psutil.Process) -> str:
    """A process for a log line: its pid and, where it can be read, its name.
    Only the line's: whatever reading the name raises — on macOS psutil
    passes on RuntimeError, OSError and, for a long name it completes from
    the command line, a SystemError — what is done to the process is not
    changed by it."""
    try:
        return f"{proc.pid} ({proc.name()})"
    except Exception:
        return str(proc.pid)


def _argv(proc: psutil.Process) -> list:
    """A process's command line, or none where it cannot be read — whatever
    psutil raises for one process (_stop_left_backends says which)."""
    try:
        return proc.cmdline()
    except (psutil.Error, RuntimeError, OSError, SystemError):
        return []


def _same_folder(a, b) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


FIREWALL_ASKED = ("Windows is about to ask for permission, for its “Windows Command Processor”. “Yes” lets phones and "
                  "players on your home network reach Sautium.")
_FIREWALL_DECLINED = (
    "Windows' firewall was not opened for Sautium, so phones and players cannot reach this computer. Windows may now "
    "ask by itself about “Python” and “Sautium”: both are parts of this app.\n\n"
    "Sautium will not ask again. To let your devices in later, press “Let devices in…” in its window, at home. "
    "Windows asks for an administrator's permission.")
FIREWALL_UNCHANGED = "Windows' firewall still says the same about Sautium. The log says why: launcher.log."


def _firewall_declined() -> Path:
    """Kept while the firewall's rules were asked for and are not in, by their
    names (an earlier launcher's among them)."""
    from desktop.config_manager import get_data_dir
    return get_data_dir() / "firewall-declined.txt"


class _LateStart:
    """A backend that missed its start window, and the wait that goes on for
    it: `ended` once it is known how, `failure` then why not, None if up."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.ended = threading.Event()
        self.failure: Optional[str] = None


_START_FAILED = {"exited": "The backend stopped while starting",
                 "lost": "The database connection broke while the backend started",
                 None: f"No answer from the backend for {_READY_PATIENCE_SECONDS // 60} minutes"}


class ServiceManager:
    """Manages the lifecycle of backend services."""

    def __init__(self, config: dict):
        self.config = config
        self.backend_proc: Optional[subprocess.Popen] = None
        # Watchdog wiring: on_backend_event(state, message) fires from the
        # watchdog thread with state ∈ {"crashed", "restarted", "gave_up"}.
        self.on_backend_event: Optional[Callable[[str, str], None]] = None
        # on_backend_state(up, status, detail): the backend is up, or a start
        # failed (status, detail) — from whichever thread started it, a
        # backend that answered late included. The one source the window
        # follows; never fired for a start refused while closing.
        self.on_backend_state: Optional[Callable[[bool, str, str], None]] = None
        self.last_failure: Optional[str] = None     # the detail of the last "down"
        # What a start did that is said once, in a window of its own when the
        # services are up (take_start_notes): the database moved off
        # Homebrew's PostgreSQL, a data folder moved aside
        self.start_notes: list = []
        self._late_start: Optional[_LateStart] = None
        self._backend_stopping = False
        self._backend_started_at = 0.0
        self._crash_restarts = 0
        # close() is final: a start either spawned under this lock before
        # close() took it — and close() stops it — or finds _closed set.
        self._lifecycle = threading.Lock()
        self._closed = False
        # One whole start of the services at a time: settings saved while one
        # is under way (a recovering database takes minutes) start them after
        # it, never beside it. A quit does not wait for it (close); the
        # watchdog's restart of a crashed backend is no such start
        self._starting = threading.RLock()
        # One administrator's prompt at a time: a start waits for the one the
        # window's button asked for
        self._firewall_step = threading.Lock()
        # What stopped listening in this process (its P2PManager's loops),
        # told to every backend it starts (B-390)
        from desktop.backend_serve import LoopsStopped
        from desktop.config_manager import local_db_dsn
        self.loops_stopped = LoopsStopped(lambda: local_db_dsn(self.config))
        from desktop.utils import get_project_root
        self._project_root = get_project_root()
        self._backend_dir = self._project_root / "backend"

    @property
    def ports(self) -> dict:
        return self.config.get("ports", {"postgres": 5432, "web": 8000})

    # ================================================================
    # PostgreSQL
    # ================================================================

    def start_postgres(self, progress_cb: Optional[Callable] = None) -> bool:
        """Start PostgreSQL and run migrations."""
        return self._start_postgres(progress_cb) is None

    def _start_postgres(self, progress_cb: Optional[Callable]) -> Optional[str]:
        """None once PostgreSQL is up and migrated, otherwise why not."""
        from desktop.config_manager import LOOPBACK, SettingsError
        from desktop.db_init import (
            start_postgres, running_port, run_migrations,
            get_pg_bin_dir, ensure_postgres, initialize_cluster, moving_from_homebrew,
            create_database, ensure_pgvector_windows, await_closing, wait_until_accepting, settle_engine,
            settle_password, cluster_made, settle_ports,
        )

        password = self.config.get("postgres_password", "changeme")

        # The binaries of this release's pin (one path for both OSes: a
        # changed pin installs them again). Bare-metal Linux is expected to
        # provide PostgreSQL itself.
        if sys.platform in ("win32", "darwin"):
            moving = moving_from_homebrew()
            failure = ensure_postgres(progress_cb)
            if failure is not None:
                return failure
            if moving:
                # Said once the services are up, or at the next start's if
                # this one stops: the move itself is done
                self.start_notes.append("The database now runs on Sautium's own PostgreSQL. Homebrew's "
                                        "postgresql@18 and pgvector are no longer used by Sautium.")
            if sys.platform == "win32":
                failure = ensure_pgvector_windows(progress_cb)
                if failure is not None:
                    return failure
        else:
            try:
                get_pg_bin_dir()
            except FileNotFoundError:
                logger.error("PostgreSQL not found. Install it manually.")
                return "PostgreSQL is not installed"

        new = not cluster_made()
        failure = initialize_cluster(password, progress_cb=progress_cb, notes=self.start_notes)
        if failure is not None:
            return failure
        if new:
            try:
                settle_ports(self.config)
            except SettingsError as e:
                return str(e)
        port = self.ports["postgres"]

        await_closing(progress_cb)
        with self._lifecycle:
            if self._closed:
                logger.info("PostgreSQL not started: the launcher is quitting")
                return "The launcher is quitting"
            if progress_cb and running_port() != port:
                progress_cb("Starting PostgreSQL...")
            if not start_postgres(port=port):
                return port_refusal(port, LOOPBACK) or "PostgreSQL did not start"
        # Running is not yet taking connections: a server that crashed answers
        # "not yet" (57P03) while it recovers. Not under the lifecycle lock:
        # it spawns nothing, and close() ends the wait by stopping the server.
        if not wait_until_accepting(port, progress_cb):
            return "PostgreSQL does not accept connections"
        failure = settle_password(self.config, port)
        if failure is not None:
            return failure
        password = self.config["postgres_password"]

        # Create database/role if needed (first run)
        if progress_cb:
            progress_cb("Checking database...")
        try:
            create_database(password, port=port, progress_cb=progress_cb, notes=self.start_notes,
                            restored=self._restore_done)
        except Exception as e:
            logger.error(f"create_database: {e}")
            return f"The database could not be set up: {str(e)[:200]}"
        # Before the migrations and the backend: the letters a database made
        # under LC_CTYPE C lacks, the index rebuild they or a new collation
        # library ask, pgvector's catalog
        # A backend an earlier launcher left running writes through the
        # indexes a rebuild remakes, and its pool reconnects to a session
        # ended under it: the rebuild sweeps it first (start_backend's own
        # sweep is later). Never this launcher's own backend.
        def before_rebuild():
            if not (self.backend_proc and self.backend_proc.poll() is None):
                self._stop_left_backends(self.ports.get("web", 8000))

        try:
            failure = settle_engine(password, port=port, progress_cb=progress_cb, before_rebuild=before_rebuild)
        except psycopg2.Error as e:
            logger.error(f"settle_engine: {e}")
            return f"The database could not be set up: {str(e).strip()[:200]}"
        if failure is not None:
            return failure

        # Wait for connection
        if progress_cb:
            progress_cb("Connecting to database...")
        if not self._wait_for_postgres(password, port):
            return "PostgreSQL does not accept connections"

        # Run pending migrations
        if progress_cb:
            progress_cb("Checking migrations...")
        try:
            run_migrations(password, port=port, progress_cb=progress_cb)
        except Exception as e:
            logger.error(f"Migration failed: {e}")
            return f"A database migration failed: {str(e)[:200]}"

        return None

    def _restore_done(self) -> None:
        """The set-up's restore, cut in its swap, was finished by this start:
        the window has nothing left to offer
        (LauncherApp._offer_unfinished_restore)."""
        if not self.config.get("restore_pending"):
            return
        from desktop.config_manager import SettingsError, save_config
        self.config["restore_pending"] = ""
        try:
            save_config(self.config)
        except SettingsError as e:
            logger.warning("Kept in this session alone: %s", e)

    def take_start_notes(self) -> list:
        notes, self.start_notes = self.start_notes, []
        return notes

    def stop_postgres(self) -> bool:
        """Stop PostgreSQL."""
        from desktop.db_init import stop_postgres
        return stop_postgres()

    def _wait_for_postgres(self, password: str, port: int, timeout: int = 20) -> bool:
        """Wait for PostgreSQL to accept connections."""
        import psycopg2

        from desktop.config_manager import LOOPBACK

        for _ in range(timeout):
            try:
                conn = psycopg2.connect(
                    host=LOOPBACK, port=port,
                    user="sautium", password=password,
                    dbname="sautium",
                    connect_timeout=2,
                )
                conn.close()
                return True
            except psycopg2.OperationalError:
                time.sleep(1)

        logger.error("PostgreSQL connection timeout")
        return False

    # ================================================================
    # Backend (FastAPI / uvicorn)
    # ================================================================

    def _get_backend_python(self) -> str:
        """Return path to Python for the backend (embedded 3.12 on Windows)."""
        from desktop.python_env import get_backend_python
        return get_backend_python()

    def _ensure_backend_python(self, progress_cb: Optional[Callable] = None) -> bool:
        """Ensure embedded Python 3.12 is available (Windows only), with the
        Microsoft C++ runtime its packages import beside it (vc_runtime:
        python.org's zip carries the vcruntime140 pair alone, older than the
        packages' toolsets). Without the runtime
        the backend still starts, said in the log: what imports it (the
        model stack's check, Japanese romanisation) fails on its own path,
        and the next start places it."""
        if sys.platform != "win32":
            return True

        from desktop.python_env import download_embedded_python, get_python_dir, is_python_ready
        if not (is_python_ready() or download_embedded_python(progress_cb)):
            return False
        try:
            vc_runtime.place(get_python_dir(), vc_runtime.INTERPRETER, progress_cb)
        except (vc_runtime.Unavailable, OSError) as e:
            logger.error("The backend's C++ runtime is not in %s: %s", get_python_dir(), e)
        return True

    def _ensure_backend_deps(self, progress_cb: Optional[Callable] = None) -> Optional[str]:
        """The backend runtime's packages — the core partition of this
        platform's lock (desktop/locks.py) — in place: None once they are,
        otherwise why not. Stage 1 of a first run (FIRST-RUN-1): the model
        stack is the backend's to install, in the background, into a folder
        of its own (backend/ml_stack.py), so the app opens after ~0.7 GB.

        No resolver runs: the wheels of the packages missing, or installed
        at another version, are fetched (desktop/downloads.fetch_wheels: four
        at a time, each checked against the lock as it arrives), checked
        again right before pip sees them, and laid in by pip with no index
        and no dependencies of its own. The record in the runtime's own
        site-packages (_deps_marker) holds the core's hash, this release's
        model stacks and whether the stack runs from its folder: a match is a
        start with nothing to do (a release that moves the stack alone is
        none: its old copy is not this release's).

        A stack runs only on the core it was resolved with (FIRST-RUN-1 P5):
        a folder of another release's stack loses its pointer
        (python_env.ensure_ml_pth), and the copy a launcher from before the
        split left in site-packages stays only while it is, whole, one of
        this release's stacks — otherwise it is uninstalled now, and the node
        starts without the models until stage 2 attaches this release's.
        Once the folder runs, the old copy goes either way; what an uninstall
        a held file stopped leaves, the next start removes."""
        if not self._ensure_backend_python(progress_cb):
            return "No Python for the backend"
        # Installs provisioned before the .pth existed get it here, every
        # start — cheap, and the backend's `desktop.*` imports depend on it.
        from desktop import locks
        from desktop.python_env import ensure_ml_pth, ensure_project_pth, ml_dir
        ensure_project_pth()

        python = self._get_backend_python()
        logger.info(f"Backend Python for deps: {python}")
        variant = locks.core_variant()
        if variant is None:
            return f"Sautium's launcher has no package lock for {sys.platform}: run the node's image"
        lock = locks.load(variant)
        core = locks.entries(lock, "core")
        marker = self._deps_marker(python)
        if marker is None:
            return f"The backend's Python does not start: {python}"
        site = marker.parent
        stacks = locks.stack_partitions()
        stack = ensure_ml_pth(site, stacks)
        record = f"{locks.partition_hash(core)} {','.join(sorted(stacks))} {'folder' if stack else 'site'}"
        if marker.exists() and marker.read_text().strip() == record and not (site / _LAYING).exists():
            logger.info("Backend dependencies already up to date")
            return None

        installed = self._installed(python)
        if installed is None:
            return f"The backend's Python does not start: {python}"
        # A core package counts only in site-packages: the copy the stack's
        # folder carries goes with that folder (a release that moves a
        # package from the stack to the core finds it there once)
        again = self._cut_short(site)
        wanted = [e for e in core if locks.canon(e.name) in again
                  or installed.get(locks.canon(e.name)) != (e.version, site)]
        if wanted:
            # What a cut left of them. A folder another package lays its files
            # in too (a namespace) stays, and pip writes over what is there
            torn = {n for e in core if locks.canon(e.name) in again for n in e.top_level}
            torn -= {n for e in core if locks.canon(e.name) not in again for n in e.top_level}
            wheels = ml_dir() / "core-wheels"
            failure = self._lay_in(python, wanted, wheels, site, torn, progress_cb)
            if failure is not None:
                return failure
        (site / _LAYING).unlink(missing_ok=True)
        if wanted:
            # Last: a cut before the packages are said to be laid finds the
            # wheels, and downloads none again
            try:
                shutil.rmtree(wheels)
            except OSError as e:
                # A scanner still reading a wheel pip just read: the backend's
                # start clears it (ml_stack._clean_up), never this start's failure
                logger.warning("The core's wheels stay in %s for now: %s", wheels, e)
        ml_names = {name for versions in stacks.values() for name in versions}
        legacy = {name: version for name, (version, where) in installed.items()
                  if name in ml_names and where == site}
        # The old copy is this release's own resolution where it is, whole,
        # one of its stacks
        whole = any(legacy == versions for versions in stacks.values())
        if legacy and (stack or not whole):
            if progress_cb:
                progress_cb("Removing the AI models' old copy…")
            logger.info("Uninstalling the model stack's old copy in site-packages (%d packages): %s",
                        len(legacy), f"the stack runs from {stack}" if stack
                        else "it is not this release's, and runs on no other core")
            result = subprocess.run(
                [python, "-I", "-m", "pip", "uninstall", "--isolated", "--yes", "--quiet", *sorted(legacy)],
                capture_output=True, text=True, timeout=1800, env=self._pip_env(),
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
            if result.returncode != 0:
                # pip removes package by package and puts back only the one
                # a held file (another program's) stopped: what is left is
                # part of the old copy. The node starts all the same — the
                # music is not the person's to lose for it —, and the backend
                # runs no stack that is not, whole, one of this release's
                # (ml_stack.foreign): without the models, or with this
                # release's at the folder's versions. The next start removes
                # the rest (no record written).
                last = (result.stderr.strip().splitlines() or ["pip failed"])[-1]
                now = self._installed(python) or {}
                left = sorted(f"{name} {version}" for name, (version, where) in now.items()
                              if name in legacy and where == site)
                logger.warning("The AI models' old copy was not all removed (%s): left in "
                               "site-packages: %s; the next start removes it, and until then the "
                               "models run only where it is at this release's versions",
                               last[:300], ", ".join(left) or "nothing")
                return None

        marker.write_text(record)
        # Before the marker moved into the interpreter, it sat in the data
        # root under a key of the interpreter's path
        from desktop.config_manager import get_data_dir
        for stale in get_data_dir().glob(".backend_deps_*"):
            stale.unlink(missing_ok=True)
        logger.info("Backend dependencies in place (%s, %d laid in)", variant, len(wanted))
        return None

    @staticmethod
    def _pip_env() -> dict:
        """pip with none of the machine's own configuration: a user's pip.ini
        that says --user or another index must not reach the runtime, nor the
        same said by their PIP_* (every pip of ours is --isolated)."""
        return dict(os.environ, PIP_CONFIG_FILE=os.devnull)

    @staticmethod
    def _installed(python: str) -> Optional[dict]:
        """What `python` has installed: {name: (version, the folder it is in)},
        the first copy of a name on its path (the one an import finds)."""
        from desktop import locks
        result = subprocess.run(
            [python, "-I", "-X", "utf8", "-c",
             "import importlib.metadata as m, json; print(json.dumps([[d.metadata['Name'], d.version, "
             "str(d.locate_file(''))] for d in m.distributions()]))"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        if result.returncode != 0:
            logger.error("Listing the backend runtime's packages failed: %s", result.stderr.strip()[-300:])
            return None
        found = {}
        for name, version, where in json.loads(result.stdout):
            if name:
                found.setdefault(locks.canon(name), (version, Path(where)))
        return found

    @staticmethod
    def _cut_short(site: Path) -> set:
        """The packages a pip in `site` was at when it was cut (_LAYING): the
        light went out, or the process was killed. Some are there in part or
        full of zeros, and count as installed all the same."""
        try:
            return set((site / _LAYING).read_text(encoding="utf-8").split())
        except FileNotFoundError:
            return set()

    @staticmethod
    def _mark_laying(site: Path, wanted: list) -> None:
        from desktop import locks
        from desktop.config_manager import write_whole
        write_whole(site / _LAYING, "\n".join(locks.canon(e.name) for e in wanted).encode("utf-8"), mode=0o644)

    def _doubt_the_core(self) -> None:
        """The backend stopped while starting: a package of the core that is
        not as its wheel laid it is laid again by the next start. Until
        2026-12-29 the record of the last install was written before the
        packages were on the disk, and a power cut just then left it vouching
        for files full of zeros."""
        from desktop import locks
        from desktop.python_env import holed
        marker = self._deps_marker(self._get_backend_python())
        if marker is None or not marker.exists():
            return
        core = locks.entries(locks.load(locks.core_variant()), "core")
        if not marker.read_text().startswith(locks.partition_hash(core)):
            return
        try:
            damaged = holed(marker.parent, core)
        except OSError as e:
            logger.warning("The backend's packages were not looked at: %s", e)
            return
        if damaged:
            logger.error("Damaged on the disk, and laid again by the next start: %s",
                         ", ".join(f"{e.name} {e.version}" for e in damaged))
            self._mark_laying(marker.parent, damaged)
            marker.unlink()

    def _lay_in(self, python: str, wanted: list, folder: Path, site: Path, torn: set,
                progress_cb: Optional[Callable]) -> Optional[str]:
        """`wanted`'s wheels fetched into `folder` and installed into `site`,
        `python`'s site-packages, `torn` removed there first (what a cut left
        of some of them): None once done and on the disk, otherwise why not
        (the verified wheels are there either way). From before pip on the
        packages are named in _LAYING, so a cut lays each of them again."""
        from desktop import downloads
        from desktop.python_env import PIP_ALONE, dist_info, flush_packages
        total_mb = sum(e.size for e in wanted) / 1e6
        said = [-1]

        def progress(done: int, total: int) -> None:
            step = int(done / 5e6)
            if progress_cb and step != said[0]:
                said[0] = step
                progress_cb(f"Downloading Sautium's packages… {done / 1e6:.0f} of {total_mb:.0f} MB")

        logger.info("Laying in %d packages of the core (%.0f MB)", len(wanted), total_mb)
        try:
            files = downloads.fetch_wheels(wanted, folder, progress)
        except (OSError, downloads.Refused) as e:
            return f"Sautium's packages did not download ({e}): {downloads.advice(e)}"
        for path, entry in zip(files, sorted(wanted, key=lambda e: -e.size)):
            if downloads.sha256_of(path) != entry.sha256:
                path.unlink()
                return f"{entry.filename} changed on the disk after its download; it was removed"
        if progress_cb:
            progress_cb("Installing Sautium's packages…")
        # What a cut left of a wheel at this version is no installed package:
        # pip would leave it as it is, or read the zeros in its RECORD
        try:
            self._mark_laying(site, wanted)
            for entry in wanted:
                if (left := dist_info(site, entry.name, entry.version)) is not None:
                    shutil.rmtree(left)
            for name in torn:
                left = site / name
                if left.is_dir():
                    shutil.rmtree(left)
                else:
                    left.unlink(missing_ok=True)
        except OSError as e:
            return f"The backend's packages did not install: {e}"
        # --no-compile: the first imports compile what they use (the core's
        # compile took 90 s of a 106 s install, FIRST-RUN-1 § 3.6)
        result = subprocess.run(
            [python, "-I", "-c", PIP_ALONE, "install", "--isolated", "--no-index", "--no-deps", "--no-compile",
             "--no-warn-script-location", "--quiet", *map(str, files)],
            capture_output=True, text=True, timeout=1800, env=self._pip_env(),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        if result.returncode != 0:
            logger.error(f"pip install failed: {result.stderr}")
            # pip's last line names what failed; it rides into the window and the report
            last = (result.stderr.strip().splitlines() or ["pip failed"])[-1]
            return f"The backend's packages did not install: {last[:200]}"
        try:
            flush_packages(site, wanted)
        except OSError as e:
            return f"The backend's packages did not install: {e}"
        return None

    @staticmethod
    def _deps_marker(python: str) -> Optional[Path]:
        """Where the record of the last install into `python` lives: in that
        interpreter's own site-packages, None when it does not run. A runtime
        that is replaced takes its packages and this record with it — the
        macOS app's runtime, which the backend shares, is copied afresh on a
        new release while its path stays — and one data root read by several
        interpreters (a checkout's venv beside the app's own) never lets one
        of them vouch for another."""
        # UTF-8 both ways: a profile folder's name is the user's, in any script
        result = subprocess.run(
            [python, "-X", "utf8", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode != 0 or not result.stdout.strip():
            logger.error("The backend's Python does not start (%s): %s",
                         python, (result.stderr or "").strip()[-300:])
            return None
        return Path(result.stdout.strip()) / ".sautium-backend-deps"

    def start_backend(self, progress_cb: Optional[Callable] = None) -> bool:
        """Start the FastAPI backend and say whether it is up. The window
        hears it either way (on_backend_state), a failure with its reason."""
        failure = self._start_backend(progress_cb)
        if failure is not None and not self._closed:
            self._backend_state(False, "Failed to start services", failure)
        return failure is None

    def _start_backend(self, progress_cb: Optional[Callable]) -> Optional[str]:
        """None once the backend is up, otherwise why it is not."""
        import psycopg2

        if self.backend_proc and self.backend_proc.poll() is None:
            late = self._late_start
            if late is None or late.proc is not self.backend_proc:
                logger.info("Backend already running")
                return None
            # Asked for again: never stopped for it, it may be minutes into its
            # start; Quit is the way out of one that hangs
            logger.info("The backend that missed its start window is still waited for")
            if progress_cb:
                progress_cb("Waiting for backend to be ready...")
            while not late.ended.wait(_READY_PATIENCE_SECONDS):
                if not self._at_a_step(progress_cb):
                    return _START_FAILED[None]
            return late.failure

        port = self.ports.get("web", 8000)

        # Before the packages are laid in: on Windows the files a backend left
        # from an earlier launcher holds open (torch's DLLs in an old copy, a
        # core .pyd) cannot be replaced or removed
        failure = self._free_port(port)
        if failure is not None:
            return failure

        # Auto-install dependencies if missing
        failure = self._ensure_backend_deps(progress_cb)
        if failure is not None:
            return failure

        if progress_cb:
            progress_cb("Starting backend server...")

        # Generated config goes to the launcher's own data dir, NOT into the
        # repo's backend/ — that directory is bind-mounted into the Docker
        # image as /app, and the backend's pydantic Settings reads ".env" from
        # its working directory. A file written here for the launcher was
        # therefore also read by the container, and every key compose did not
        # state explicitly leaked in: the container ran with the launcher's
        # GENA port (breaking DLNA eventing until compose was made explicit),
        # the launcher's random P2P port, and p2p_identity_dir pointing at a
        # Windows path. Two runtimes cannot share one config file.
        #
        # The launcher's backend does not need the file found — backend_env
        # below puts every key into the child's real environment, which
        # pydantic prefers over any file anyway.
        from desktop.config_manager import (backend_env_path, generate_env_file, generate_mcp_config,
                                            get_data_dir)
        env_path = backend_env_path()
        stale = self._backend_dir / ".env"
        if stale.exists():
            try:
                stale.unlink()
                logger.info("Removed shared backend/.env — the container read it too")
            except OSError as e:
                logger.warning("Could not remove stale backend/.env: %s", e)
        generate_env_file(self.config, env_path)
        generate_mcp_config(self.config, self._backend_dir / "mcp-windows.json")

        # Ensure the media binaries (ffmpeg/fpcalc/deno, and a Mac's git and
        # Node) resolve for the backend even when the launcher was started as
        # a GUI .app (minimal PATH without the bundled bins). The audio
        # pipeline shells out to them (audio_analysis, provenance, streaming).
        #
        # ensure_media_tools first: it's idempotent-fast when the binaries
        # exist, and it's the only retry path if the wizard's media step
        # failed or the tools were deleted — without it a missing ffmpeg
        # degrades to a silent "0/N enriched" with no recovery on relaunch.
        from desktop.db_init import ensure_media_tools, media_tool_dirs
        backend_python = self._get_backend_python()
        logger.info(f"Backend Python: {backend_python}")
        tools = ensure_media_tools(progress_cb)
        missing = [name for name, ok in tools.items() if not ok]
        if missing:
            logger.warning(
                "Media tools missing after ensure: %s — audio analysis/"
                "fingerprinting will be degraded until installed",
                ", ".join(missing),
            )
        env = self.backend_env(media_tool_dirs())
        token = secrets.token_hex(8)
        env["SAUTIUM_START_TOKEN"] = token

        # uvicorn on 0.0.0.0 through desktop/backend_serve.py, which also
        # announces the bind _await_ready waits on. Plain HTTP (PROGRESS.md
        # "HTTP on the LAN"): no certificate a phone would trust can exist for
        # a LAN address, so there is none, and the credential exchange is
        # boxed end to end instead.
        # The data folder is for the sweep: it says whose backend this is
        # once its launcher is gone (_left_backend).
        cmd = [backend_python, "-m", BACKEND_MODULE, str(port), str(get_data_dir())]

        # The backend's own peer surface (p2p_app.py), when this install runs
        # one, mints its pinned TLS cert itself — point it at the data dir, or
        # it would look for the container path.
        from desktop.config_manager import get_data_dir
        env["SAUTIUM_TLS_DIR"] = str(get_data_dir() / "tls")

        self._open_firewall(progress_cb)

        from desktop.config_manager import get_data_dir
        log_dir = get_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        backend_log = log_dir / "backend.log"
        from desktop.backend_serve import listen_for_ready
        from desktop.config_manager import local_db_dsn
        try:
            listener = listen_for_ready(local_db_dsn(self.config))
        except psycopg2.Error as e:
            logger.error(f"Backend not started: the database does not answer — {e}")
            return "The database does not answer"
        with self._lifecycle:
            if self._closed:
                listener.close()
                logger.info("Backend not started: the launcher is quitting")
                return "The launcher is quitting"
            # Log backend output to file instead of PIPE (PIPE can block on
            # Windows). The previous run's log survives as backend.log.1: a
            # crash tail has to outlive the restart that follows it, or
            # support never sees it. The old handle is closed first — Windows
            # refuses to rename an open file.
            previous_handle = getattr(self, "_backend_log_file", None)
            if previous_handle:
                previous_handle.close()
            if backend_log.exists():
                backend_log.replace(log_dir / "backend.log.1")
            self._backend_log_file = open(backend_log, "w", encoding="utf-8")

            kwargs = {
                "cwd": str(self._backend_dir),
                "env": env,
                "stdout": self._backend_log_file,
                "stderr": self._backend_log_file,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                # A session of its own: a terminal's Ctrl+C or hangup does not
                # reach the backend, and the launcher, which says it, stops
                # the backend in order (utils.watch_signals). A session's end
                # still signals each of its processes, the backend among them:
                # closing() and serving.Server keep that stop whole.
                kwargs["start_new_session"] = True

            try:
                self._backend_stopping = False
                self.backend_proc = subprocess.Popen(cmd, **kwargs)
                logger.info(f"Backend started (PID {self.backend_proc.pid}) on port {port}")
                logger.info(f"Backend log: {backend_log}")
            except Exception as e:
                logger.error(f"Failed to start backend: {e}")
                self._backend_log_file.close()
                listener.close()
                return f"The backend could not be started: {e}"

        if progress_cb:
            progress_cb("Waiting for backend to be ready...")
        return self._await_ready(self.backend_proc, listener, token, progress_cb)

    def _await_ready(self, proc: subprocess.Popen, listener, token: str,
                     progress_cb: Optional[Callable] = None) -> Optional[str]:
        """None once the backend is up, otherwise why not. Two events end the
        wait, no /health poll: the announcement that carries this start's
        token, sent once uvicorn is bound (desktop/backend_serve.py), or the
        process ending first (_signal_exit). After _READY_PATIENCE_SECONDS the
        caller is told it is down, but the wait goes on behind it — a backend
        that answers late (a slow first seed) is reported up the moment it
        does. Not while a one-time step of the start is at work, which runs as
        long as the library makes it (B-618): that is said, and the patience
        begins again."""
        wake_r, wake_w = socket.socketpair()
        threading.Thread(target=self._signal_exit, args=(proc, wake_w),
                         daemon=True, name="backend-exit").start()
        verdict = self._next_verdict(listener, wake_r, token, _READY_PATIENCE_SECONDS)
        while verdict is None and self._at_a_step(progress_cb):
            verdict = self._next_verdict(listener, wake_r, token, _READY_PATIENCE_SECONDS)
        if verdict is None:
            logger.error(f"Backend did not become ready within {_READY_PATIENCE_SECONDS}s "
                         f"— still waiting for it. Log: {self._read_backend_log_tail()}")
            self._late_start = _LateStart(proc)
            threading.Thread(target=self._late_ready, args=(self._late_start, listener, wake_r, token),
                             daemon=True, name="backend-late-ready").start()
            return _START_FAILED[None]
        listener.close()
        wake_r.close()
        if verdict == "exited":
            logger.error(f"Backend exited early: {self._read_backend_log_tail()}")
            if not (self._closed or self._backend_stopping):    # not by our own stop: a Quit waits for no look
                self._doubt_the_core()
            return _START_FAILED["exited"]
        if verdict == "lost":
            self._stop_unheard(proc)
            return _START_FAILED["lost"]
        self._backend_up(proc)
        return None

    def _at_a_step(self, progress_cb: Optional[Callable]) -> bool:
        """Whether a one-time step of the backend's start is at work, said to
        the window where it is."""
        import psycopg2

        from desktop.backend_serve import steps_at_work
        from desktop.config_manager import local_db_dsn
        try:
            at_work = steps_at_work(local_db_dsn(self.config))
        except psycopg2.Error as e:
            logger.warning(f"Whether the node is at a one-time step is not known: {e}")
            return False
        if at_work and progress_cb:
            progress_cb(_AT_A_STEP)
        return at_work

    @staticmethod
    def _next_verdict(listener, wake_r: socket.socket, token: str,
                      timeout: Optional[float]) -> Optional[str]:
        """"ready", "exited", "lost" (the LISTEN connection broke), or None
        when `timeout` passed first. Blocks on the two sockets alone."""
        import psycopg2
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            readable, _, _ = select.select([listener, wake_r], [], [], wait)
            if not readable:
                return None
            if wake_r in readable:
                return "exited"
            try:
                listener.poll()
            except psycopg2.Error:
                return "lost"
            tokens = {n.payload for n in listener.notifies}
            listener.notifies.clear()
            if token in tokens:
                return "ready"

    def _late_ready(self, late: _LateStart, listener, wake_r: socket.socket,
                    token: str) -> None:
        """The rest of _await_ready's wait, after its caller stopped waiting."""
        try:
            verdict = self._next_verdict(listener, wake_r, token, None)
        finally:
            listener.close()
            wake_r.close()
        if verdict == "ready":
            logger.info("Backend answered after its start window")
            self._backend_up(late.proc)
        elif verdict == "lost":
            self._stop_unheard(late.proc)
        else:
            logger.info("The backend that missed its start window did not come up")
        late.failure = _START_FAILED.get(verdict)
        late.ended.set()

    def _stop_unheard(self, proc: subprocess.Popen) -> None:
        """The LISTEN connection broke while the backend started: its
        announcement can no longer be heard, so it is stopped — "down" stays
        true, and the port is free for the next start."""
        logger.error("Backend start: the LISTEN connection broke — stopping the backend")
        if proc is self.backend_proc:
            self.stop_backend()

    @staticmethod
    def _signal_exit(proc: subprocess.Popen, wake_w: socket.socket) -> None:
        """Wake the readiness wait when the process ends — proc.wait() is the
        event; select() cannot take a process handle on every platform."""
        proc.wait()
        try:
            wake_w.send(b"x")
        except OSError:
            pass        # the wait ended first and closed its side: nobody to wake
        finally:
            wake_w.close()

    def _backend_up(self, proc: subprocess.Popen) -> None:
        """The backend announced itself bound: the watchdog, the sleep hold,
        and the window. A process stopped or replaced while it was starting
        is nobody's news."""
        if proc is not self.backend_proc:
            return
        from desktop.utils import keep_awake
        logger.info("Backend is ready")
        self._backend_started_at = time.time()
        threading.Thread(target=self._watch_backend, args=(proc,),
                         daemon=True, name="backend-watchdog").start()
        keep_awake(True)
        # A backend announces itself once it listens for the word
        # (db_pool.hear_the_launcher): a new one holds nothing of it
        self.loops_stopped.tell()
        self._backend_state(True, "", "")

    def _backend_state(self, up: bool, status: str, detail: str) -> None:
        if not up:
            self.last_failure = detail
        if self.on_backend_state is not None:
            self.on_backend_state(up, status, detail)

    def stop_backend(self) -> None:
        """Stop the backend process."""
        self._backend_stopping = True
        self._stop_process(self.backend_proc, "Backend")
        self.backend_proc = None
        if hasattr(self, "_backend_log_file") and self._backend_log_file:
            self._backend_log_file.close()
            self._backend_log_file = None

    def _watch_backend(self, proc: subprocess.Popen) -> None:
        """Event-driven death watch: blocks on the process handle, no
        polling. A deliberate stop/replace exits silently, and so does a
        death once the launcher is quitting (closing); a crash logs the
        log tail, notifies the UI and restarts — fast deaths burn a limited
        budget so a boot-loop can't spin forever."""
        proc.wait()
        if self._backend_stopping or self._closed or proc is not self.backend_proc:
            return
        uptime = time.time() - self._backend_started_at
        tail = self._read_backend_log_tail()
        logger.error(
            f"Backend died unexpectedly (exit {proc.returncode}, "
            f"uptime {uptime:.0f}s). Log tail:\n{tail}")
        if uptime >= _STABLE_UPTIME_SECONDS:
            self._crash_restarts = 0
        self._crash_restarts += 1
        crash = {"rc": proc.returncode, "uptime_s": int(uptime),
                 "restarts": self._crash_restarts, "log_tail": tail}
        if self._crash_restarts > _MAX_CRASH_RESTARTS:
            message = (f"Backend crashed {self._crash_restarts} times in a row — "
                       "not restarting, see backend.log")
            self._notify_backend_event("gave_up", message, **crash)
            self._backend_state(False, "Backend down", message)
            return
        self._notify_backend_event(
            "crashed", f"Backend crashed (exit {proc.returncode}) — restarting...",
            **crash)
        if self.start_backend():
            self._notify_backend_event("restarted", "Backend restarted after crash")
        else:
            self._notify_backend_event(
                "gave_up", "Backend restart failed — see backend.log", **crash)

    def _notify_backend_event(self, state: str, message: str, **detail) -> None:
        """Tray + support diagnostics. The log tail stays a LOCAL detail
        (diag_protocol.LOCAL_ONLY_FIELDS): a report says the backend died,
        the bundle the master then asks for says why."""
        from desktop.config_manager import get_data_dir, local_db_dsn
        from desktop.p2p import diag_events
        diag_events.record_or_spool(local_db_dsn(self.config), get_data_dir(),
                                    f"backend.{state}", {"message": message, **detail})
        if self.on_backend_event is not None:
            self.on_backend_event(state, message)

    def _read_backend_log_tail(self) -> str:
        """Read last lines from backend log file."""
        try:
            from desktop.config_manager import get_data_dir
            log_file = get_data_dir() / "backend.log"
            if log_file.exists():
                lines = log_file.read_text(encoding="utf-8", errors="replace").strip().split("\n")
                return "\n".join(lines[-20:])
        except Exception:
            pass
        return "(no log available)"

    # ================================================================
    # Aggregate operations
    # ================================================================

    def start_all(self, progress_cb: Optional[Callable] = None) -> bool:
        """Start both services in order: PostgreSQL -> backend. The backend
        that comes up holds off the host's idle sleep for as long as it
        runs — a suspended host is an offline node (_backend_up)."""
        with self._starting:
            failure = self._start_postgres(progress_cb)
            if failure is not None:
                if not self._closed:
                    self._backend_state(False, "Failed to start services", failure)
                return False
            if not self.start_backend(progress_cb):
                return False
            if progress_cb:
                progress_cb("All services running!")
            return True

    def stop_all(self) -> None:
        """Stop all services in reverse order."""
        from desktop.utils import keep_awake
        keep_awake(False)
        self.stop_backend()
        self.stop_postgres()

    def close(self) -> None:
        """Stop everything for good — the launcher is going away. A flow still
        in flight (a scan's backend restart, settings being applied, a
        restore, an update, the start sequence itself) starts services on its
        own thread, and one that got there after a plain stop_all() left a
        backend analysing the library and holding its port — or PostgreSQL —
        behind the closed window. After this every start refuses."""
        with self._lifecycle:
            self._closed = True
        self.stop_all()

    def closing(self) -> None:
        """The launcher began to quit, and stops the services once its
        goodbyes are said (close()): from now no start begins, and a backend
        that stops by itself meanwhile is no death to restart
        (_watch_backend). A session's end signals each of its processes, the
        backend among them, and the watch otherwise took the backend's own
        stop for a crash — reported, and restarted while the launcher quit.
        Not under the lifecycle lock: a PostgreSQL start holds it for up to a
        minute, and a quit calls this on the Tk thread. A start already past
        its check spawns all the same, and close() stops it."""
        self._closed = True

    def reopen(self) -> None:
        """Undo close() and closing(), for the one caller that stays after
        all: an update relaunch whose successor could not be started."""
        with self._lifecycle:
            self._closed = False

    def restart(self, progress_cb: Optional[Callable] = None) -> bool:
        """The services on the settings just saved: the backend again,
        PostgreSQL kept as it runs — and the whole start where it does not
        run at the settings' port: the port was changed, or its server could
        not start on the one before. A start under way ends first."""
        from desktop.db_init import running_port
        with self._starting:
            self.stop_backend()
            if running_port() != self.ports["postgres"]:
                return self.start_all(progress_cb)
            return self.start_backend(progress_cb)

    # ================================================================
    # Helpers
    # ================================================================

    def _stop_process(self, proc: Optional[subprocess.Popen], name: str) -> None:
        """Stop a process and what it started. The process first, given its
        own stop's time: SIGINT, which uvicorn takes in order — on Windows,
        where SIGINT is unreliable, the whole tree is terminated. Then what
        it left running, its work with no one left to read it: a decode or
        an agent's call outlived the backend and held the old wait for the
        whole tree until its kill. Every process stopped is waited for."""
        if proc is None or proc.poll() is not None:
            return

        logger.info(f"Stopping {name} (PID {proc.pid})...")

        try:
            parent = psutil.Process(proc.pid)
            try:
                children = parent.children(recursive=True)
            except (psutil.AccessDenied, OSError) as e:
                # A table psutil cannot walk (Linux's hidepid; psutil 6 says
                # it as PermissionError): the process is stopped all the
                # same, what it started left to itself
                logger.warning(f"{name}'s processes could not be listed: {e!r}")
                children = []

            if sys.platform != "win32":
                _tell(parent, "send_signal", signal.SIGINT)
            else:
                # The parent first: a live one could start again what it lost
                for p in [parent] + children:
                    _tell(p, "terminate")

            if psutil.wait_procs([parent], timeout=_STOP_SECONDS)[1]:
                logger.warning(f"{name} didn't stop in {_STOP_SECONDS} s, killing it...")
                _tell(parent, "kill")
                psutil.wait_procs([parent], timeout=_KILLED_SECONDS)

            left = [p for p in children if p.is_running()]
            if left:
                logger.warning(f"{name} left {len(left)} process(es) running, stopping them: "
                               + ", ".join(map(_named, left)))
                told = [p for p in left if _tell(p, "terminate")]
                alive = psutil.wait_procs(told, timeout=_LEFT_SECONDS)[1]
                killed = [p for p in alive if _tell(p, "kill")]
                psutil.wait_procs(killed, timeout=_KILLED_SECONDS)

            survivors = [p for p in [parent] + children if p.is_running()]
            if survivors:
                logger.error(f"{name}: still running after the kill: "
                             + ", ".join(map(_named, survivors)))
        except psutil.NoSuchProcess:
            pass
        except Exception as e:
            logger.error(f"Error stopping {name}: {e}")

        logger.info(f"{name} stopped")

    def _firewall_rules(self) -> dict:
        """The rules this node needs in Windows' firewall, by name. The
        backend's own peer surface is among the player's ports only where this
        install runs one (0 = off, the launcher's default: its sync server
        serves the peers)."""
        web = [port for port in (self.ports.get("web", 8000), self.ports.get("p2p_sync")) if port]
        media = [self.ports.get("media", 8832), self.ports.get("gena", 8833)]
        # The programs as they run: a virtual environment's python.exe starts
        # another one
        return windows_firewall.wanted(os.path.realpath(self._get_backend_python()),
                                       os.path.realpath(psutil.Process().exe()), web, media)

    def _open_firewall(self, progress_cb: Optional[Callable] = None) -> None:
        """Windows: the rules this node needs, before anything of it listens —
        a program that listens with no rule for the network is what Windows
        asks about by itself. One administrator's prompt, said in the window
        before it comes. Not by itself after a No, whichever question it
        answered: the window's button is the way back (let_devices_in)."""
        if sys.platform != "win32":
            return
        with self._firewall_step:
            try:
                needed, rules = self._firewall_rules(), windows_firewall.read()
                missing = windows_firewall.missing(rules, needed)
                if not missing:
                    return
                refused = [rule for rule in rules if rule.asked and rule.action == "Block"
                           and any(rule.of(need.program) for need in needed.values())]
                if refused or _firewall_declined().exists():
                    logger.info("Firewall rules not asked for again, they were declined: %s", ", ".join(missing))
                    return
                if progress_cb and not windows_firewall.administrator():
                    progress_cb(FIREWALL_ASKED)
                # Said only where it is so: the rules of a launcher before
                # this one may let the devices at home in as they did
                if (not self._make_firewall_rules(needed)
                        and self._player_word(windows_firewall.PRIVATE) in windows_firewall.MENDED_BY_OURS):
                    self.start_notes.append(_FIREWALL_DECLINED)
            except OSError as e:
                logger.warning("Firewall rules not added: %r", e)

    def let_devices_in(self) -> str:
        """The rules again, at a person's press: "" where they mended what
        the window says, or the person said No. A Block of somebody else's may
        stand over ours. The window hears the rules change by itself
        (home_network.watch)."""
        with self._firewall_step:
            try:
                if not self._make_firewall_rules(self._firewall_rules()):
                    return ""
                left = {network: word for network in (windows_firewall.PRIVATE, windows_firewall.PUBLIC)
                        if (word := self._player_word(network)) in windows_firewall.MENDED_BY_OURS}
                for network, word in left.items():
                    rule = windows_firewall.deciding(windows_firewall.read(), *self._player(), network)
                    logger.warning("The player is still \"%s\" on a %s network, by %s", word, network,
                                   f"the firewall's rule {rule.name!r}" if rule else "no rule")
            except OSError as e:
                logger.warning("Firewall rules not added: %r", e)
                return FIREWALL_UNCHANGED
        return FIREWALL_UNCHANGED if left else ""

    def _make_firewall_rules(self, needed: dict) -> bool:
        """The administrator's step, and what came of it, read back and kept:
        a No is an answer, and so is a Yes Windows did nothing with — asked
        again at every start, neither would end."""
        allowed = windows_firewall.make(needed)
        missing = windows_firewall.missing(windows_firewall.read(), needed) if allowed else list(needed)
        if missing:
            logger.warning("Firewall rules %s: %s", "not taken by Windows" if allowed else "declined",
                           ", ".join(missing))
            _firewall_declined().write_text("".join(name + "\n" for name in missing), encoding="utf-8")
        else:
            logger.info("Firewall rules added: %s", ", ".join(needed))
            _firewall_declined().unlink(missing_ok=True)
        return allowed

    def firewall_word(self, network: Optional[str]) -> str:
        """What the window says of the player's port on this kind of network
        (windows_firewall.player_word). A step of ours under way ends first:
        half of it, the rules out and none in yet, is no state to speak of."""
        if network is None:
            return ""
        with self._firewall_step:
            try:
                return self._player_word(network)
            except OSError as e:
                logger.warning("Windows' firewall could not be read: %r", e)
                return ""

    def _player(self) -> tuple:
        """What of the player Windows' rules go by."""
        return os.path.realpath(self._get_backend_python()), "TCP", self.ports.get("web", 8000)

    def _player_word(self, network: str) -> str:
        program, _, port = self._player()
        return windows_firewall.player_word(program, port, network)

    def _free_port(self, port: int) -> Optional[str]:
        """The web port ready for a backend, or why it is not. What an earlier
        launcher left running is stopped; anybody else's program is named and
        left alone. With one launcher a data folder (desktop/one_launcher) the
        two cannot be taken for each other."""
        strangers = self._stop_left_backends(port)
        if strangers:
            return f"Port {port} is used by another program: {', '.join(map(_named, strangers))}. {PORT_ADVICE}"
        # Not every holder can be read: another account's, on a Mac
        return port_refusal(port, "0.0.0.0")

    def _stop_left_backends(self, port: int) -> list:
        """Stop the backends whose launcher is gone, on the port or not on it
        yet, and answer the other processes that listen on it. Never fails
        the start: what the sweep cannot settle, the bind says (_free_port).

        Enumerated per process rather than through psutil.net_connections():
        that call needs root on macOS and raises AccessDenied for the WHOLE
        system table, so the orphan sweep silently did nothing there. The new
        backend then failed to bind while the stale one kept answering
        /health — a "started successfully" that ran the previous session's
        code. Per-process sockets are readable without privileges for
        processes this user owns, which the orphan always is.

        A process that cannot be read is not the orphan, whatever psutil
        says: AccessDenied for another user's — and on Linux for a zombie,
        whose /proc/<pid>/fd is root's once it has no memory — NoSuchProcess
        for one that ended (on macOS a zombie's ZombieProcess among them: it
        holds no socket), an OSError for an errno psutil passes on, and on
        macOS a RuntimeError for a live process of this user's whose
        descriptors the kernel will not list. Xcode's DTServiceHub raised it
        on every read (psutil 7.2.2, macOS 27, 2026-10-25), and every start
        failed while it ran. The Process is made inside the same guard: a
        process gone between the table and the read is not the orphan either.
        Neither pid 0 nor the launcher itself can be the orphan, and neither
        counts as a process read: a sweep that read no other says so.
        """
        try:
            pids = psutil.pids()
        except (RuntimeError, OSError) as e:
            logger.warning(f"Orphan sweep: the process table could not be read ({e!r}) — "
                           f"nothing on port {port} was checked")
            return []
        mine = (0, os.getpid(), self.backend_proc.pid if self.backend_proc else 0)
        readable = 0
        strangers = []
        for pid in pids:
            if pid in mine:
                continue
            try:
                proc = psutil.Process(pid)
                conns = proc.net_connections(kind="tcp")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except (RuntimeError, OSError) as e:
                logger.debug(f"Orphan sweep: PID {pid} not read: {e!r}")
                continue
            readable += 1
            listening = any(conn.status == psutil.CONN_LISTEN and conn.laddr.port == port for conn in conns)
            if not self._left_backend(proc, listening):
                if listening:
                    logger.error(f"Port {port} is held by PID {_named(proc)}: not a backend of this node's")
                    strangers.append(proc)
                continue
            logger.warning(f"Stopping the backend an earlier launcher left: PID {_named(proc)}")
            if not self._stop_left(proc) and listening:
                strangers.append(proc)
        if not readable:
            logger.warning(f"Orphan sweep: no process's sockets could be read — "
                           f"nothing on port {port} was checked")
        return strangers

    @staticmethod
    def _left_backend(proc: psutil.Process, listening: bool) -> bool:
        """Whether this is a backend an earlier launcher left. Its command
        line names the data folder it serves, and this process is that
        folder's one launcher: no other owns it."""
        from desktop.config_manager import get_data_dir
        argv = _argv(proc)
        if BACKEND_MODULE not in argv:
            return False
        named = argv[argv.index(BACKEND_MODULE) + 2:]
        if named:
            return _same_folder(named[0], get_data_dir())
        # Started by a release before the folder was named (2026-12): ours
        # only on our port, and once no launcher owns it
        try:
            parent = proc.parent()
        except (psutil.Error, RuntimeError, OSError):
            parent = None
        return listening and (parent is None or "desktop" not in _argv(parent))

    @staticmethod
    def _stop_left(proc: psutil.Process) -> bool:
        """The stop's whole time, as the launcher gives its own backend
        (_STOP_SECONDS), then a kill; whether it is gone."""
        try:
            proc.terminate()
            try:
                proc.wait(timeout=_STOP_SECONDS)
            except psutil.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=_KILLED_SECONDS)
        except psutil.NoSuchProcess:
            pass
        except (psutil.AccessDenied, psutil.TimeoutExpired, OSError) as e:
            # One above this process's integrity level; one that outlives its
            # kill; an errno psutil passes on as it is (Windows'
            # TerminateProcess, its wait)
            logger.warning(f"Orphan PID {proc.pid} not stopped: {e!r}")
            return False
        return True

    def backend_env(self, tool_dirs: Optional[list] = None) -> dict:
        """Environment for a process on the backend interpreter — the backend
        itself and the one-off commands the launcher runs beside it
        (`python -m backup`, desktop/backup_task.py): the generated
        backend.env (DSN, identity dir, BACKUP_DIR, PG_BIN, …) over the
        launcher's own environment, PYTHONPATH for the backend's flat
        imports plus `desktop.*` (mb_discovery pulls desktop.mb_slice_client;
        db_migrate pulls desktop.db_init — like /app under Docker; the
        embedded Windows interpreter ignores PYTHONPATH and takes the same
        two paths from python_env.ensure_project_pth's .pth instead), UTF-8
        stdout (backend.log is read as UTF-8; a Windows console code page
        turned every em dash into U+FFFD in support bundles), and the media
        tool dirs on PATH."""
        from desktop.config_manager import backend_env_path, load_env_file
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self._backend_dir), str(self._project_root)])
        env["PYTHONUTF8"] = "1"
        if tool_dirs:
            env["PATH"] = os.pathsep.join(list(tool_dirs) + [env.get("PATH", "")])
        env.update(load_env_file(backend_env_path()))
        # CUDA caching-allocator: expandable segments curb the VRAM
        # fragmentation that otherwise balloons reserved memory over a
        # long-lived backend (measured −71% frag gap). setdefault so an
        # explicit .env / shell override still wins.
        env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        if sys.platform == "win32":
            # numpy's OpenBLAS and scipy's each commit 32 MB a thread at their
            # import, touched or not, a thread a core up to 24: on 32 cores
            # the backend's imports commit 1.7 GB, 0.45 with four
            # (CRASH-BGE-1, measured 2026-12-22). What uses them loses
            # little: librosa's features take as long on one thread, artist
            # kin's votes over 35 000 tracks 12.7 s for 7.5, in the
            # background. Linux promises nothing ahead (57 MB resident either
            # way), a Mac's wheels use Accelerate
            from desktop.machine_tier import usable_cores
            env.setdefault("OPENBLAS_NUM_THREADS", str(min(4, usable_cores())))
        return env
