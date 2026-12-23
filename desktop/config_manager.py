"""
Configuration manager for Sautium desktop launcher.

Reads/writes config from %APPDATA%/Sautium/config.json.
Generates .env file for the backend process.
"""

import json
import logging
import os
import random
import secrets
import sys
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Loopback targets are named by ADDRESS, never "localhost". Windows resolves
# the name to ::1 first, and every listener this install runs is IPv4-only
# (the bundled PostgreSQL on 127.0.0.1, uvicorn on 0.0.0.0, the media proxy),
# so a fresh connection first waits out a refused IPv6 attempt — measured
# 2.05 s per connect against 15 ms by address (2026-09-17). The DB pool paid
# it on every request above its idle count, the auth middleware on the
# event loop, the MCP servers on every backend call.
LOOPBACK = "127.0.0.1"

# Default config schema version
CONFIG_VERSION = 1

DEFAULT_CONFIG = {
    "version": CONFIG_VERSION,
    "music_path": "",
    # What the wizard read of the machine for the node's birth
    # (machine_tier.launcher_preset): "models_off", or "" for none
    "birth_preset": "",
    "provider": "none",
    "api_keys": {
        "anthropic": None,
        "openai": None,
    },
    "openai_compat": {
        "base_url": None,
        "api_key": None,
        "model": None,
        "name": None,
    },
    "hqplayer": {
        # Nothing here chooses an output: the HQPlayer a node drives is the
        # person's pick in the Output picker, saved in the database. Setup
        # used to ask with the box pre-ticked, and an install from then
        # (`enabled` true, no pick) had that saved as its pick once
        # (backend/db_migrate.py hqp_choice_v1, 2026-11-22); since then these
        # three reach the backend's environment and are dialled by nothing.
        "enabled": False,
        "host": LOOPBACK,
        "port": 4321,
    },
    "ports": {
        "postgres": 15432,
        "web": 18000,
        "tracker": 18765,
        # Plain-http media surfaces, offset from the Docker node's 8830/8831
        # (held by its netsh portproxy even while the container is down) so
        # a launcher test node can drive DLNA on the same host.
        "media": 8832,
        "gena": 8833,
        # Peer surface of the BACKEND (backend/p2p_app.py) — off in launcher
        # mode. A launcher already serves the peer protocol from its own
        # aiohttp sync server on p2p.listen_port, which is randomised per
        # install precisely so several Sautium instances can share a network;
        # a second surface on a fixed port would both duplicate it and
        # reintroduce that collision. Docker has no launcher, which is the
        # only reason the backend grew this surface at all.
        "p2p_sync": 0,
    },
    "claude_code_available": False,
    "first_run_complete": False,
    "postgres_password": None,  # auto-generated on first run
    "p2p": {
        "node_name": None,
        "listen_port": None,  # auto-generated on first run (random port)
        "spare_port": None,   # drawn by a start the machine refuses listen_port (settled_port)
        # Localhost ports probed for a Docker node on this host — its peer
        # surface only. 8800 must never appear here: it serves the Web UI,
        # whose page carries the API secret, and a probed port becomes a
        # peer address we hand out in LAN beacons and dial for chat. It
        # answers /health with type "sautium-peer" (one health route for
        # both apps), so nothing downstream would catch the mistake.
        "docker_ports": [8801],
        "manual_peers": [],
        "chat_enabled": True,
    },
    "sync": {},
    "mb_slice": {
        "serve": True,   # answer /api/mb/slice (effective only with a full local dump)
        "fetch": True,   # request slices from dump peers when we have no dump
        "auto_interval_min": 360,
    },
    # ListenBrainz listening statistics — a second, independent slice family
    # (desktop/p2p/lb_slice_cycle.py); the same knobs, its own ledgers.
    "lb_slice": {
        "serve": True,   # re-serve held slices; mint them only with a full local dump
        "fetch": True,   # request slices for owned/engaged artists when we have no dump
        "auto_interval_min": 360,
    },
}


def get_config_dir() -> Path:
    """Get the config directory path (%APPDATA%/Sautium on Windows)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    config_dir = base / "Sautium"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir


def get_config_path() -> Path:
    """Get the config file path."""
    return get_config_dir() / "config.json"


def get_data_dir() -> Path:
    """Get the data directory (for PostgreSQL data, cache, etc.)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    data_dir = base / "Sautium"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def local_db_dsn(config: dict) -> str:
    """DSN of the launcher's bundled PostgreSQL."""
    ports = config.get("ports", {})
    password = config.get("postgres_password", "changeme")
    return f"postgresql://sautium:{password}@{LOOPBACK}:{ports.get('postgres', 15432)}/sautium"


