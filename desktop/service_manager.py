"""
Service lifecycle manager for Sautium desktop launcher.

Manages three processes:
1. PostgreSQL (pg_ctl)
2. FastAPI backend (uvicorn)
3. Playback tracker (optional, if HQPlayer enabled)
"""

import logging
import os
import platform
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

from desktop.node_stop import STOP_CEILING_S

logger = logging.getLogger(__name__)

# A backend that survived this long crashed on its own trouble, not a boot
# loop — the restart budget resets.
# What the backend's runtime installs, in one pip resolution: the node's
# packages and the model stack (an image built with MODELS=0 reads the first
# alone; here the second's own markers leave out what a platform has no wheel of)
BACKEND_REQUIREMENTS = ("requirements.txt", "requirements-ml.txt")

_STABLE_UPTIME_SECONDS = 300
_MAX_CRASH_RESTARTS = 3
# The backend announces itself bound (desktop/backend_serve.py). The window
# hears "down" after this patience, but the wait goes on (_await_ready).
_READY_PATIENCE_SECONDS = 120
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
        self._backend_stopping = False
        self._backend_started_at = 0.0
        self._crash_restarts = 0
        # close() is final: a start either spawned under this lock before
        # close() took it — and close() stops it — or finds _closed set.
        self._lifecycle = threading.Lock()
        self._closed = False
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
        return self.config.get("ports", {"postgres": 5432, "web": 8000, "tracker": 8765})

    # ================================================================
    # PostgreSQL
    # ================================================================

    def start_postgres(self, progress_cb: Optional[Callable] = None) -> bool:
        """Start PostgreSQL and run migrations."""
        return self._start_postgres(progress_cb) is None

    def _start_postgres(self, progress_cb: Optional[Callable]) -> Optional[str]:
        """None once PostgreSQL is up and migrated, otherwise why not."""
        from desktop.db_init import (
            start_postgres, is_postgres_running, run_migrations,
            get_pg_bin_dir, download_portable_postgres, initialize_cluster,
            create_database, wait_until_accepting,
        )

        port = self.ports.get("postgres", 5432)
        password = self.config.get("postgres_password", "changeme")

        # Ensure the correct PostgreSQL major (idempotent; upgrades a stale major
        # in place). Bare-metal Linux is expected to provide PostgreSQL itself.
        if sys.platform in ("win32", "darwin"):
            if not download_portable_postgres(progress_cb):
                return "PostgreSQL could not be installed"
        else:
            try:
                get_pg_bin_dir()
            except FileNotFoundError:
                logger.error("PostgreSQL not found. Install it manually.")
                return "PostgreSQL is not installed"

        # Initialize cluster if needed
        initialize_cluster(password, progress_cb=progress_cb)

        with self._lifecycle:
            if self._closed:
                logger.info("PostgreSQL not started: the launcher is quitting")
                return "The launcher is quitting"
            running = is_postgres_running()
            if running:
                logger.info("PostgreSQL already running")
            else:
                if progress_cb:
                    progress_cb("Starting PostgreSQL...")
                if not start_postgres(port=port):
                    return "PostgreSQL did not start"
        # Running is not yet taking connections: a server that crashed answers
        # "not yet" (57P03) while it recovers. The wait a start has, before
        # create_database connects; it spawns nothing, so close() need not
        # wait for it.
        if running and not wait_until_accepting(port):
            logger.error("PostgreSQL is running but does not accept connections")
            return "PostgreSQL does not accept connections"

        # Create database/role if needed (first run)
        if progress_cb:
            progress_cb("Checking database...")
        try:
            create_database(password, port=port, progress_cb=progress_cb)
        except Exception as e:
            logger.error(f"create_database: {e}")
            return f"The database could not be set up: {str(e)[:200]}"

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
        """Ensure embedded Python 3.12 is available (Windows only)."""
        if sys.platform != "win32":
            return True

        from desktop.python_env import is_python_ready, download_embedded_python
        if is_python_ready():
            return True

        return download_embedded_python(progress_cb)

    def _ensure_backend_deps(self, progress_cb: Optional[Callable] = None) -> Optional[str]:
        """Install backend dependencies if missing or out-of-date: None when
        they are in place, otherwise why not.

        Skip-fast condition: a marker inside the interpreter's own
        site-packages (_deps_marker) holds the SHA-256 of the requirements
        files (the node's packages and the model stack, requirements-ml.txt)
        from the last successful install into it. If it matches the current
        files, the environment is up to date and we return immediately.
        Any change to either (added/removed/version-bumped package)
        invalidates the marker and forces one `pip install -r` of both,
        which top-ups whatever is missing.
        """
        # Ensure embedded Python 3.12 is available
        if not self._ensure_backend_python(progress_cb):
            return "No Python for the backend"
        # Installs provisioned before the .pth existed get it here, every
        # start — cheap, and the backend's `desktop.*` imports depend on it.
        from desktop.python_env import ensure_project_pth
        ensure_project_pth()

        python = self._get_backend_python()
        logger.info(f"Backend Python for deps: {python}")

        req_files = [self._backend_dir / name for name in BACKEND_REQUIREMENTS]
        for req_file in req_files:
            if not req_file.exists():
                logger.error(f"{req_file.name} not found: {req_file}")
                return f"backend/{req_file.name} is missing"

        import hashlib
        from desktop.config_manager import get_data_dir
        req_hash = hashlib.sha256(b"".join(f.read_bytes() for f in req_files)).hexdigest()
        marker = self._deps_marker(python)
        if marker is None:
            return f"The backend's Python does not start: {python}"
        if marker.exists() and marker.read_text().strip() == req_hash:
            logger.info("Backend dependencies already up to date")
            return None

        _cflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        is_macos = sys.platform == "darwin"

        # Install PyTorch only if absent or built for the wrong accelerator —
        # once a correct build is in the venv, we leave it alone (re-installing
        # on every requirements.txt edit would cost minutes and re-download
        # multi-GB wheels for no reason).
        #
        # Versions are pinned to the same trio as backend/requirements-ml.txt
        # (torch._dynamo is sensitive to the torch×stdlib pair — see the
        # comment there). The CUDA index must carry those exact versions:
        # cu124 stopped at torch 2.6, which used to make a fresh install grab
        # 2.6+cu124 and then let requirements.txt replace it with the CPU-only
        # 2.12.0 wheel from PyPI — silently killing GPU on new nodes. cu126
        # has the full trio and needs only driver R525+.
        _TORCH_PINS = ["torch==2.12.0", "torchvision==0.27.0", "torchaudio==2.11.0"]
        _CUDA_INDEX = "https://download.pytorch.org/whl/cu126"
        _CPU_INDEX = "https://download.pytorch.org/whl/cpu"

        from desktop.utils import detect_gpu
        has_nvidia = (not is_macos) and shutil.which("nvidia-smi") is not None \
            and detect_gpu()[0]

        # PyTorch publishes no macOS x86_64 wheel past 2.2.2, so an Intel Mac
        # cannot have the pinned trio at all. Such a machine has neither CUDA
        # nor MPS, which makes it `lite` in hardware_profile, and without the
        # ML stack it does no local analysis, no pre-warm, no translation —
        # so the backend runs without it. requirements-ml.txt
        # carries the matching environment marker; skipping here keeps the
        # launcher from reporting a failure for a package it must not install.
        no_ml_wheels = is_macos and platform.machine() == "x86_64"
        if no_ml_wheels:
            logger.info(
                "Intel macOS — no PyTorch wheels past 2.2.2; running as a "
                "torch-less lite node (analysis arrives via P2P)"
            )
            if progress_cb:
                progress_cb("CPU-only Mac — skipping PyTorch (lite node)")

        # A CPU-only build on an NVIDIA machine is the wrong-build failure a
        # plain `import torch` check can't see — torch.version.cuda is a build
        # property (None on +cpu wheels), so it detects it deterministically.
        torch_check = subprocess.run(
            [python, "-c", "import torch; print(torch.version.cuda or 'cpu')"],
            capture_output=True, text=True, timeout=30,
            creationflags=_cflags,
        )
        torch_missing = torch_check.returncode != 0
        torch_wrong_build = (
            not torch_missing and has_nvidia
            and torch_check.stdout.strip() == "cpu"
        )
        if (torch_missing or torch_wrong_build) and not no_ml_wheels:
            if progress_cb:
                progress_cb("Installing PyTorch (first run, may take a few minutes)...")
            logger.info(
                "PyTorch %s, installing...",
                "not found" if torch_missing else "is a CPU build on a CUDA machine",
            )

            torch_cmd = [python, "-m", "pip", "install", *_TORCH_PINS, "--quiet"]
            if not is_macos:
                index = _CUDA_INDEX if has_nvidia else _CPU_INDEX
                torch_cmd += ["--index-url", index]

            torch_kwargs = {"capture_output": True, "text": True, "timeout": 3600, "env": os.environ.copy()}
            if sys.platform == "win32":
                torch_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            torch_result = subprocess.run(torch_cmd, **torch_kwargs)
            if torch_result.returncode != 0:
                logger.warning(f"PyTorch install failed: {torch_result.stderr[:200]}")
                if progress_cb:
                    progress_cb("PyTorch install failed, continuing anyway...")

            if is_macos:
                verify_code = (
                    "import torch; mps = torch.backends.mps.is_available() if hasattr(torch.backends, 'mps') else False; "
                    "print(f'torch {torch.__version__}, MPS: {mps}')"
                )
            else:
                verify_code = (
                    "import torch; print(f'torch {torch.__version__}, CUDA: {torch.cuda.is_available()}',"
                    "f'GPU: {torch.cuda.get_device_name(0)}' if torch.cuda.is_available() else '')"
                )
            verify_kwargs = {"capture_output": True, "text": True, "timeout": 30}
            if sys.platform == "win32":
                verify_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            verify = subprocess.run([python, "-c", verify_code], **verify_kwargs)
            torch_info = verify.stdout.strip() if verify.returncode == 0 else "torch not available"
            logger.info(f"PyTorch status: {torch_info}")
            if progress_cb:
                progress_cb(f"PyTorch: {torch_info}")

        if progress_cb:
            progress_cb("Installing/updating backend dependencies...")
        logger.info("Installing backend dependencies from %s", " and ".join(BACKEND_REQUIREMENTS))

        cmd = [
            python, "-m", "pip", "install",
            *(arg for req_file in req_files for arg in ("-r", str(req_file))),
            "--quiet",
        ]
        # On Windows, force binary-only to avoid build issues
        if sys.platform == "win32":
            cmd.insert(-1, "--only-binary=:all:")

        # Add pgsql/bin to PATH so pg_config is found for psycopg2
        # Force English locale to avoid encoding issues with pg_config
        env = os.environ.copy()
        sep = os.pathsep
        pg_bin = self._project_root / "pgsql" / "bin"
        if pg_bin.exists():
            env["PATH"] = f"{pg_bin}{sep}{env.get('PATH', '')}"
        # On macOS, also add Homebrew pg_config to PATH
        if is_macos:
            from desktop.db_init import _get_homebrew_pg_bin
            brew_pg = _get_homebrew_pg_bin()
            if brew_pg:
                env["PATH"] = f"{brew_pg}{sep}{env.get('PATH', '')}"
        env["LANG"] = "C"
        env["LC_ALL"] = "C"
        env["PGCLIENTENCODING"] = "UTF8"

        # An hour, not ten minutes: this is a ~1.3 GB one-time download and the
        # cap has to clear a slow home link, not a fast office one. A timeout
        # here fails the whole install and leaves a node with no backend.
        kwargs = {"capture_output": True, "text": True, "timeout": 3600, "env": env}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        result = subprocess.run(cmd, **kwargs)
        if result.returncode != 0:
            logger.error(f"pip install failed: {result.stderr}")
            # pip's last line names what failed ("No matching distribution
            # found for …"); it rides into the window and the report.
            last = (result.stderr.strip().splitlines() or ["pip failed"])[-1]
            return f"The backend's packages did not install: {last[:200]}"

        marker.write_text(req_hash)
        # Before the marker moved into the interpreter, it sat in the data
        # root under a key of the interpreter's path
        for stale in get_data_dir().glob(".backend_deps_*"):
            stale.unlink(missing_ok=True)
        logger.info("Backend dependencies installed")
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
            logger.info("Backend already running")
            return None

        # Auto-install dependencies if missing
        failure = self._ensure_backend_deps(progress_cb)
        if failure is not None:
            return failure

        if progress_cb:
            progress_cb("Starting backend server...")

        port = self.ports.get("web", 8000)

        # Kill orphan backend from a previous launcher session
        self._kill_orphan_on_port(port)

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
        from desktop.config_manager import (generate_env_file, generate_mcp_config,
                                            get_data_dir)
        env_path = get_data_dir() / "backend.env"
        stale = self._backend_dir / ".env"
        if stale.exists():
            try:
                stale.unlink()
                logger.info("Removed shared backend/.env — the container read it too")
            except OSError as e:
                logger.warning("Could not remove stale backend/.env: %s", e)
        generate_env_file(self.config, env_path)
        generate_mcp_config(self.config, self._backend_dir / "mcp-windows.json")

        # Ensure the media binaries (ffmpeg/fpcalc/flac/deno) resolve for the
        # backend even when the launcher was started as a GUI .app (minimal
        # PATH without Homebrew/bundled bins). The audio pipeline shells out
        # to them (audio_analysis, provenance, streaming).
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
        cmd = [backend_python, "-m", "desktop.backend_serve", str(port)]

        # The backend's own peer surface (p2p_app.py), when this install runs
        # one, mints its pinned TLS cert itself — point it at the data dir, or
        # it would look for the container path.
        from desktop.config_manager import get_data_dir
        env["SAUTIUM_TLS_DIR"] = str(get_data_dir() / "tls")

        # Ensure Windows Firewall allows LAN access
        self._ensure_firewall_rule(port)
        # Media surfaces (DLNA renderers fetch audio / send GENA events):
        # profile=any, or renderers on a "Public"-classified Wi-Fi can
        # control playback but never pull the bytes.
        self._ensure_firewall_rule(
            f"{self.ports.get('media', 8832)},{self.ports.get('gena', 8833)}",
            profile="any")
        # Backend peer surface, only if this install runs one (0 = off, the
        # launcher default — its own sync server serves peers instead and
        # opens its own rule).
        if self.ports.get("p2p_sync"):
            self._ensure_firewall_rule(self.ports["p2p_sync"])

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
        return self._await_ready(self.backend_proc, listener, token)

    def _await_ready(self, proc: subprocess.Popen, listener, token: str) -> Optional[str]:
        """None once the backend is up, otherwise why not. Two events end the
        wait, no /health poll: the announcement that carries this start's
        token, sent once uvicorn is bound (desktop/backend_serve.py), or the
        process ending first (_signal_exit). After _READY_PATIENCE_SECONDS the
        caller is told it is down, but the wait goes on behind it — a backend
        that answers late (a data migration, a slow first seed) is reported up
        the moment it does."""
        wake_r, wake_w = socket.socketpair()
        threading.Thread(target=self._signal_exit, args=(proc, wake_w),
                         daemon=True, name="backend-exit").start()
        verdict = self._next_verdict(listener, wake_r, token, _READY_PATIENCE_SECONDS)
        if verdict is None:
            logger.error(f"Backend did not become ready within {_READY_PATIENCE_SECONDS}s "
                         f"— still waiting for it. Log: {self._read_backend_log_tail()}")
            threading.Thread(target=self._late_ready, args=(proc, listener, wake_r, token),
                             daemon=True, name="backend-late-ready").start()
            return f"No answer from the backend for {_READY_PATIENCE_SECONDS // 60} minutes"
        listener.close()
        wake_r.close()
        if verdict == "exited":
            logger.error(f"Backend exited early: {self._read_backend_log_tail()}")
            return "The backend stopped while starting"
        if verdict == "lost":
            self._stop_unheard(proc)
            return "The database connection broke while the backend started"
        self._backend_up(proc)
        return None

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

    def _late_ready(self, proc: subprocess.Popen, listener, wake_r: socket.socket,
                    token: str) -> None:
        """The rest of _await_ready's wait, after its caller stopped waiting."""
        try:
            verdict = self._next_verdict(listener, wake_r, token, None)
        finally:
            listener.close()
            wake_r.close()
        if verdict == "ready":
            logger.info("Backend answered after its start window")
            self._backend_up(proc)
        elif verdict == "lost":
            self._stop_unheard(proc)
        else:
            logger.info("The backend that missed its start window did not come up")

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
    # Playback Tracker
    # ================================================================

    def start_tracker(self, progress_cb: Optional[Callable] = None) -> bool:
        """No-op. Play tracking (listening_history + local_play_stats + Last.fm
        scrobbling) now runs inside the backend's own status poller
        (backend/routers/player.py), source-agnostic over owned and streamed
        phantom tracks — there is no separate tracker process anymore. Kept as a
        lifecycle hook so the launcher/updater start sequence is unchanged."""
        return True

    def stop_tracker(self) -> None:
        """No-op — tracking lives in the backend process (see start_tracker)."""

    # ================================================================
    # Aggregate operations
    # ================================================================

    def start_all(self, progress_cb: Optional[Callable] = None) -> bool:
        """Start all services in order: PostgreSQL -> backend -> tracker. The
        backend that comes up holds off the host's idle sleep for as long as
        it runs — a suspended host is an offline node (_backend_up)."""
        failure = self._start_postgres(progress_cb)
        if failure is not None:
            if not self._closed:
                self._backend_state(False, "Failed to start services", failure)
            return False
        if not self.start_backend(progress_cb):
            return False
        if not self.start_tracker(progress_cb):
            return False
        if progress_cb:
            progress_cb("All services running!")
        return True

    def stop_all(self) -> None:
        """Stop all services in reverse order."""
        from desktop.utils import keep_awake
        keep_awake(False)
        self.stop_tracker()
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

    def restart_backend_and_tracker(self, progress_cb: Optional[Callable] = None) -> bool:
        """Restart backend and tracker (keep PostgreSQL running)."""
        self.stop_tracker()
        self.stop_backend()
        if not self.start_backend(progress_cb):
            return False
        if not self.start_tracker(progress_cb):
            return False
        return True

    def get_status(self) -> dict:
        """Get status of all services."""
        from desktop.db_init import is_postgres_running

        backend_up = self.backend_proc is not None and self.backend_proc.poll() is None
        return {
            "postgres": is_postgres_running(),
            "backend": backend_up,
            # Tracking is part of the backend poller now — it's up iff backend is.
            "tracker": backend_up,
        }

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

    @staticmethod
    def _prune_stale_p2p_rules(current_port: int) -> None:
        """Delete firewall rules left behind by earlier P2P ports.

        The P2P port is drawn once per install and kept, so a normal user
        accumulates one rule. Reinstalling — or wiping the config, which is
        how a test node is rebuilt — draws a new one and leaves the old rule
        behind forever. Sixty-five had piled up on the development machine:
        sixty-four open inbound ports with nothing listening on them, waiting
        for some unrelated program to bind one and find itself exposed to the
        LAN.

        Only the 20000-29999 range is swept, which is exactly where the random
        draw lands. The fixed-port rules (web UI, media, GENA, peer surface)
        are named the same way and must survive."""
        if sys.platform != "win32":
            return
        import re
        try:
            out = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", "name=all"],
                capture_output=True, text=True, errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            stale = sorted({
                m.group(1) for m in re.finditer(r"Sautium \(TCP (2\d{4})\)", out.stdout)
                if m.group(1) != str(current_port)
            })
            if not stale:
                return
            batch = " & ".join(
                f'netsh advfirewall firewall delete rule name="Sautium (TCP {p})"'
                for p in stale)
            done = subprocess.run(["cmd", "/c", batch], capture_output=True,
                                  text=True, errors="replace",
                                  creationflags=subprocess.CREATE_NO_WINDOW)
            if done.returncode == 0:
                logger.info("Removed %d stale P2P firewall rule(s)", len(stale))
                return
            # One elevation for the whole batch — a prompt per rule would be
            # sixty-five prompts, which is the same as not offering it.
            import ctypes
            ret = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "cmd", f'/c "{batch}"', None, 0)
            if ret > 32:
                logger.info("Removed %d stale P2P firewall rule(s) (elevated)",
                            len(stale))
            else:
                logger.warning("Firewall cleanup declined — %d stale rule(s) "
                               "remain", len(stale))
        except Exception as e:
            logger.debug(f"Firewall cleanup skipped: {e}")

    @staticmethod
    def _ensure_firewall_rule(port, protocol: str = "TCP",
                              profile: str = "private") -> None:
        """Add Windows Firewall rule, with UAC elevation if needed.

        `port` is an int or a netsh port list ("8832,8833"). Media-surface
        rules need profile="any": Windows misclassifies networks as Public
        often enough that a private-locked rule silently breaks renderer
        fetches (the 2026-07-12 DLNA lesson).

        Skips silently if the rule already exists.  Tries without elevation
        first; on failure requests admin via ShellExecuteW (one-time UAC
        prompt per missing rule).
        """
        if sys.platform != "win32":
            return

        rule_name = f"Sautium ({protocol} {port})"
        try:
            check = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule",
                 f"name={rule_name}"],
                capture_output=True, text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if check.returncode == 0 and rule_name in check.stdout:
                return  # rule already exists

            # Try without elevation (works if already admin)
            add = subprocess.run(
                ["netsh", "advfirewall", "firewall", "add", "rule",
                 f"name={rule_name}",
                 "dir=in", "action=allow", f"protocol={protocol}",
                 f"localport={port}", f"profile={profile}"],
                capture_output=True, text=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if add.returncode == 0:
                logger.info(f"Firewall rule created: {rule_name}")
                return

            # Elevate via UAC
            import ctypes
            args = (
                f'advfirewall firewall add rule name="{rule_name}" '
                f"dir=in action=allow protocol={protocol} "
                f"localport={port} profile={profile}"
            )
            ret = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "netsh", args, None, 0,
            )
            if ret > 32:
                logger.info(f"Firewall rule created (elevated): {rule_name}")
            else:
                logger.warning(
                    f"Firewall elevation declined: {rule_name}"
                )
        except Exception as e:
            logger.debug(f"Could not create firewall rule: {e}")

    @staticmethod
    def _kill_orphan_on_port(port: int) -> None:
        """Kill any process listening on the given port (orphan from previous
        session). Never fails the start: what the sweep cannot settle, the
        backend's own bind says ("stopped while starting", its log tail).

        Enumerated per process rather than through psutil.net_connections():
        that call needs root on macOS and raises AccessDenied for the WHOLE
        system table, so the orphan sweep silently did nothing there. The new
        backend then failed to bind while the stale one kept answering
        /health — a "started successfully" that ran the previous session's
        code. Per-process sockets are readable without privileges for
        processes this user owns, which the orphan always is.

        A process whose sockets cannot be read is not the orphan, whatever
        psutil says: AccessDenied for another user's — and on Linux for a
        zombie, whose /proc/<pid>/fd is root's once it has no memory —
        NoSuchProcess for one that ended (on macOS a zombie's ZombieProcess
        among them: it holds no socket), an OSError for an errno psutil
        passes on, and on macOS a RuntimeError for a live process of this
        user's whose descriptors the kernel will not list. Xcode's
        DTServiceHub raised it on every read (psutil 7.2.2, macOS 27,
        2026-10-25), and every start failed while it ran. The Process is
        made inside the same guard: a process gone between the table and the
        read is not the orphan either. Neither pid 0 nor the launcher itself
        can be the orphan, and neither counts as a process read: a sweep that
        read no other says so. An orphan backend is given the stop's whole
        time, as the launcher's own stop gives it (_STOP_SECONDS).
        """
        try:
            pids = psutil.pids()
        except (RuntimeError, OSError) as e:
            logger.warning(f"Orphan sweep: the process table could not be read ({e!r}) — "
                           f"nothing on port {port} was checked")
            return
        own = os.getpid()
        readable = 0
        for pid in pids:
            if pid in (0, own):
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
            if not any(conn.status == psutil.CONN_LISTEN and conn.laddr.port == port
                       for conn in conns):
                continue
            logger.warning(f"Killing orphan process on port {port}: PID {_named(proc)}")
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
                # Another user's process, which Windows lists with the rest
                # (its sockets come from the system's table, not the
                # process); one that outlives its kill; an errno psutil
                # passes on as it is (Windows' TerminateProcess, its wait)
                logger.warning(f"Orphan PID {pid} on port {port} not stopped: {e!r}")
        if not readable:
            logger.warning(f"Orphan sweep: no process's sockets could be read — "
                           f"nothing on port {port} was checked")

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
        from desktop.config_manager import get_data_dir, load_env_file
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self._backend_dir), str(self._project_root)])
        env["PYTHONUTF8"] = "1"
        if tool_dirs:
            env["PATH"] = os.pathsep.join(list(tool_dirs) + [env.get("PATH", "")])
        env.update(load_env_file(get_data_dir() / "backend.env"))
        # CUDA caching-allocator: expandable segments curb the VRAM
        # fragmentation that otherwise balloons reserved memory over a
        # long-lived backend (measured −71% frag gap). setdefault so an
        # explicit .env / shell override still wins.
        env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        return env