def load_config() -> dict:
    """Load config from disk, merging with defaults for any missing keys."""
    config_path = get_config_path()

    if config_path.exists():
        try:
            # utf-8-sig: a config written by a Windows tool may carry a BOM,
            # and the failure path below replaces the file with the defaults.
            with open(config_path, "r", encoding="utf-8-sig") as f:
                saved = json.load(f)
            config = _deep_merge(DEFAULT_CONFIG.copy(), saved)
        except (json.JSONDecodeError, OSError) as e:
            logger.error(f"Failed to load config: {e}")
            config = DEFAULT_CONFIG.copy()
    else:
        config = DEFAULT_CONFIG.copy()

    # Auto-generate postgres password if not set
    changed = False
    if not config.get("postgres_password"):
        config["postgres_password"] = secrets.token_urlsafe(16)
        changed = True

    # Auto-generate random P2P listen port (unique per instance)
    # Range 20000-29999 avoids common service ports
    p2p = config.get("p2p", {})
    if not p2p.get("listen_port"):
        p2p["listen_port"] = random.randint(20000, 29999)
        config["p2p"] = p2p
        changed = True
        logger.info(f"Generated random P2P port: {p2p['listen_port']}")

    # Migrate configs written before the peer-port split: 8800 is the Web
    # UI, never a peer address (see docker_ports in DEFAULT_CONFIG).
    docker_ports = p2p.get("docker_ports") or []
    if 8800 in docker_ports:
        p2p["docker_ports"] = [p for p in docker_ports if p != 8800]
        config["p2p"] = p2p
        changed = True
        logger.info("Dropped 8800 from p2p.docker_ports (Web UI port)")

    # The setup's Last.fm request and the name its dialog kept, until
    # 2026-12-22: the account is connected in Profile alone and kept in the
    # database, and nothing reads these.
    if config.pop("lastfm", None) is not None:
        changed = True
        logger.info("Dropped the lastfm section (Last.fm is connected in Profile)")

    if changed:
        save_config(config)

    return config


def save_config(config: dict) -> None:
    """Save config to disk."""
    config_path = get_config_path()
    try:
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        logger.info(f"Config saved to {config_path}")
    except OSError as e:
        logger.error(f"Failed to save config: {e}")
        raise


def update_config(updates: dict) -> dict:
    """Load config, apply updates, save, and return the updated config."""
    config = load_config()
    config = _deep_merge(config, updates)
    save_config(config)
    return config


def load_env_file(path: Path) -> dict:
    """KEY=VALUE lines of a generated env file (comments and blanks skipped)
    — what service_manager hands the backend process, and what a hand-run
    CLI under the launcher applies to itself (bootstrap_launcher_env)."""
    out: dict = {}
    if not path.exists():
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


def bootstrap_launcher_env(command: str) -> None:
    """A hand-run `python -m <command>` of the node's (backend/backup.py,
    backend/withhold.py) on the backend's interpreter: the launcher's
    generated environment (<data_dir>/backend.env: the DSN, the identity
    dir, BACKUP_DIR, PG_BIN), applied before `config` builds its Settings.
    Values already in the environment win: a child of the launcher or of the
    backend carries them all, and an explicit override stays. In a container
    compose has set the environment and there is no such file. Anywhere else
    the file must be there: without it `config`'s defaults name
    localhost:5432, which is a Docker node's database on a host that runs one
    beside the launcher, and the command would act on that node's database
    and say it had acted on this one (B-432)."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return
    path = get_data_dir() / "backend.env"
    if not path.exists():
        raise SystemExit(f"No launcher node here: {path} is missing. On a Docker node run "
                         f"`docker exec sautium-backend python -m {command} …`.")
    for key, value in load_env_file(path).items():
        os.environ.setdefault(key, value)


def _pg_bin_dir() -> str:
    from desktop.db_init import get_pg_bin_dir
    try:
        return str(get_pg_bin_dir())
    except FileNotFoundError:
        return ""


def generate_env_file(config: dict, env_path: Path) -> None:
    """
    Generate a .env file for the backend based on current config.

    Key differences from Docker:
    - POSTGRES_HOST = 127.0.0.1 (not 'postgres'; LOOPBACK, never a name)
    - MUSIC_LIBRARY_PATH = native Windows path (not '/music')
    - HQPLAYER_HOST = 127.0.0.1 (not 'host.docker.internal'; LOOPBACK, never a name)
    - FPCALC = the release's pinned fpcalc (the image's own is on its PATH)
    """
    from desktop.db_init import pinned_fpcalc
    hqp = config.get("hqplayer", {})
    ports = config.get("ports", {})
    api_keys = config.get("api_keys", {})
    compat = config.get("openai_compat", {})

    # Resolve P2P identity directory
    identity_dir = get_config_dir() / "node_identity"

    lines = [
        "# Auto-generated by Sautium Launcher",
        "# Do not edit manually — changes will be overwritten",
        "",
        "# Database",
        f"POSTGRES_HOST={LOOPBACK}",
        f"POSTGRES_PORT={ports.get('postgres', 5432)}",
        f"POSTGRES_DB=sautium",
        f"POSTGRES_USER=sautium",
        f"POSTGRES_PASSWORD={config.get('postgres_password', 'changeme')}",
        "",
        "# Music Library",
        f"MUSIC_LIBRARY_PATH={config.get('music_path', '')}",
        "",
        "# HQPlayer",
        f"HQPLAYER_HOST={hqp.get('host', LOOPBACK)}",
        f"HQPLAYER_PORT={hqp.get('port', 4321)}",
        f"HQPLAYER_ENABLED={'true' if hqp.get('enabled') else 'false'}",
        "",
        "# AI Providers — the wizard's pick and keys. The backend copies them",
        "# into user_settings at its FIRST boot only; the Web UI's choice",
        "# rules afterwards, whatever this file says.",
        f"DEFAULT_PROVIDER={config['provider']}",
        f"ANTHROPIC_API_KEY={api_keys.get('anthropic') or ''}",
        f"OPENAI_API_KEY={api_keys.get('openai') or ''}",
        "",
        "# The switches the node is born with, read once, at the database's first",
        "# migration (db_migrate): a node that lives keeps its owner's",
        f"SAUTIUM_BIRTH_PRESET={config['birth_preset']}",
        "",
        "# OpenAI-compatible endpoint",
        f"OPENAI_COMPAT_BASE_URL={compat.get('base_url') or ''}",
        f"OPENAI_COMPAT_API_KEY={compat.get('api_key') or ''}",
        f"OPENAI_COMPAT_MODEL={compat.get('model') or ''}",
        f"OPENAI_COMPAT_NAME={compat.get('name') or ''}",
        "",
        "# Claude Code",
        f"CLAUDE_CODE_ENABLED={'true' if config.get('claude_code_available') and config.get('provider') == 'claude_code' else 'false'}",
        "",
        "# OpenAI Codex CLI",
        f"CODEX_CLI_ENABLED={'true' if config.get('codex_available') and config.get('provider') == 'codex' else 'false'}",
        "",
        "# P2P Identity",
        f"P2P_IDENTITY_DIR={identity_dir}",
        f"P2P_LISTEN_PORT={config.get('p2p', {}).get('listen_port', 0)}",
        "",
        "# Node backups (Settings > Library > Backup) and the PostgreSQL client",
        "# tools that write them — the bin dir the launcher runs the cluster from.",
        f"BACKUP_DIR={get_data_dir() / 'backup'}",
        f"EXPORT_DIR={get_data_dir() / 'export'}",
        f"SEED_DIR={get_data_dir() / 'seed'}",
        f"PG_BIN={_pg_bin_dir()}",
        "",
        "# The fingerprinter: the release's pinned fpcalc, run alone (none on a",
        "# platform with no pinned build: the one on PATH)",
        f"FPCALC={pinned_fpcalc() or ''}",
        "",
        "# The node's own copy of the HQPlayer atlas, read while none is shipped",
        f"HQP_ATLAS_OVERLAY={get_data_dir() / 'hqp_atlas.json'}",
        "",
        "# Application",
        "LOG_LEVEL=INFO",
        "CUDA_VISIBLE_DEVICES=0",
        "",
        "# Built-in player: load the ASIO-enabled PortAudio DLL. Must be in",
        "# the environment BEFORE sounddevice is first imported; harmless on",
        "# macOS/Linux and for users without ASIO drivers.",
        "SD_ENABLE_ASIO=1",
        "",
        "# Media surfaces (plain-http, LAN-only) — distinct from the Docker",
        "# node's 8830/8831 so both nodes coexist on one host.",
        f"MEDIA_PROXY_PORT={ports.get('media', 8832)}",
        f"DLNA_GENA_PORT={ports.get('gena', 8833)}",
        "",
        "# Backend peer surface: 0 = off, because the launcher's own sync",
        "# server (random port, see p2p.listen_port) already serves peers.",
        f"P2P_SYNC_PORT={ports.get('p2p_sync', 0)}",
        "",
    ]

    try:
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        logger.info(f"Generated .env at {env_path}")
    except OSError as e:
        logger.error(f"Failed to generate .env: {e}")
        raise


def mcp_servers(python: str, mcp_dir: Path, backend_dir: Path, *, db: dict, backend_url: str,
                identity_dir: Path) -> dict:
    """The MCP servers an agent turn starts — the SQL tool and the assistant —
    as both runtimes name them (the launcher's generate_mcp_config, the Docker
    backend's claude_code_runner.write_docker_mcp_config): Python from the
    tree on the backend's own interpreter, nothing resolved from a registry.
    `db` holds host, port, user, password and name.

    The command must be a Python that has the backend's packages (mcp, httpx,
    psycopg2) — the interpreter uvicorn runs on. A bare "python" from PATH
    either does not exist on a fresh machine or lacks them, and a server that
    dies on spawn dies SILENTLY: the agent proceeds without its tools, while
    the prompt describes them."""
    db_env = {"DB_HOST": db["host"], "DB_PORT": str(db["port"]), "DB_USER": db["user"],
              "DB_PASSWORD": db["password"], "DB_NAME": db["name"]}
    # A Docker node's interpreters keep their bytecode under the image's
    # prefix (backend/Dockerfile): codex starts a server with this env alone
    prefix = os.environ.get("PYTHONPYCACHEPREFIX")
    if prefix:
        db_env["PYTHONPYCACHEPREFIX"] = prefix
    return {
        "mcpServers": {
            "postgres": {
                "command": python,
                "args": [str(mcp_dir / "postgres_server.py")],
                # Per-statement cap (ms): a runaway agent query must fail
                # inside the turn so the model can retry lighter, not eat
                # the 150s chat wallclock.
                "env": {**db_env, "DB_QUERY_TIMEOUT": "30000"},
            },
            "assistant": {
                "command": python,
                "args": [str(mcp_dir / "assistant_server.py")],
                "env": {
                    **db_env,
                    "BACKEND_URL": backend_url,
                    # Where the server finds shared backend code — explicit,
                    # not derived from the script's own location.
                    "BACKEND_PATH": str(backend_dir),
                    # Where .api_secret lives for signing backend requests.
                    # Must be explicit: codex spawns MCP servers with ONLY
                    # the env configured here, so the backend's own
                    # P2P_IDENTITY_DIR never reaches the server by
                    # inheritance the way it does under claude — without
                    # this line every signed assistant tool (mb_resolve,
                    # playback, …) dies with "missing .api_secret" on
                    # codex while claude looks fine.
                    "P2P_IDENTITY_DIR": str(identity_dir),
                },
            },
        }
    }


def write_mcp_config(servers: dict, output_path: Path) -> None:
    """The config, readable by its owner alone (it holds the database
    password), put in place whole."""
    tmp = output_path.with_name(output_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(servers, f, indent=2)
    os.replace(tmp, output_path)


def generate_mcp_config(config: dict, output_path: Path) -> None:
    """Generate MCP config (mcp-windows.json) for Claude Code with loopback values."""
    ports = config.get("ports", {})
    from desktop.db_init import ASSISTANT_ROLE, assistant_password
    from desktop.python_env import get_backend_python
    backend_dir = output_path.parent          # the runner reads the file from backend/
    # Both servers connect as the assistant's login, which reads the
    # catalogue and nothing else — never as the node's own role.
    servers = mcp_servers(
        get_backend_python(), backend_dir.parent / "mcp", backend_dir,
        db={"host": LOOPBACK, "port": ports.get("postgres", 5432), "user": ASSISTANT_ROLE,
            "password": assistant_password(config.get("postgres_password", "changeme")),
            "name": "sautium"},
        backend_url=f"http://{LOOPBACK}:{ports.get('web', 8000)}",
        identity_dir=get_config_dir() / "node_identity",
    )
    try:
        write_mcp_config(servers, output_path)
        logger.info(f"Generated MCP config at {output_path}")
    except OSError as e:
        logger.error(f"Failed to generate MCP config: {e}")
        raise


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge override into base, returning a new dict."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result
