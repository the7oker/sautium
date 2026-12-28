"""Sautium's host agent: what a Docker node on Linux cannot do for itself,
done on the machine at the node's request (PI-NODE-1 F2; PI-NODE-2A).

The node asks by the NAME of an empty file in ./run/requests — `check`,
`update` or `diagnostics` — and nothing else: the agent reads no content,
takes no path, URL, tag, commit, value or command from the node. Whatever it
needs it reads from files no container can write: the checkout's tracked
tree and .git (both read-only in the node), .env, and its own folder ./host/,
which no container mounts. What a container printed it takes from the Docker
daemon alone, as text it never parses: for a report, and for the log it
keeps in ./host/logs/ of a backend container that is about to be replaced.

**The rule it rests on: the host's side never opens a path a container can
write.** The requests folder is the one such path it touches, and only so:
opened by a handle without following a link, its entries removed by
handles — a link unlinked, never followed; a FIFO unlinked, never opened; a
folder removed bottom-up to a bounded depth — and their names read. What it
writes is under ./host/. The answer goes back through the node's own API on
loopback, signed with the channel's key (./host/agent.env, which the node
also gets in its environment: it verifies answers with it, and a node an
attacker controls gains nothing by knowing it), never with the node's
.api_secret, which lives where the node writes; the agent is then a client
of a server that may be hostile: no redirect followed, a short timeout, the
response's body ignored.

Two parts (PI5-PLAN 2026-11-15). The STARTER, ./host/bin/sautium-host-agent,
bound into no container: a few lines that run this file under `python3 -I`.
The BODY, this file, in the checkout: it moves with every release. The
starter–body interface is versioned (STARTER_API) and kept compatible both
ways: a starter of any version runs `<body> run` with
SAUTIUM_HOST_STARTER_API in its environment, and a body takes any version of
it. The body replaces the starter only from a release the agent itself
verified and moved to, only once that body has run healthy for
STARTER_AFTER, never in the run that moved it there; the swap is one
rename, the previous starter kept beside it, and the floor that never
updates is the user manager's `OnFailure=`: its unit (written by `install`,
never rewritten by a body) puts the previous starter back after
STARTER_TRIES failed starts.

Units are the person's (`systemctl --user`): a path unit on the requests
folder (`DirectoryNotEmpty=`), its one-shot service, a probe service that
tries a new starter at once, and the restore unit. Lingering
(`loginctl enable-linger`) keeps them alive with nobody logged in: the one
root line, the owner's.

    python3 -I scripts/host_agent.py install      # as the person who owns the checkout
    python3 -I scripts/host_agent.py uninstall
    python3 -I scripts/host_agent.py status

Every body answers `selftest` (an update keeps a release only once its body
starts) and `run`; `power-check` says what logind lets this user do to the
machine (the console setup runs it as a unit of the user's own manager).

The standard library only, Python 3.9's language: a host's own Python.
"""

import argparse
import errno
import fcntl
import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import pwd
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

BODY_VERSION = 1
# The interface a starter speaks: `<body> run` with this in the environment.
# A body takes every version from 1 on; a new version may add, never remove.
STARTER_API = 1
VERBS = ("check", "update", "diagnostics",
         "hqplayer", "hqplayer-start", "hqplayer-stop", "hqplayer-restart", "hqplayer-set", "power",
         "stop", "reboot", "poweroff")
# An update's stages, each said to the node as the update enters it while the
# node still runs (UPDATE-STAGES-1, B-412): the release's signature checked,
# its image downloaded or built here, the node stopped for the database's
# copy. The node's host_update_stage ENUM (001_initial.sql) and
# backend/host_channel.py hold the same (a test holds the three together)
STAGES = ("verify", "download", "build", "stop")
# The state's record of what the last update measured here — the database's
# copy (its size, its time) and the rest of the node's time away — said with
# every answer of an update: the next one's expected length
UPDATE_TIMES = "update_times"
# The machine itself restarted or turned off (PI-POWER-1, B-361) — logind's
# acts — and the node alone stopped for a person to power the machine by
# hand: each stops the node first, each container within its own grace
POWER_VERBS = ("reboot", "poweroff")
MACHINE_ACTS = ("stop", *POWER_VERBS)
# The order a run takes them in: the update after the rest, since it restarts
# the node, and the machine's own acts last, since they end it.
# A stop before a setting, a setting before a start: what each leaves is the
# next one's ground (_hqplayer_asked says which of them one run answers)
ORDER = ("check", "diagnostics", "power", "hqplayer", "hqplayer-stop", "hqplayer-set", "hqplayer-start",
         "hqplayer-restart", "update", "stop", "reboot", "poweroff")

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = "docker-compose.pi.yml"
DOCKERFILE = "Dockerfile.mac"           # docker-compose.pi.yml's (a test holds them together)
# What the image carries, by the Dockerfile's argument and the key of .env the
# console setup recorded the choice under (docker-compose.pi.yml reads the
# same keys; a test holds the three together). .env is the person's, mounted
# into no container: an update builds what the install built.
IMAGE_ARGS = (("MODELS", "SAUTIUM_IMAGE_MODELS"), ("ASSISTANT_CLI", "SAUTIUM_IMAGE_ASSISTANT_CLI"),
              ("STREAMING", "SAUTIUM_IMAGE_STREAMING"))
BACKEND, POSTGRES = "sautium-backend", "sautium-postgres"
DEFAULT_IMAGE = "sautium-backend:local"
NODE_API = "http://127.0.0.1:8800"
ANSWER_PATH = "/api/host/answer"
LABEL = "com.docker.compose.project=sautium-host-agent"
RELEASE_REFS = "refs/sautium/releases/"

# The floors (PI-NODE-1 F2): what a forged request costs at most
CHECK_FLOOR = 3600                       # a fetch from the project's own remote, at most hourly
UPDATE_NOOP_FLOOR = 24 * 3600            # not again within a day of one that changed nothing
DIAGNOSTICS_FLOOR = 600
HELD_FLOOR = 600                         # after a refusal for the checkout's own files: the person fixes them
POWER_FLOOR = 600                        # the machine restarted or turned off from Sautium: not within 10 min of its start
RETRY_BACK = 3600                        # a way back whose database did not go back, tried again
DATABASE_WAIT = 600                      # how long the agent follows the database's health before it starts the node
CHECKOUT_TIME = 1800                     # a checkout laid out on an SD card, short of a git that hangs
EVENTS_GRACE = 60                        # past a health stream's --until, the agent ends it itself
# A release's one-time steps run before the node answers, for as long as the
# library makes them: a start that outlasts compose's own wait is followed on
# while they say they are at work (_through_steps). Their session's name is
# the backend's (db_migrate.STEPS_APP; a test holds the two together); a step
# is at work while its database was asked something this lately (the longest
# silence measured is seconds); the longest they are followed ends inside the
# unit's own bound.
START_WAIT = 2400                        # compose's own wait for the node, at the longest
STEPS_APP = "sautium-one-time-steps"
STEPS_FRESH = 600
STEPS_WAIT = 90 * 60
# The requests folder: what one run removes at most, and how deep
DRAIN_MAX = 10000
DRAIN_DEPTH = 8
# The starter's update: how long a new body runs healthy first, how many
# failed starts put the previous starter back
STARTER_AFTER = 3 * 24 * 3600
STARTER_TRIES = 3
# Answers, as the node bounds them (backend/host_channel.py)
DETAIL_MAX = 2000
REPORT_MAX = 4 * 1024 * 1024
LOG_TAIL = 2000
# The diagnostics report (format 2, since 2026-11-21, B-99): JSON, one text
# per section by NAME — the node takes the machine's facts and the logs
# apart by key (backend/host_channel.py names the same sections; a test holds
# them together), so no line a container logged can move into the facts.
REPORT_FORMAT = 2
MACHINE_SECTIONS = ("versions", "board", "power", "disk", "containers", "restarts")
LOG_SECTIONS = ("log: backend", "log: backend before the last update", "log: postgres",
                "log: the host agent")
SECTION_MAX = 1024 * 1024                # one log's tail at most, before the whole is bounded
BOARD_MODEL = Path("/proc/device-tree/model")
# A Raspberry Pi 5's firmware writes what the supply negotiated into the
# device tree (MORE-BUILD-1, B-302): big-endian 32-bit cells, never text.
# Docker masks /proc/device-tree in every container: the node asks the host.
POWER_DIR = Path("/proc/device-tree/chosen/power")
LOG_MAX = 1024 * 1024                    # host/agent.log, one previous kept
STATE_MAX = 64 * 1024
VERIFY_MAX = 1024 * 1024
# The outgoing backend container's log, kept under host/logs/ before an
# update, its way back or the setup removes the container — the one record
# of what the node did before it went (PI-NODE-2B's C2 left with its
# container): a tail, bounded, a few kept
KEPT_TAIL = 5000
KEPT_MAX = 1024 * 1024
KEPT_LOGS = 3
KEPT_NAME = re.compile(r"backend-\d{8}-\d{6}-(?:update|undo|setup)\.log")
# The setup code a node logs at each start until its account has its key
# (backend/device_auth._SETUP_CODE_FORM, held to it by a test; the console
# setup reads the code by this same form): never in a diagnostics report or a
# kept log. What stands in its place is not of the code's form — the letters
# "XXXX-XXXX" were, so a text that had been scrubbed still read, by the form,
# as one that held a code (PI-NODE-2C F5: the setup's kept log, checked so).
SETUP_CODE = re.compile(r"[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4}){1}")
SCRUBBED = "[setup code removed]"
# What the scrub takes: a code standing alone, of two groups or — before
# 2026-11-19 — three. Never a run of an invite code (a name, `#`, three groups
# of upper-case hex): its groups are of the code's alphabet whenever they hold
# no 0 or 1, and the form unbounded took two of them (PI-NODE-2E H8).
STANDING_SETUP_CODE = re.compile(r"(?<![A-Za-z0-9#-])[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4}){1,2}(?![A-Za-z0-9-])")

UNIT = "sautium-host-agent"
STARTER_NAME = "sautium-host-agent"

STARTER = """#!/bin/sh
# Sautium's host agent: the starter (interface {api}). Written by
# scripts/host_agent.py, which it runs from the checkout it sits in
# (<checkout>/host/bin/): never edit it by hand, `install` writes it again.
set -eu
root=$(dirname "$(dirname "$(dirname "$(readlink -f "$0")")")")
SAUTIUM_HOST_STARTER_API={api}
export SAUTIUM_HOST_STARTER_API
exec python3 -I "$root/scripts/host_agent.py" run
"""


def log(message: str) -> None:
    print(f"[host-agent] {time.strftime('%Y-%m-%d %H:%M:%S')} {message}", file=sys.stderr, flush=True)


class Refusal(Exception):
    """A verb that ends with an answer, not a crash."""

    def __init__(self, outcome: str, detail: str, release: Optional[str] = None):
        super().__init__(detail)
        self.outcome, self.detail, self.release = outcome, detail, release


class NoRoom(Refusal):
    """The database's copy does not fit beside it."""


# -- the agent's own folder ----------------------------------------------------

def host_dir(root: Path = None) -> Path:
    return (root or ROOT) / "host"


def _write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    """`path` written whole or not at all: a new file beside it, then one
    rename. Every path given here is under ./host/, which no container sees."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _read_bounded(path: Path, limit: int) -> Optional[bytes]:
    """A regular file's bytes, at most `limit`, without following a link;
    None when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(errno.EINVAL, f"{path} is not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise OSError(errno.EFBIG, f"{path} is larger than {limit} bytes")
    return data


def load_state(root: Path = None) -> dict:
    raw = _read_bounded(host_dir(root) / "state.json", STATE_MAX)
    return json.loads(raw) if raw else {}


def save_state(state: dict, root: Path = None) -> None:
    _write_private(host_dir(root) / "state.json", json.dumps(state, indent=1, sort_keys=True).encode())


def read_env(path: Path) -> Dict[str, str]:
    """KEY=VALUE lines of a compose .env, as compose reads the simple form."""
    raw = _read_bounded(path, STATE_MAX)
    values = {}
    for line in (raw or b"").decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _rewrite_env(path: Path, key: str, value: Optional[str]) -> None:
    """Every line of .env kept as it is but `key`'s own (a commented line is
    the person's note, not the key's): one line with `value` in the place of
    the first, or none at all for None. The file's mode is kept (it holds
    the database password: the person's alone)."""
    raw = _read_bounded(path, STATE_MAX) or b""
    text = raw.decode("utf-8", "surrogateescape")
    lines = text.split("\n")[:-1] if text.endswith("\n") else text.split("\n") if text else []
    out, done = [], value is None
    for line in lines:
        if line.split("=", 1)[0].strip() == key and not line.lstrip().startswith("#"):
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    mode = stat.S_IMODE(os.stat(path).st_mode) if path.exists() else 0o600
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("\n".join(out) + "\n" if out else "")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def set_env(path: Path, key: str, value: str) -> None:
    """One key of .env set, every other line kept as it is."""
    _rewrite_env(path, key, value)


def unset_env(path: Path, key: str) -> None:
    """One key of .env removed — compose then reads its file's own default —
    every other line kept as it is."""
    _rewrite_env(path, key, None)


def apply_env(path: Path, plan: Dict[str, Optional[str]]) -> Tuple[List[str], List[str]]:
    """.env brought to `plan` — a value set, None removed — touching only the
    keys that differ: (the keys set, the keys removed). The setup's and the
    update's one way to write the keys they own."""
    held = read_env(path)
    changed = [key for key, value in plan.items() if value is not None and held.get(key) != value]
    removed = [key for key, value in plan.items() if value is None and key in held]
    for key in changed:
        set_env(path, key, plan[key])
    for key in removed:
        unset_env(path, key)
    return changed, removed


def machine_tier():
    """desktop/machine_tier.py of the tree this body is in, loaded by path:
    the agent runs isolated (-I), with nothing of the checkout importable."""
    path = Path(__file__).resolve().parent.parent / "desktop" / "machine_tier.py"
    spec = importlib.util.spec_from_file_location("sautium_machine_tier", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def console_command(args: str, root: Path = None) -> str:
    """`./sautium <args>` said with this checkout's folder, as a host
    agent's node says it (desktop/console_command.py, loaded as machine_tier
    is): what a refusal tells the person to run, shown on the Web UI's
    HQPlayer screen."""
    path = Path(__file__).resolve().parent.parent / "desktop" / "console_command.py"
    spec = importlib.util.spec_from_file_location("sautium_console_command", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.console_command(args, module.Place(module.AGENT, str(root or ROOT)))


def stop_backend(root: Path = None, check: bool = True) -> subprocess.CompletedProcess:
    """`docker compose stop backend`, said first in the agent's log (which
    ./sautium update prints): the backend's stop waits for a pass inside a
    model to finish the track or batch it is on (B-293) — minutes on this
    CPU node, up to its grace (desktop/node_stop.py, loaded as machine_tier
    is) — and the wait on compose outlasts that grace and the kill."""
    path = Path(__file__).resolve().parent.parent / "desktop" / "node_stop.py"
    spec = importlib.util.spec_from_file_location("sautium_node_stop", path)
    node_stop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node_stop)
    log(node_stop.STOP_WAIT_WORDS)
    return compose("stop", "backend", root=root, check=check, timeout=node_stop.COMPOSE_STOP_TIMEOUT_S)


def release_images():
    """desktop/release_images.py of the tree this body is in, loaded as
    machine_tier is."""
    path = Path(__file__).resolve().parent.parent / "desktop" / "release_images.py"
    spec = importlib.util.spec_from_file_location("sautium_release_images", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pg_plan() -> Dict[str, Optional[str]]:
    """PostgreSQL's lines of .env for this machine's memory (the table the
    console setup writes by), {} where the memory cannot be read."""
    tier = machine_tier()
    kib = tier.machine_memory_kib()
    return tier.pg_settings(kib / 1024 ** 2) if kib else {}


def channel_key(root: Path = None) -> bytes:
    """The channel's key, as host_channel.channel_key reads it in the node."""
    values = read_env(host_dir(root) / "agent.env")
    key = values.get("SAUTIUM_HOST_CHANNEL_KEY", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise SystemExit("[host-agent] no channel key in host/agent.env: run `install` first")
    return key.encode("ascii")


# -- the requests folder -------------------------------------------------------

def _open_dir(name: str, dir_fd: Optional[int]) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def _remove_tree(dir_fd: int, name: str, depth: int, budget: List[int]) -> bool:
    """Remove `name` under `dir_fd`, a folder bottom-up by handles: True once
    it is gone. Nothing is opened but folders, never through a link; a folder
    deeper than `depth` stays, and so does the rest once `budget` is spent."""
    if budget[0] <= 0:
        return False
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if not stat.S_ISDIR(st.st_mode):
        budget[0] -= 1
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        return True
    if depth <= 0:
        return False
    try:
        sub = _open_dir(name, dir_fd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):        # swapped for something else meanwhile
            return _remove_tree(dir_fd, name, depth, budget)
        raise
    try:
        with os.scandir(sub) as entries:
            children = [entry.name for _, entry in zip(range(DRAIN_MAX), entries)]
        gone = all([_remove_tree(sub, child, depth - 1, budget) for child in children])
    finally:
        os.close(sub)
    if not gone:
        return False
    budget[0] -= 1
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError as e:
        if e.errno != errno.ENOTEMPTY:   # more children than one listing takes, or new ones meanwhile
            raise
        return False
    return True


def drain(root: Path = None, settings: Optional[List[str]] = None) -> Tuple[List[str], int]:
    """(the verbs asked, entries left): the requests folder emptied by
    handles, every entry's name read and nothing else. A name of no verb is
    removed all the same. HQPlayer's settings are asked by a name of their
    own grammar (HQP_SET_NAME), one name a batch, the values in the name:
    such names are the verb `hqplayer-set`, and go into `settings` as they
    are. Only the names this run listed are taken: a request made meanwhile
    stays, whole, for the next run (the folder not empty starts it). The folder is reached from the checkout by
    handles, each component a real folder: ./run itself is no container's,
    and ./run/requests is the bind's own mount point, which no container can
    swap; the walk holds even if one were."""
    root = root or ROOT
    top = _open_dir(str(root), None)
    try:
        run = _open_dir("run", top)
    finally:
        os.close(top)
    try:
        folder = _open_dir("requests", run)
    finally:
        os.close(run)
    asked, budget = set(), [DRAIN_MAX]
    try:
        with os.scandir(folder) as entries:          # names read up to the bound: memory stays bounded
            names = [entry.name for _, entry in zip(range(DRAIN_MAX), entries)]
        for name in names:
            if name in VERBS and name != "hqplayer-set":
                asked.add(name)
            elif HQP_SET_NAME.fullmatch(name):
                asked.add("hqplayer-set")
                if settings is not None:
                    settings.append(name)
            _remove_tree(folder, name, DRAIN_DEPTH, budget)
        with os.scandir(folder) as entries:
            left = sum(1 for _ in zip(range(DRAIN_MAX), entries))
    finally:
        os.close(folder)
    if left:
        log(f"{left} entr{'y' if left == 1 else 'ies'} left in the requests folder (asked while this run drained, "
            "or could not be removed): the folder is not empty, so the path unit starts this again (and systemd fails it "
            "if that keeps on)")
    return [verb for verb in ORDER if verb in asked], left


# -- git, docker ---------------------------------------------------------------

def _run(args: List[str], *, cwd: Path = None, timeout: int = 120, stdin=None, stdout=None,
         stderr=subprocess.PIPE, check: bool = True, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    result = subprocess.run(args, cwd=str(cwd or ROOT), timeout=timeout, stdin=stdin,
                            stdout=stdout if stdout is not None else subprocess.PIPE,
                            stderr=stderr, env=env)
    if check and result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise Refusal("failed", f"{args[0]} {args[1] if len(args) > 1 else ''} failed: "
                                f"{err[-1] if err else 'exit ' + str(result.returncode)}"[:DETAIL_MAX])
    return result


def git(*args: str, timeout: int = 120, root: Path = None) -> str:
    return _run(["git", *args], cwd=root, timeout=timeout).stdout.decode("utf-8", "replace").strip()


def compose_cmd(root: Path = None) -> List[str]:
    """`docker compose` on this node's files: the ones .env names in
    COMPOSE_FILE, which compose reads itself, as the person's own commands
    in the folder do — else the Linux file."""
    if read_env((root or ROOT) / ".env").get("COMPOSE_FILE"):
        return ["docker", "compose"]
    return ["docker", "compose", "-f", COMPOSE_FILE]


def by_hand_command(*args: str, root: Path = None) -> str:
    """The same as a person types it in the node's folder: a bare `docker
    compose` on a node whose .env names no file would start the NVIDIA one."""
    return " ".join([*compose_cmd(root), *args])


def compose(*args: str, timeout: int = 600, root: Path = None, check: bool = True) -> subprocess.CompletedProcess:
    return _run([*compose_cmd(root), *args], cwd=root, timeout=timeout, check=check)


def head(root: Path = None) -> str:
    return git("rev-parse", "--verify", "HEAD", root=root)


def _gits_at(root: Path) -> List[int]:
    """The gits at work in this checkout. One of another account cannot be
    looked into: it counts, since a lock taken from a live git ruins both."""
    found, tree = [], root.resolve()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip().startswith("git") and \
                    Path(os.readlink(entry / "cwd")).is_relative_to(tree):
                found.append(int(entry.name))
        except PermissionError:
            found.append(int(entry.name))
        except (FileNotFoundError, ProcessLookupError):
            continue                        # ended meanwhile
    return found


def _left_locks(root: Path) -> List[Path]:
    git_dir = Path(git("rev-parse", "--absolute-git-dir", root=root))
    return [lock for lock in (git_dir / "index.lock", git_dir / "HEAD.lock") if lock.exists()]


def _free_checkout(root: Path) -> None:
    """The lock a git that was cut left in the checkout (the power, its own
    time) removed: every later git refuses it for ever. Never under a git
    that still runs."""
    locks = _left_locks(root)
    if locks:
        for pid in _gits_at(root):
            raise Refusal("refused", f"another git is at work in the checkout (PID {pid})")
    for lock in locks:
        log(f"removed .git/{lock.name}, left by a git that was cut")
        lock.unlink(missing_ok=True)


def _moved_paths(root: Path, old: str, new: str, *options: str) -> List[Path]:
    """The files that differ between two releases."""
    listed = git("diff", "--name-only", "-z", "--no-renames", *options, old, new, root=root)
    return [root / name for name in listed.split("\0") if name]


def _checkout(root: Path, moving: dict, commit: str, *options: str) -> None:
    git("-c", "advice.detachedHead=false", "-c", "core.fsync=all", "checkout", "--quiet", *options,
        "--detach", commit, root=root, timeout=CHECKOUT_TIME)
    # git leaves what it wrote in the page cache: a power cut in the next
    # seconds would leave files empty under a finished move. File by file,
    # never sync(), which waits for every mount of the machine
    for path in _moved_paths(root, moving["from"], moving["to"]):
        if path.is_file():
            with open(path, "rb") as laid:
                os.fsync(laid.fileno())


def _put_back(root: Path, moving: dict) -> None:
    """The release before laid out again, whole. A move that did not finish
    left files of the new release git does not know of: they would run beside
    the old ones and stop every later update (leftovers). None of them was
    there before it (verb_update asked)."""
    added = _moved_paths(root, moving["from"], moving["to"], "--diff-filter=A")
    if _whole_at(root, moving["from"]) and not any(path.exists() for path in added):
        # Nothing to put back, so nothing for a git at work here (a person's
        # own) to stand in the way of: the node is not left down for it
        return
    _free_checkout(root)
    _checkout(root, moving, moving["from"], "--force")
    for path in added:
        path.unlink(missing_ok=True)


def _whole_at(root: Path, commit: str) -> bool:
    """Whether the checkout is at `commit` with every file as it has it. Asked
    without git's lock: `git status` takes one to write down what it saw."""
    if head(root) != commit:
        return False
    said = _run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root, check=False,
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return said.returncode == 0 and not said.stdout.strip()


def image_of(root: Path = None) -> str:
    return read_env((root or ROOT) / ".env").get("SAUTIUM_BACKEND_IMAGE") or DEFAULT_IMAGE


# -- the release's image ---------------------------------------------------------

def docker(root: Path = None):
    """Docker as desktop/release_images.py calls it: (exit code, stdout,
    stderr), a call over its time ended and counted as failed."""
    def call(args: List[str], timeout: int) -> Tuple[int, str, str]:
        try:
            result = _run(["docker", *args], cwd=root, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", f"no answer in {timeout} s"
        return (result.returncode, result.stdout.decode("utf-8", "replace"),
                (result.stderr or b"").decode("utf-8", "replace"))
    return call


def anonymous_config(root: Path = None) -> str:
    """An empty Docker configuration folder of the agent's own, for a pull
    that uses nobody's sign-in (release_images.pull)."""
    folder = host_dir(root) / "docker"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(folder)


def image_plan(root: Path, commit: str, env: Dict[str, str]):
    """How the image of `commit` reaches this machine, by that commit's own
    list (desktop/release_images.json) — read from git, never from the
    working tree, which is still the release before."""
    images = release_images()
    shown = _run(["git", "show", f"{commit}:{images.PATH}"], cwd=root, check=False)
    raw = shown.stdout if shown.returncode == 0 else None

    def object_id(path: str) -> Optional[str]:
        found = _run(["git", "rev-parse", "--verify", "--quiet", f"{commit}:{path}"], cwd=root, check=False)
        return found.stdout.decode("ascii", "replace").strip() if found.returncode == 0 else None

    return images.plan(raw, object_id, images.variant(*(env.get(key, "") for _, key in IMAGE_ARGS)),
                       images.architecture())


def docker_free(root: Path = None) -> Optional[int]:
    """The bytes free where Docker keeps its images; None when it cannot be
    read."""
    code, out, _ = docker(root)(["info", "--format", "{{.DockerRootDir}}"], 60)
    where = out.strip() if code == 0 and out.strip().startswith("/") else "/var/lib/docker"
    try:
        found = os.statvfs(where if os.path.isdir(where) else os.path.dirname(where) or "/")
    except OSError:
        return None
    return found.f_bavail * found.f_frsize


def room_refusal(planned, root: Path = None, beside: int = 0) -> Optional[str]:
    """Why Docker's disk cannot take the image `planned` names — and, beside
    it, `beside` bytes more (the database's copy: its volume is a named one
    of Docker's own, under Docker's data root); None where it can, or where
    the disk cannot be read (the pull then answers for itself). Docker's
    data root is where the images are taken to be: a machine that keeps
    them on another disk than its volumes is asked too much or too little
    here, and the pull and the copy's own check then answer."""
    free, need = docker_free(root), release_images().room_needed(planned) + beside
    if free is None or free >= need:
        return None
    what = "the release's image and the database's copy need" if beside else "the release's image needs"
    return f"{what} {need / 1e9:.1f} GB free where Docker keeps its images, and {free / 1e9:.1f} GB is"


def fetch_releases(root: Path = None) -> None:
    """Origin's release tags into SIGN-1's own namespace; nothing in the
    working tree moves."""
    git("fetch", "--quiet", "--no-tags", "--prune", "origin",
        f"+refs/tags/v*:{RELEASE_REFS}v*", timeout=1800, root=root)


# The verifier's one call, in a container of the installed image: the
# installed commit's desktop/ as a zip git made, its updater's walk over the
# fetched tags, no network, the checkout's .git read-only and nothing else of
# the live tree in sight (/app is not mounted: a planted module there would
# choose the "verified" commit). git runs in the git folder itself, which
# the person owns — a work tree Docker made for the mount would be root's,
# and git refuses a repository another user owns.
_VERIFY = """
import json, sys
sys.path.insert(0, "/verify/desktop.zip")
from desktop import updater
head = updater._rev("HEAD", "/repo.git")
found = updater.survey_fetched(updater.installed_signers("/repo.git"), head, "/repo.git")
def release(r):
    return None if r is None else {"name": r.name, "commit": r.commit}
print(json.dumps({"head": head, "installed": release(found.installed), "offered": release(found.offered),
                  "rewrite": release(found.rewrite), "refused": found.refused[:1], "fork": found.fork}))
"""


def survey(root: Path = None) -> dict:
    """Fetch, then judge with the installed tree's own verifier and signers."""
    root = root or ROOT
    fetch_releases(root)
    installed = head(root)
    verify = host_dir(root) / "verify"
    verify.mkdir(mode=0o700, exist_ok=True)
    archive = verify / "desktop.zip"
    tmp = verify / f".desktop.{os.getpid()}.zip"
    git("archive", "--format=zip", "-o", str(tmp), installed, "desktop", root=root)
    os.replace(tmp, archive)
    image = image_of(root)
    uid, gid = os.getuid(), os.getgid()
    result = _run(["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--no-healthcheck",
                   "--user", f"{uid}:{gid}", "--label", LABEL, "-e", "HOME=/tmp",
                   "-v", f"{root / '.git'}:/repo.git:ro", "-v", f"{archive}:/verify/desktop.zip:ro",
                   "-w", "/repo.git", "--entrypoint", "python3", image, "-I", "-c", _VERIFY],
                  cwd=root, timeout=600)
    out = result.stdout
    if len(out) > VERIFY_MAX:
        raise Refusal("failed", "the verifier said more than a survey")
    found = json.loads(out.decode("utf-8").strip().splitlines()[-1])
    if found.get("head") != installed:
        raise Refusal("failed", "the verifier judged another commit than the installed one")
    for key in ("installed", "offered", "rewrite"):
        r = found.get(key)
        if r is not None and not (re.fullmatch(r"[0-9a-f]{40}", r.get("commit", ""))
                                  and re.fullmatch(r"v[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", r.get("name", ""))):
            raise Refusal("failed", f"the verifier's {key} is not a release")
    return found


def _judged(found: dict) -> Tuple[str, str, Optional[str]]:
    """(outcome, detail, release) of a survey, as a check answers it."""
    if found["offered"]:
        name = found["offered"]["name"]
        return "offered", f"Sautium {name[1:]} is available", name
    if found["rewrite"]:
        name = found["rewrite"]["name"]
        return "rewrite", (f"Sautium {name[1:]} rewrites the project's history: a fresh install "
                           "moves to it"), name
    if found["fork"]:
        return "refused", f"two releases continue the same one apart ({', '.join(found['fork'])})", None
    if found["refused"]:
        name, why = found["refused"][0]
        return "refused", f"the release tag {name} is refused: {why}", None
    installed = found["installed"]["name"] if found["installed"] else None
    return "current", f"Sautium {installed[1:]} is the newest release" if installed else \
        "no signed release is newer than this checkout", installed


# -- the verbs -----------------------------------------------------------------

def verb_check(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    last = state.get("check_at")
    if last is not None and now - last < CHECK_FLOOR:
        return "floor", f"checked {int(now - last)} s ago; at most once an hour", None, None
    state["check_at"] = now
    outcome, detail, release = _judged(survey(root))
    return outcome, detail, release, None


def _psql(root: Path, env: Dict[str, str], *statements: str, timeout: int = 3600, database: str = "postgres") -> str:
    """Statements run one by one in this node's database container (by its
    compose project, never a container's global name: another node's could
    have it), on the maintenance database unless one is named: a database is
    copied, dropped and renamed only from outside it. What the last one
    printed."""
    args = [*compose_cmd(root), "exec", "-T", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-At", "-U",
            env.get("POSTGRES_USER", "musicai"), "-d", database]
    for statement in statements:
        args += ["-c", statement]
    return _run(args, cwd=root, timeout=timeout).stdout.decode("utf-8", "replace").strip()


def _database(env: Dict[str, str]) -> str:
    name = env.get("POSTGRES_DB", "music_ai")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", name):
        raise Refusal("failed", f"the database's name {name!r} is not one the agent copies")
    return name


def _databases(root: Path, env: Dict[str, str]) -> List[str]:
    return _psql(root, env, "SELECT datname FROM pg_database").split()


def _close_sessions(name: str) -> str:
    return (f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            f"WHERE datname = '{name}' AND pid <> pg_backend_pid()")


def _database_health(root: Path, wait: int = DATABASE_WAIT) -> str:
    """The database container's health (_health). A copy of the database
    holds its lock against every new connection to it, and a check that
    asked that database read `unhealthy` after its retries (B-259) —
    compose's `up --wait` then fails at once, on the database itself and on
    every service that depends on it."""
    return _health(root, "postgres", "the database's container", wait)


def _health(root: Path, service: str, called: str, wait: float) -> str:
    """What Docker reads of a service's container's health — `healthy`,
    `starting`, `unhealthy`, or `stopped` where it does not run — once it
    reads neither `starting` nor `unhealthy`, or at the end of `wait`
    seconds: followed by Docker's own health events, never asked again on a
    timer."""
    container = compose("ps", "-q", service, root=root).stdout.decode().strip()
    if not container:
        return "stopped"
    # Taken before the look: a change after it comes as an event, replayed
    since = time.time()
    code, said, err = docker(root)(["container", "inspect", "--format", "{{if .State.Running}}{{if .State.Health}}"
                                    "{{.State.Health.Status}}{{else}}running{{end}}{{end}}", container], 60)
    if code != 0:
        raise Refusal("failed", f"docker could not say how {called} is: {err.strip()[-300:]}")
    health = said.strip() or "stopped"
    if health not in ("starting", "unhealthy"):
        return health
    log(f"{called} reads {health}: waiting for Docker to read it healthy")
    # How long the stream has, judged on the monotonic clock: a clock stepped
    # at boot (a Pi has no RTC) moves neither the daemon's timer nor this
    left, started, fired = since + wait - time.time(), time.monotonic(), []
    events = subprocess.Popen(["docker", "events", "--since", f"{since:.6f}", "--until", f"{since + wait:.6f}",
                               "--filter", f"container={container}", "--filter", "event=health_status",
                               "--filter", "event=die", "--format", "{{.Action}}"],
                              cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # The stream ends at --until by the daemon's own timer; one that took the
    # request and never ends it holds no agent past its time
    guard = threading.Timer(left + EVENTS_GRACE, lambda: fired.append(True) or events.kill())
    guard.start()
    try:
        for line in events.stdout:
            action = line.decode("utf-8", "replace").strip()
            if action == "die":
                return "stopped"
            health = action.rpartition(" ")[2] or health
            if health == "healthy":
                return health
    finally:
        guard.cancel()
        events.kill()
        _, err = events.communicate()
    if fired:
        log(f"Docker's health stream ran {EVENTS_GRACE} s past its end: the agent ended it")
    elif time.monotonic() - started < left - 1:
        said = err.decode("utf-8", "replace").strip()[-300:] or f"exit {events.returncode}"
        raise Refusal("failed", f"Docker's events of {called} ended before their time: {said}")
    return health


def _database_up(root: Path) -> bool:
    """The database's container up and healthy: after a power cut the agent
    may start before Docker has, or while PostgreSQL recovers. Started
    where it does not run, waited for where it does, and never made again
    (--no-recreate): where a line of .env moved, a plain `up` would replace
    the container under the running node — the update's own step, taken
    once the node is stopped (_healthy)."""
    if compose("up", "-d", "--no-recreate", "postgres", root=root, timeout=700, check=False).returncode != 0:
        return False
    try:
        return _database_health(root) == "healthy"
    except Refusal as e:
        log(f"the database's container is not known to be up: {e.detail}")
        return False


def _database_running(root: Path) -> bool:
    """Whether the database's container runs — a failed asking is the
    verb's failure, never a "no": an update that took a running database for
    a stopped one would stop it under the node at its end."""
    return bool(compose("ps", "--status", "running", "-q", "postgres", root=root).stdout.strip())


def _database_ready(root: Path, env: Dict[str, str]) -> None:
    """What an update needs of the database, asked before anything dear — the
    survey's fetch, the build: its container up and answering, and room for
    the copy. A stopped node's update once built for 24 minutes to learn
    that PostgreSQL was not running (MASTER-PI E0, F17). A database that
    does not run is started here: the update copies it, and its end starts
    the node whole. Nothing is dropped and no container made again: this is
    asked at every request, the ones that then do nothing too."""
    if not _database_up(root):
        raise Refusal("refused", "the database's container did not come up "
                                 f"({by_hand_command('up', '-d', 'postgres', root=root)} says why): an update "
                                 "copies the database first, so nothing was built and nothing moved")
    _room_for_copy(root, env)


def _copies(env: Dict[str, str]) -> List[str]:
    """What earlier updates left beside the database: the copy a cut run
    made, the database a failed release left."""
    return [f"{_database(env)}_{kind}" for kind in ("pre_update", "failed_update")]


def _clear_copies(root: Path, env: Dict[str, str]) -> None:
    """What earlier updates left beside the database, dropped before a new
    one's copy — once its image is built and the room is there, never by a
    request that moves nothing: the database a failed release left is kept
    until then, so nothing it wrote is lost unasked."""
    _psql(root, env, *[f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)' for name in _copies(env)])


def _copy_room(root: Path, env: Dict[str, str]) -> Tuple[int, int, int]:
    """(the database's size, the size of what earlier updates left beside
    it, the bytes its volume has free)."""
    name = _database(env)
    left = ", ".join(f"'{copy}'" for copy in _copies(env))
    size, kept = _psql(root, env, f"SELECT pg_database_size('{name}'), (SELECT coalesce(sum(pg_database_size("
                                  f"datname)), 0)::bigint FROM pg_database WHERE datname IN ({left}))").split("|")
    free = int(_run([*compose_cmd(root), "exec", "-T", "postgres", "df", "-B1", "--output=avail",
                     "/var/lib/postgresql"], cwd=root).stdout.decode().split()[-1])
    return int(size), int(kept), free


def _room_for_copy(root: Path, env: Dict[str, str]) -> int:
    """The copy needs the database's size again on the volume, with room to
    spare: a full disk would stop PostgreSQL, the node's and the way back's.
    What earlier updates left beside the database counts as room: the update
    drops it before its copy. Asked before the build, where a refusal costs
    none, and again after it: the image lands on the same disk. The
    database's size."""
    size, kept, free = _copy_room(root, env)
    if free + kept < size * 1.2 + (1 << 30):
        raise NoRoom("refused", f"the database ({size >> 20} MB) has no room for its copy beside it "
                                f"({(free + kept) >> 20} MB free): nothing moved")
    return size


def _there(ask, name: str) -> Optional[bool]:
    """Whether Docker holds the image `name`: True, False — only on its own
    word "No such image" —, or None where it did not say (no answer in
    time, a daemon that is restarting: its exit code is the same 1)."""
    code, _, err = ask(["image", "inspect", "--format", "{{.Id}}", name], 60)
    if code == 0:
        return True
    return False if "no such image" in err.lower() else None


def _drop_unused(state: dict, root: Path, only: Optional[str] = None) -> List[str]:
    """The images the state remembers pulling that no kept release runs on
    (`only`: that one), removed; the ones that are gone. An update cut
    between its pull and its move leaves such an image, and on a disk the
    database shares it can take the room the next update's copy needs."""
    installed = state.get("installed") or {}
    ask, gone = docker(root), []
    # What a kept release runs on — and what the node runs on now, whoever
    # named it (the setup pulls and names an image and keeps no such record).
    # Where Docker does not say what that image names, nothing is removed:
    # a list read short would let its digest be taken for an unused one
    code, running, _ = ask(["image", "inspect", "--format", "{{json .RepoDigests}}", image_of(root)], 60)
    if code != 0 and _there(ask, image_of(root)) is not False:
        return []
    kept = {installed.get("reference"), installed.get("previous_reference"),
            *(json.loads(running) if code == 0 and running.strip().startswith("[") else [])}
    for reference in list(state.get("pulled") or []):
        if reference in kept or (only is not None and reference != only):
            continue
        ask(["image", "rm", reference], 300)
        # Gone only on Docker's own word: an image it did not answer about
        # stays remembered, so a later update or a removal still names it
        if _there(ask, reference) is False:
            gone.append(reference)
    if gone:
        state["pulled"] = [reference for reference in state["pulled"] if reference not in gone]
        save_state(state, root)
        log("removed, to make room: " + ", ".join(gone))
    return gone


def _snapshot(root: Path, env: Dict[str, str]) -> str:
    """The database before the move, whole — the dump loaders' tables
    included — as a copy beside it in the database's own container, made
    while the backend is stopped and dropped once the new node is up. The way
    back renames it into place: exact, where a restore of a dump into the
    live database is not (on the Pi a clean restore failed twice on what the
    tables left out of it hold on the rest — a key, a function their indexes
    use), and nothing of it passes through the host."""
    name = _database(env)
    copy = f"{name}_pre_update"
    _psql(root, env, f'DROP DATABASE IF EXISTS "{copy}"', _close_sessions(name),
          f'CREATE DATABASE "{copy}" TEMPLATE "{name}" STRATEGY FILE_COPY')
    return copy


def _restore(root: Path, env: Dict[str, str], copy: str) -> None:
    """The copy renamed into place, the live database renamed away to
    `<db>_failed_update` and KEPT (the next update drops it): at every step
    one of the two is whole under a name a next try finds, and nothing the
    failed release wrote is lost unasked. A `<db>_failed_update` is an earlier
    update's only while the live name is held: with the name free, a try cut
    between the renames has just moved this one's there."""
    name = _database(env)
    held = _databases(root, env)
    if copy not in held:
        if name in held:
            return                       # put back already, by a way back cut short after its renames
        raise Refusal("failed", f"neither {name} nor its copy {copy} is in the database server")
    failed = f"{name}_failed_update"
    steps = []
    if name in held:
        steps += [f'DROP DATABASE IF EXISTS "{failed}" WITH (FORCE)', _close_sessions(name),
                  f'ALTER DATABASE "{name}" RENAME TO "{failed}"']
    steps += [f'ALTER DATABASE "{copy}" RENAME TO "{name}"']
    _psql(root, env, *steps)


def _steps_sql() -> str:
    """Whether a one-time step of the node's start is at work, asked of the
    node's own database: the steps' session is there and something in this
    database was asked lately — a statement that waits for a lock is no work
    — or a step was recorded done a moment ago, and what follows the last one
    has its own few seconds before the node answers."""
    lately = f"clock_timestamp() - interval '{STEPS_FRESH} seconds'"
    return ("SELECT (coalesce(bool_or(application_name = '" + STEPS_APP + "'), false)"
            " AND coalesce(bool_or(state_change > " + lately +
            " OR (state = 'active' AND wait_event_type IS DISTINCT FROM 'Lock')), false))"
            " OR EXISTS (SELECT FROM _schema_migrations WHERE applied_at > " + lately + ")"
            " FROM pg_stat_activity WHERE datname = current_database()"
            " AND backend_type = 'client backend' AND pid <> pg_backend_pid()")


def _through_steps(root: Path, at_work: Callable[[], None] = lambda: None) -> bool:
    """A start that compose gave up — its wait is over, or the container
    read unhealthy — followed on for as long as the node says a one-time step
    is at work: whether it came up healthy. Such a step runs before the node
    answers anything, for as long as the library makes it, and a way back
    under it undid an update that was going well (B-618). Followed by
    Docker's events; the word is asked again once per STEPS_FRESH. A node
    that has died since it was started is not waited for: its step begins
    anew at every restart and would say it works each time. `at_work` hears
    the first time the node says so."""
    until = time.monotonic() + STEPS_WAIT
    env, told = read_env(root / ".env"), False
    try:
        while True:
            left = until - time.monotonic()
            container = compose("ps", "-q", "backend", root=root).stdout.decode().strip()
            if left <= 0 or not container:
                return False
            code, said, _ = docker(root)(["container", "inspect", "--format", "{{.RestartCount}}", container], 60)
            if code != 0 or said.strip() != "0":
                return False
            if _psql(root, env, _steps_sql(), timeout=60, database=_database(env)) != "t":
                return False
            if not told:
                told = True
                at_work()
            health = _health(root, "backend", "the node's container", min(STEPS_FRESH, left))
            if health in ("healthy", "stopped"):
                return health == "healthy"
    except (Refusal, subprocess.TimeoutExpired) as e:
        log(f"whether the node is at a one-time step is not known: {getattr(e, 'detail', e)}")
        return False


def _up(root: Path, *words: str) -> Optional[str]:
    """`docker compose up` until the node answers, past compose's own wait
    while a one-time step is at work (_through_steps): None, else compose's
    words. Its word is the last one too: an `up` that failed before it
    reached the container fails again, whatever the container reads."""
    def up() -> subprocess.CompletedProcess:
        return compose("up", "-d", "--no-build", *words, "--wait", "--wait-timeout", str(START_WAIT), root=root,
                       timeout=START_WAIT + 100, check=False)
    result = up()
    if result.returncode != 0 and _through_steps(root):
        result = up()
    if result.returncode == 0:
        return None
    said = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return f"docker compose up said: {' / '.join(said[-3:]) or 'exit ' + str(result.returncode)}"


def _healthy(root: Path) -> Optional[str]:
    """The node up and answering its health check, by Docker's own wait (the
    Linux file gives a start half an hour before a failing check counts: its
    migrations run before it serves) and past it while a one-time step is at
    work (_up): None, else what stopped it, in Docker's words.
    The database's health first — after its copy, after its restore:
    compose starts nothing that depends on a database that reads unhealthy,
    and a container it makes again reads `starting`, which it waits on."""
    try:
        health = _database_health(root)
    except Refusal as e:
        health = f"unknown ({e.detail})"
    # Started whatever the database read: where its configuration moved, the
    # `up` makes it again and waits on the new one — the one way out of a
    # container that reads unhealthy for good
    said = _up(root)
    if said is None:
        return None
    if health not in ("healthy", "stopped"):
        said = f"the database's container read {health} after a wait of up to {DATABASE_WAIT // 60} minutes; {said}"
    log(f"the node did not come up healthy: {said}")
    return said


def _body_answers(root: Path) -> bool:
    """The checkout's body starts and speaks the starter's interface: a
    release whose agent cannot run would leave the node with no way to ask
    for the next one, this update's way back included."""
    env = {**os.environ, "SAUTIUM_HOST_STARTER_API": str(STARTER_API)}
    result = _run([sys.executable, "-I", str(root / "scripts" / "host_agent.py"), "selftest"], cwd=root,
                  env=env, check=False, timeout=60)
    if result.returncode != 0:
        log(f"the release's host agent does not start: {(result.stderr or b'').decode('utf-8', 'replace')[-300:]}")
    return result.returncode == 0


def _front_restarted(root: Path, old: str, new: str) -> Optional[str]:
    """On a master — the machine whose owner installed the trusted front's
    user unit, `sautium-front.service` (scripts/master-front/ holds what it
    runs) — the front comes back with an update that changed it. The agent
    never reads the node's identity: it is in a folder the node writes."""
    if _run(["systemctl", "--user", "cat", "sautium-front.service"], cwd=root, check=False).returncode != 0:
        return None
    if not git("diff", "--name-only", old, new, "--", "scripts/master-front/", root=root):
        return None
    done = _run(["systemctl", "--user", "restart", "sautium-front.service"], cwd=root, check=False)
    return "the trusted front restarted" if done.returncode == 0 else "the trusted front did not restart: see its unit"


# What may lie in the code's folders beside what git tracks: the node's own
# data folder (its bind), bytecode caches no image interpreter reads
# (PYTHONPYCACHEPREFIX), what the host puts there itself (the atlas's file),
# and the MCP config earlier releases wrote. Anything else was left by a node
# from before its code was read-only — a backend/.env Settings would read, a
# module named like the standard library's, a bytecode file without its
# source — and would run in every release after this one. The providers
# folder is code the node imports at every start: each package in it must be
# one the person named in host/allowed-providers (a file no container sees).
LEFT_ALLOWED = re.compile(r"(backend/data/|.*/__pycache__/|.*\.pyc|backend/hqp_atlas\.json|"
                          r"backend/hqp_atlas\.version\.json|backend/mcp-docker\.json)")
PROVIDERS = "backend/streaming/providers"


def _allowed_providers(root: Path) -> set:
    raw = _read_bounded(host_dir(root) / "allowed-providers", STATE_MAX) or b""
    return {line.strip() for line in raw.decode("utf-8", "replace").splitlines()
            if line.strip() and not line.startswith("#")}


def leftovers(root: Path = None) -> List[str]:
    """Untracked or ignored paths in the code's folders that LEFT_ALLOWED does
    not name, and provider packages the person did not name. A bytecode file
    is allowed only inside __pycache__/: one beside its folder's sources is
    imported even with no source."""
    root = root or ROOT
    out = _run(["git", "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=all",
                "--", "backend", "mcp"], cwd=root).stdout.decode("utf-8", "surrogateescape")
    found = []
    for entry in out.split("\0"):
        if entry[:3] not in ("?? ", "!! "):
            continue
        path = entry[3:]
        if path.rstrip("/") == PROVIDERS or path.startswith(PROVIDERS + "/"):
            continue                     # judged by name below
        sourceless = path.endswith(".pyc") and "/__pycache__/" not in path
        if sourceless or not LEFT_ALLOWED.fullmatch(path):
            found.append(path)
    providers, allowed = root / PROVIDERS, _allowed_providers(root)
    try:
        with os.scandir(providers) as entries:
            for entry in entries:
                if entry.name == "__pycache__" and entry.is_dir(follow_symlinks=False):
                    continue
                tracked = _run(["git", "ls-files", "--error-unmatch", "--", f"{PROVIDERS}/{entry.name}"],
                               cwd=root, check=False).returncode == 0
                if tracked:
                    continue
                if entry.name not in allowed or entry.is_symlink():
                    found.append(f"{PROVIDERS}/{entry.name}")
    except FileNotFoundError:
        pass
    return found


def kept_logs(root: Path = None) -> List[Path]:
    """The kept logs, newest first: by their names, which the agent alone gives."""
    try:
        names = [name for name in os.listdir(host_dir(root) / "logs") if KEPT_NAME.fullmatch(name)]
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [host_dir(root) / "logs" / name for name in sorted(names, reverse=True)]


def trim_logs(root: Path = None) -> None:
    for path in kept_logs(root)[KEPT_LOGS:]:
        path.unlink(missing_ok=True)


def take_log(root: Path, why: str, now: Optional[float] = None) -> Optional[Path]:
    """The backend container's log as the Docker daemon gives it — its tail,
    bounded, setup codes scrubbed — written into host/logs/: text a container
    printed, at rest where no container reaches, never parsed and never run.
    The file's path; None where there is no log, or it could not be kept —
    which stops nothing."""
    try:
        made = _run([*compose_cmd(root), "logs", "--no-color", "--tail", str(KEPT_TAIL), "backend"],
                    cwd=root, timeout=120, check=False, stderr=subprocess.STDOUT)
        text = _tail_cut(_scrub((made.stdout or b"").decode("utf-8", "replace")), KEPT_MAX)
        if not text.strip():
            return None
        folder = host_dir(root) / "logs"
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
        path = folder / f"backend-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(now))}-{why}.log"
        _write_private(path, text.encode())
        return path
    except (Refusal, OSError, subprocess.SubprocessError) as e:
        log(f"the backend's log was not kept ({why}): {getattr(e, 'detail', e)}")
        return None


def keep_log(root: Path, why: str) -> Optional[Path]:
    """The outgoing backend container's log kept before the container goes:
    compose makes the container again from the next image, and its log goes
    with it. The newest few stay."""
    path = take_log(root, why)
    if path is not None:
        log(f"the backend's log kept before its container goes: host/logs/{path.name}")
        try:
            trim_logs(root)
        except OSError as e:
            # An older file that cannot be unlinked: the new one is kept all
            # the same, and the update — or its way back — goes on
            log(f"the older kept logs could not be trimmed: {e}")
    return path


def _way_back(root: Path, env: Dict[str, str], moving: dict) -> Tuple[str, str, Optional[bool]]:
    """The release before, its image and its database put back, and the node
    started: each step tried whatever the one before did — a node left down
    answers nobody — but for the first: on files of two releases nothing
    starts, and its database stays as it is for the next try.
    (outcome, what happened, whether the database is back: None, not asked)."""
    problems, restored = [], not moving.get("copy")

    def step(what: str, do) -> bool:
        try:
            do()
            return True
        except (Refusal, OSError, ValueError, subprocess.SubprocessError) as e:
            problems.append(f"{what}: {getattr(e, 'detail', e)}")
            log(f"the way back could not {what}: {getattr(e, 'detail', e)}")
            return False

    step("stop the node", lambda: stop_backend(root, check=False))
    if not step("check the release before out", lambda: _put_back(root, moving)):
        return "failed", ("the node is down: its files are of two releases, and the ones before the update could "
                          f"not be put back ({problems[-1]}). See to that, then restart this machine: the agent "
                          "tries again as it starts"), None
    step("name its image", lambda: set_env(root / ".env", "SAUTIUM_BACKEND_IMAGE", moving["image"]))
    keep_log(root, "undo")
    step("remove the release's container", lambda: compose("rm", "-f", "backend", root=root, check=False))
    if moving.get("tag") and moving["tag"] != moving["image"]:
        step("remove the release's image", lambda: _run(["docker", "image", "rm", moving["tag"]], cwd=root,
                                                         check=False))
    if moving.get("copy"):
        restored = step("put the database back", lambda: _restore(root, env, moving["copy"]))
    try:
        said = _healthy(root)
    except (OSError, subprocess.SubprocessError) as e:
        said = f"{type(e).__name__}: {e}"
    if said is not None:
        return "failed", ("the node is down: the way back's last step, its start, failed — " + said
                          + (f" (before it, it could not {'; '.join(problems)})" if problems else "")), restored
    if problems:
        return "failed", f"the node is back on the release before it, but: {'; '.join(problems)}", restored
    return "undone", ("the node is back on the release before it"
                      + (", its database as it was before the update (the one the release left is kept "
                         "beside it until the next update)" if moving.get("copy") else "")), restored


def _finished(state: dict, root: Path, env: Dict[str, str], moving: dict, now: float) -> str:
    """The release kept: the state saved first — a cut after this point
    leaves nothing to undo — then the copy and the image before dropped."""
    installed = state.get("installed") or {}
    former, former_reference = installed.get("previous"), installed.get("previous_reference")
    state["installed"] = {"name": moving["name"], "commit": moving["to"], "at": now, "image": moving["tag"],
                          "previous": moving["image"], "runs_ok": 0, "reference": moving.get("reference"),
                          "previous_reference": installed.get("reference")}
    pulled = state.get("pulled") or []
    for key in ("update_noop_at", "update_held_at", "update_unpulled_at", "failed_since_installed",
                "update_failed", "moving", "pulled"):
        state.pop(key, None)
    save_state(state, root)
    try:
        _psql(root, env, f'DROP DATABASE IF EXISTS "{moving["copy"]}"')
    except Refusal as e:
        log(f"the database's copy stays beside it until the next update: {e.detail}")
    if former and former not in (moving["tag"], moving["image"]) and former.startswith("sautium-backend:v"):
        docker(root)(["image", "rm", former], 300)
    # An image pulled by digest is not gone when its tag is: its digest
    # still names it. Removed by that too — the release before last's, and
    # any a release that never started here left — unless a kept release
    # runs on it
    kept = (state["installed"]["reference"], state["installed"]["previous_reference"])
    for stale in dict.fromkeys([former_reference, *pulled]):
        if isinstance(stale, str) and "@sha256:" in stale and stale not in kept:
            # A removal that fails or runs out of its time leaves an image
            # behind, never a kept update unanswered
            docker(root)(["image", "rm", stale], 300)
    front = _front_restarted(root, moving["from"], moving["to"])
    return f"moved to Sautium {moving['name'][1:]}" + (f"; {front}" if front else "")


def _go_back(state: dict, root: Path, env: Dict[str, str], moving: dict, now: float,
             why: str) -> Tuple[str, str, Optional[str], Optional[str]]:
    log(f"{moving['name']} {why}: the way back to {moving['from'][:12]}")
    outcome, back, restored = _way_back(root, env, moving)
    state["update_failed"] = {"commit": moving["to"], "at": now}
    if restored:
        state.pop("moving", None)
    else:
        # Not back: the next start of the agent tries again, never leaving
        # the database on the new schema. Where the node runs meanwhile, not
        # sooner than RETRY_BACK; one left down on two releases' files, at once
        moving["from_only"] = True
        moving["back_tried_at"] = now if restored is not None else None
    return outcome, f"Sautium {moving['name'][1:]} {why}: {back}", moving["name"], None


def verb_update(state: dict, now: float, root: Path = None,
                say=None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """C4's update, unattended once the person asked: verify, take the
    image the verified release names by digest — pulled, or already here —
    or build it from a tree git made of that commit where the release names
    none for this install or no registry serves it; stop, copy the
    database, move, start; the way back when the new node or its agent does
    not come up, and whatever stops the update after the node stopped. What
    needs no build is asked before it (_database_ready): a refusal there
    costs no fetch and no build, is not the day's try, drops nothing, and
    leaves the database of a node that was stopped as it was found. A
    machine that cannot build is refused only where it can also not pull —
    after the survey, before anything dear, and that is not the day's try
    either. A release that did not start or build here is not tried again
    for a day, nor is an update that found nothing to do. The outgoing container's log is kept before the
    container goes, and PostgreSQL's lines of .env follow the machine's
    memory — by this body's own table, read before the checkout moves; the
    way back leaves them: they are the machine's, not a release's.

    `say(stage, size=None)` tells the node each stage of STAGES as the
    update enters it, while the node still runs to hear it (B-412); what
    the update measured of the node's time away is kept for the next one's
    expected length (UPDATE_TIMES), and said with every answer."""
    root = root or ROOT
    say = say or (lambda stage, size=None: None)
    if state.get("moving"):
        return "floor", "an update is still being put back; the agent tries again at its next start", None, None
    noop = state.get("update_noop_at")
    if noop is not None and now - noop < UPDATE_NOOP_FLOOR:
        return "floor", "an update found nothing to do less than a day ago", None, None
    held = state.get("update_held_at")
    if held is not None and now - held < HELD_FLOOR:
        return "floor", "an update was refused for the checkout's own files minutes ago", None, None
    unpulled = state.get("update_unpulled_at")
    if unpulled is not None and now - unpulled < HELD_FLOOR:
        return "floor", "the release's image could not be taken minutes ago", None, None
    env = read_env(root / ".env")
    was_up = _database_running(root)
    moving = None
    try:
        try:
            _database_ready(root, env)
        except NoRoom:
            # An image an update that did not finish left may be what took
            # the room: without it, asked once more
            if not _drop_unused(state, root):
                raise
            _database_ready(root, env)
        say("verify")
        found = survey(root)
        state["check_at"] = now
        if not found["offered"]:
            outcome, detail, release = _judged(found)
            state["update_noop_at"] = now
            return ("current" if outcome == "current" else "refused"), detail, release, None
        name, commit = found["offered"]["name"], found["offered"]["commit"]
        tried = state.get("update_failed") or {}
        if tried.get("commit") == commit and now - tried["at"] < UPDATE_NOOP_FLOOR:
            return "floor", (f"Sautium {name[1:]} was tried here less than a day ago and did not get in place "
                             "(its build, its room or its start): a release is tried once a day"), name, None
        if git("status", "--porcelain", "--untracked-files=no", root=root):
            state["update_held_at"] = now
            return "refused", "the checkout has local changes: an update never moves a tree someone edits", name, None
        left = leftovers(root)
        if left:
            state["update_held_at"] = now
            return "refused", ("files git does not know of lie among the code, and would run in every release: "
                               + ", ".join(left[:5]) + (" …" if len(left) > 5 else "")), name, None
        theirs = [str(path.relative_to(root)) for path in
                  _moved_paths(root, head(root), commit, "--diff-filter=A") if os.path.lexists(path)]
        if theirs:
            state["update_held_at"] = now
            return "refused", (f"files git does not know of lie where Sautium {name[1:]} puts its own: "
                               + ", ".join(theirs[:5]) + (" …" if len(theirs) > 5 else "")), name, None
        try:
            _free_checkout(root)
        except Refusal as e:
            state["update_held_at"] = now
            return e.outcome, e.detail, name, None
        try:
            carried = build_args(env)
        except ValueError as e:
            state["update_held_at"] = now
            return "refused", f"{e}: an update builds what .env says the image carries", name, None
        postgres = pg_plan()
        tag = f"sautium-backend:{name}-{commit[:12]}"
        images, planned = release_images(), image_plan(root, commit, env)
        reference, unpulled = None, planned.why
        if planned.kind == "pull":
            reference = images.held(planned, docker(root))
            if reference:
                log(f"{name} runs on an image this machine has: nothing to download")
            else:
                # The image and the copy together, before anything is
                # downloaded: what earlier updates left counts as room
                size, kept, _ = _copy_room(root, env)
                short = room_refusal(planned, root, max(0, int(size * 1.2) - kept))
                if short:
                    return "refused", f"{short}: free some space and ask again. Nothing moved", name, None
                say("download", planned.size)
                reference, unpulled = images.pull(planned, docker(root), anonymous_config(root), log)
        if reference:
            # Remembered before anything can stop the update: an image whose
            # release never starts here is removed when a later one does
            state["pulled"] = [*[held for held in (state.get("pulled") or []) if held != reference][-7:], reference]
            save_state(state, root)
        else:
            # Asked on every road into a build, and never before a pull: a
            # machine that cannot build takes the releases it can download
            tier = machine_tier()
            refusal = tier.image_build_refusal(tier.machine_memory_kib())
            if refusal and planned.kind == "pull":
                state["update_unpulled_at"] = now
                return "refused", (f"Sautium {name[1:]}'s image could not be downloaded ({unpulled}), and "
                                   f"{refusal}: nothing moved. Ask again later"), name, None
            if refusal:
                return "refused", (f"Sautium {name[1:]} has no ready image for this install ({unpulled}), and "
                                   f"{refusal}: this machine takes the next release that has one. Nothing "
                                   "moved"), name, None
            log(f"building {tag} from {name} ({commit}) on this machine: {unpulled}")
            say("build")
            # A build is the heaviest thing a forged request asks for: once a day,
            # whatever ends it
            state["update_failed"] = {"commit": commit, "at": now}
            save_state(state, root)
            archive = subprocess.Popen(["git", "archive", "--format=tar", f"{commit}:backend"], cwd=str(root),
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                # BuildKit, said: the image is laid with COPY --link, which
                # Docker's old builder does not read — a machine without the
                # buildx plugin then fails here in Docker's own words. The
                # label says what the image carries (the setup reads it)
                _run(["docker", "build", "-f", DOCKERFILE, *carried, "--label",
                      f"{images.LABEL_VARIANT}={planned.variant or images.variant(*(env.get(key, '') for _, key in IMAGE_ARGS))}",
                      "-t", tag, "-"], cwd=root, stdin=archive.stdout, timeout=3 * 3600,
                     env={**os.environ, "DOCKER_BUILDKIT": "1"})
            except Exception as e:
                raise Refusal("failed", f"the image of {name} did not build "
                                        f"({getattr(e, 'detail', None) or type(e).__name__}): nothing moved",
                              name) from e
            finally:
                archive.stdout.close()
                archive.wait()
            if archive.returncode != 0:
                return "failed", f"git archive of {name} failed: nothing moved", name, None
        try:
            database_bytes = _room_for_copy(root, env)
        except NoRoom as e:
            # The image took the room the copy needs (the two were sized
            # together before the pull; the sizes are estimates). Left there
            # it would refuse every later request at its first question: it
            # goes again, unless a kept release runs on it — and the same
            # request is not a download every time it is asked
            if reference and _drop_unused(state, root, only=reference):
                state["update_unpulled_at"] = now
                raise NoRoom("refused", f"{e.detail} — with the release's image here there was no room left "
                                        "for the copy, so the image was removed again", name) from e
            if not reference:
                # Built by this run: its name goes, so no image stays that
                # nothing records (its layers stay in Docker's build cache,
                # which is the person's to prune)
                docker(root)(["image", "rm", tag], 300)
                left = "stays under its name" if _there(docker(root), tag) is not False else "was removed again"
                raise NoRoom("refused", f"{e.detail} — the image built for {name} {left}; what its build left "
                                        "in Docker's cache is freed by `docker builder prune`", name) from e
            raise
        _clear_copies(root, env)
        if reference:
            # The name every later step uses — given last, so nothing that
            # stops the update before this point leaves a name on the image
            _run(["docker", "tag", reference, tag], cwd=root)
        # Kept before the node stops: a run that dies past this point (power,
        # a kill) is finished or undone by the next start of the agent
        moving = state["moving"] = {"from": head(root), "image": image_of(root), "to": commit, "name": name,
                                    "tag": tag, "copy": None, "reference": reference}
        save_state(state, root)
    finally:
        if moving is None and not was_up:
            # Nothing moved: a node that was stopped whole stays so
            compose("stop", "postgres", root=root, check=False)
    healthy, why = False, None
    times = state.setdefault(UPDATE_TIMES, {})
    try:
        say("stop")
        log("stopping the node, then the copy of its database")
        # Lengths on the monotonic clock: a Pi with no RTC steps its wall
        # clock at boot, never this one
        stopping = time.monotonic()
        stop_backend(root)
        keep_log(root, "update")
        copying = time.monotonic()
        moving["copy"] = _snapshot(root, env)
        copied = time.monotonic()
        times.update(copied_bytes=database_bytes, copy_seconds=round(copied - copying, 1))
        save_state(state, root)
        log(f"the database's copy ({database_bytes >> 20} MB) took {copied - copying:.0f} s")
        log(f"moving the checkout to {name} and starting it")
        _checkout(root, moving, commit)
        set_env(root / ".env", "SAUTIUM_BACKEND_IMAGE", tag)
        changed, removed = apply_env(root / ".env", postgres)
        if changed or removed:
            log(".env follows this machine's memory: " + ", ".join(
                [f"{key}={postgres[key]}" for key in changed] + [f"{key} removed" for key in removed]))
        starting = time.monotonic()
        said = _healthy(root)
        if said is not None:
            # A start that failed ran out its wait: it measures no start
            why = f"did not come up healthy ({said})"
        else:
            # Nor does one followed past it: a one-time step's time is not the next update's
            if time.monotonic() - starting < START_WAIT:
                times["restart_seconds"] = round(copying - stopping + time.monotonic() - copied, 1)
            if _body_answers(root):
                healthy = True
            else:
                why = "came up, but its host agent does not start"
    except Exception as e:                # whatever stopped it, the way back below runs
        why = f"could not be put in place ({getattr(e, 'detail', None) or f'{type(e).__name__}: {e}'})"
        log(f"the update stopped: {why}")
    if healthy:
        return "updated", _finished(state, root, env, moving, now), name, None
    return _go_back(state, root, env, moving, now, why)


def build_args(env: Dict[str, str]) -> List[str]:
    """`--build-arg` for each choice .env records of what the image carries; a
    key it does not hold is the Dockerfile's own default."""
    args = []
    for arg, key in IMAGE_ARGS:
        value = env.get(key, "")
        if value not in ("", "0", "1"):
            raise ValueError(f"{key} in .env is neither 0 nor 1")
        if value:
            args += ["--build-arg", f"{arg}={value}"]
    return args


class NotReady(Exception):
    """Docker or the database is not up yet: the agent's boot unit starts the
    body again shortly."""


def resume(state: dict, now: float, root: Path = None) -> Optional[Tuple[str, str, Optional[str], Optional[str]]]:
    """An update a run did not finish — the machine lost power, the agent was
    killed, the unit's time ran out — finished at the next start of the agent
    (the boot unit starts it at boot too): kept when the checkout had moved
    and the release is up and its agent answers, else taken back. Its answer,
    or None. Nothing is touched until the database is up."""
    moving = state.get("moving")
    if not moving:
        return None
    root = root or ROOT
    if moving.get("back_tried_at") is not None and now - moving["back_tried_at"] < RETRY_BACK:
        return None
    if not _database_up(root):
        raise NotReady("the database's container is not up")
    if _left_locks(root) and _gits_at(root):
        raise NotReady("a git is still at work in the checkout")
    env = read_env(root / ".env")
    moved = (not moving.get("from_only") and image_of(root) == moving["tag"]
             and git("rev-parse", "--verify", "HEAD", root=root) == moving["to"])
    if moved and _healthy(root) is None and _body_answers(root):
        log(f"an update to {moving['name']} did not finish its run, and the release is up: kept")
        return "updated", "the update finished at the agent's next start: " + \
            _finished(state, root, env, moving, now), moving["name"], None
    return _go_back(state, root, env, moving, now, "did not finish")


def _scrub(text: str) -> str:
    return STANDING_SETUP_CODE.sub(SCRUBBED, text)


def _tail_cut(text: str, limit: int) -> str:
    """The last `limit` bytes of a text, from a line's start."""
    data = text.encode()
    if len(data) <= limit:
        return text
    return data[-limit:].split(b"\n", 1)[-1].decode("utf-8", "ignore")


def report_json(sections: Dict[str, str], made_at: float) -> str:
    """The report as it is answered: every log section cut to its tail until
    the whole fits REPORT_MAX — never the JSON itself cut."""
    limit = SECTION_MAX
    while True:
        cut = {name: (_tail_cut(text, limit) if name in LOG_SECTIONS else text)
               for name, text in sections.items()}
        report = json.dumps({"v": REPORT_FORMAT, "made_at": int(made_at), "sections": cut},
                            ensure_ascii=False)
        if len(report.encode()) <= REPORT_MAX or limit < 1024:
            return report
        limit //= 2


def verb_diagnostics(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """F2's table: what the two containers logged, the power, the disk, the
    versions, the board, the containers' restarts — no journal, no kernel log,
    no file listing — and the newest log kept of a backend container that is
    gone (keep_log). The report is JSON by section (REPORT_FORMAT)."""
    root = root or ROOT
    last = state.get("diagnostics_at")
    if last is not None and now - last < DIAGNOSTICS_FLOOR:
        return "floor", f"made {int(now - last)} s ago; at most once in ten minutes", None, None
    state["diagnostics_at"] = now
    sections: Dict[str, str] = {}

    def section(title: str, args: List[str], timeout: int = 60) -> None:
        try:
            r = _run(args, cwd=root, timeout=timeout, check=False)
            body = (r.stdout or b"") + (r.stderr or b"")
            sections[title] = _scrub(body.decode("utf-8", "replace").rstrip())
        except (OSError, subprocess.TimeoutExpired) as e:
            sections[title] = f"(not read: {e})"

    section("versions", ["sh", "-c", "uname -srm; docker version --format "
                                     "'docker {{.Server.Version}}'; docker compose version --short; "
                                     ". /etc/os-release && echo \"$PRETTY_NAME\""])
    try:
        sections["board"] = BOARD_MODEL.read_bytes()[:256].rstrip(b"\0\n").decode("utf-8", "replace")
    except OSError:
        sections["board"] = "(no device tree here)"
    section("power", ["sh", "-c", "command -v vcgencmd >/dev/null && vcgencmd get_throttled "
                                  "|| echo 'no vcgencmd here'"])
    section("disk", ["sh", "-c", f"df -h {shlex.quote(str(root))} \"$(docker info --format "
                                 "'{{.DockerRootDir}}')\""])
    section("containers", [*compose_cmd(root), "ps", "--all"])
    kept = kept_logs(root)
    sections["containers"] += "\nkept logs: " + (", ".join(
        f"{path.name} {path.lstat().st_size // 1024} KiB" for path in kept) or "none")
    section("restarts", ["docker", "inspect", "--format",
                         "{{.Name}} restarts={{.RestartCount}} oom_killed={{.State.OOMKilled}} "
                         "exit={{.State.ExitCode}} started={{.State.StartedAt}}", BACKEND, POSTGRES])
    section("log: backend", [*compose_cmd(root), "logs", "--no-color", "--tail", str(LOG_TAIL), "backend"])
    if kept:
        text = (_read_bounded(kept[0], 2 * KEPT_MAX) or b"").decode("utf-8", "replace")
        sections["log: backend before the last update"] = "\n".join(
            [f"(host/logs/{kept[0].name})", *text.splitlines()[-LOG_TAIL:]])
    section("log: postgres", [*compose_cmd(root), "logs", "--no-color", "--tail", str(LOG_TAIL), "postgres"])
    section("log: the host agent", ["tail", "-n", str(LOG_TAIL), str(host_dir(root) / "agent.log")])
    return "done", "diagnostics made on the machine", None, report_json(sections, now)


# -- HQPlayer on this machine (HQP-SERVICE-1) ------------------------------------
#
# One unit the HOST names, never the node: ./host/hqplayer.json, written by the
# console setup (`./sautium hqplayer`) — the unit it made or the person's own
# it adopted, HQPlayer's binary, its folder and its .conf. Every verb reads
# the record, asks systemd whether that unit still runs that binary, and only
# then acts. The settings HQPlayer's control does not reach are written to its
# files with HQPlayer stopped, from an allowlist of keys and values — the
# value carried in the request's own name, so the node still says names alone.

HQP_RECORD = "hqplayer.json"
HQP_RECORD_MAX = 4096
HQP_PORT = 4321
HQP_BINARY = re.compile(r"/[A-Za-z0-9._/+-]*/hqplayer[56]desktop")
HQP_UNIT = re.compile(r"[A-Za-z0-9@._-]{1,120}\.service")
# A stop, a restart or a setting is a restart of the person's HQPlayer: not
# again within this of the last one (a node that floods them restarts
# HQPlayer twice a minute at most)
HQP_ACT_FLOOR = 30
HQP_LOOK_FLOOR = 5
# HQPlayer opens its control port some seconds after its start (PI-HQP-1
# §11.5) and says nothing when it is up: the one bounded wait of the agent's,
# a connect tried at a growing interval until this
HQP_ANSWER_WAIT = 20
# HQPlayer 6.3 asks about a conflicting combination in a box on its own screen and answers nobody meanwhile (its
# control port closed: HQP-HERE-2 § 2.5) — on a machine with no screen, until someone attaches one
HQP_SILENT = (f"HQPlayer did not answer within {HQP_ANSWER_WAIT} s — it may be waiting on a question on its own "
              "screen")
HQP_SETTINGS_MAX = 1024 * 1024
HQP_COPIES = 3
# One request a batch (HQP-HERE-2 O1): `hqplayer-set` and `.<key>.<value>` for each setting of it — one fixed grammar,
# a key of lower-case letters, digits and `-`, a value of letters, digits, `_` and `-` (HQP-SERVICE-1 §9, Q2), at most
# HQP_SET_MAX bytes. The node makes the name in one open, so a drain sees a batch whole or not at all — one that comes
# while a run drains waits for the next run; the name is the request, never a file's content. The batches one run
# takes are one write, refused together on any pair the allowlist refuses
HQP_SET_NAME = re.compile(r"hqplayer-set(?:\.[a-z][a-z0-9-]{0,23}\.[A-Za-z0-9_-]{1,32})+")
HQP_SET_MAX = 240
ALSA_CARDS = Path("/proc/asound/cards")
ALSA_CARD_LINE = re.compile(r"\s*(\d+)\s+\[([A-Za-z0-9_]{1,15})\s*\]:\s*(.*)")
ALSA_DEVICE = re.compile(r"hw:CARD=([A-Za-z0-9_]{1,15}),DEV=(\d{1,2})")


# The start settings (B-305 item 1): settings.xml's <defaults>, the selection HQPlayer starts with — each a value of
# HQPlayer's own lists as it keeps them (the item's `value`, not its place: H1, proved on the lab, HQP-HERE-2 § 2.2),
# a rate in Hz, the mode -1 [source] / 0 PCM / 1 SDM. The node reads them off HQPlayer's lists; the agent takes only
# these bounded forms.
HQP_START = {
    "start-mode": ("mode", r"-1|0|1"),
    "start-filter": ("filter", r"[0-9]{1,3}"),
    "start-filter1x": ("filter1x", r"[0-9]{1,3}"),
    "start-dither": ("dither", r"[0-9]{1,3}"),
    "start-samplerate": ("samplerate", r"[1-9][0-9]{4,6}"),
    "start-oversampling": ("oversampling", r"[0-9]{1,3}"),
    "start-oversampling1x": ("oversampling1x", r"[0-9]{1,3}"),
    "start-modulator": ("modulator", r"[0-9]{1,3}"),
    "start-bitrate": ("bitrate", r"[1-9][0-9]{6,8}"),
}

# The element of the output backend HQPlayer uses (`engine@type`: alsa,
# network, …): its DAC bits, DSD packing, buffer and 48k DSD are kept per
# backend, as its window shows them for the one selected
OUTPUT = "@output"


class _Edit:
    """One attribute of one element of settings.xml, or one key of a section
    of the .conf, as the file holds it."""

    def __init__(self, file: str, element: str, attribute: str, value: str, may_add: bool = False):
        self.file, self.element, self.attribute, self.value = file, element, attribute, value
        # an attribute the element may not hold yet, added to it: <defaults> keeps only what a window once saved (a
        # Pi's: bitrate, filter, mode, samplerate), and HQPlayer reads each it knows (HQP-HERE-2 § 2.2)
        self.may_add = may_add


def _flag(file: str, element: str, attribute: str, on: str = "1", off: str = "0"):
    return {"on": [_Edit(file, element, attribute, on)], "off": [_Edit(file, element, attribute, off)]}


def _element(text: str, element: str) -> Optional[str]:
    """The element an edit names, OUTPUT resolved against `text`'s own
    `engine@type`; None where that is not one of HQPlayer's backend names."""
    if element != OUTPUT:
        return element
    kind = _xml_value(text, "engine", "type")
    return kind if kind is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,15}", kind) else None


# The allowlist: a key → its values → what each writes. Nothing of volume
# (its ceiling raised could hurt ears or speakers — §9 Q7); the device only
# among the cards this machine has (_device_edits). The node's own copy of
# the keys and values is host_channel.HQP_SETTINGS (a test holds the two
# together).
#
# Each key is a control of HQPlayer Desktop's Settings dialog (manual 6.2.0
# § 4; HQP-HERE-2 § 0.4 lists every control, in or out, with its reason),
# its values as the window offers them.
HQP_SETTINGS = {
    # Outputs › Adaptive rate, a three-state box: (adaptive_rate, auto_family)
    "auto-family": {"on": [_Edit("xml", "engine", "adaptive_rate", "1"), _Edit("xml", "engine", "auto_family", "1")],
                    "grayed": [_Edit("xml", "engine", "adaptive_rate", "1"),
                               _Edit("xml", "engine", "auto_family", "0")],
                    "off": [_Edit("xml", "engine", "adaptive_rate", "0"), _Edit("xml", "engine", "auto_family", "0")]},
    "dsd-48k": _flag("xml", OUTPUT, "any_dsd"),
    "sdm-pack": {"none": [_Edit("xml", OUTPUT, "pack_sdm", "0")], "dop": [_Edit("xml", OUTPUT, "pack_sdm", "1")]},
    "buffer-time": {ms: [_Edit("xml", OUTPUT, "period_time", ms)]
                    for ms in ("0", "1", "2", "5", "10", "20", "50", "100", "250")},
    # a three-state box, as the window draws 0, 1 and 2 (HQP-HERE-2 § 2.5)
    "short-buffer": {"off": [_Edit("xml", "engine", "short_buffer", "0")],
                     "grayed": [_Edit("xml", "engine", "short_buffer", "1")],
                     "on": [_Edit("xml", "engine", "short_buffer", "2")]},
    "quick-pause": _flag("xml", "engine", "quick_pause"),
    "dsd-6db": _flag("xml", "engine", "dsd_6db"),
    "direct-sdm": _flag("xml", "engine", "direct_sdm"),
    "multicore": _flag("xml", "engine", "multicore"),
    "blocks": {n: [_Edit("xml", "engine", "nblocks", n)] for n in map(str, range(17))},
    "log": _flag("xml", "log", "enabled"),
    "network": _flag("conf", "MainWindow", "network", "true", "false"),
    # the window's range: Default (0), 8 … 32 — 20 for an R2R DAC such as Holo Audio's Cyan (manual 5.7.3)
    "dac-bits": {bits: [_Edit("xml", OUTPUT, "dac_bits", bits)] for bits in ("0", *map(str, range(8, 33)))},
    "alsa-device": None,            # a card of this machine's: _device_edits
}


def hqp_record(root: Path = None) -> Optional[dict]:
    """The host's record of HQPlayer here, or None where the setup made none.
    Its fields as the setup wrote them, checked for form: a unit's name, an
    absolute binary of HQPlayer's, absolute folders."""
    raw = _read_bounded(host_dir(root) / HQP_RECORD, HQP_RECORD_MAX)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        raise Refusal("refused", "host/hqplayer.json is not the setup's: "
                                 f"run {console_command('hqplayer', root)} again")
    if (not isinstance(record, dict) or not HQP_UNIT.fullmatch(str(record.get("unit", "")))
            or not HQP_BINARY.fullmatch(str(record.get("binary", "")))
            or not str(record.get("folder", "")).startswith("/")
            or not str(record.get("conf", "")).startswith("/")):
        raise Refusal("refused", "host/hqplayer.json is not the setup's: "
                                 f"run {console_command('hqplayer', root)} again")
    return record


def _systemctl(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return _run(["systemctl", "--user", *args], timeout=timeout, check=False)


def hqp_show(unit: str) -> Dict[str, str]:
    """systemd's word on the unit: the properties a verb reads."""
    out = _systemctl("show", unit, "--property=LoadState,FragmentPath,ExecStart,ActiveState,SubState,"
                                   "Result,ExecMainStatus,UnitFileState").stdout.decode("utf-8", "replace")
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _runs(show: Dict[str, str], binary: str) -> bool:
    """The unit's ExecStart (`{ path=… ; argv[]=… ; }`) runs `binary`: as
    its program, or as a word of its command line — a unit that wraps
    HQPlayer (xvfb-run, env) runs it too."""
    exec_start = show.get("ExecStart", "")
    path = re.search(r"\bpath=(\S+)", exec_start)
    argv = re.search(r"\bargv\[\]=([^;]*)", exec_start)
    return (path is not None and path.group(1) == binary) or (argv is not None and binary in argv.group(1).split())


def _checked_unit(record: dict, root: Path = None) -> Dict[str, str]:
    """The recorded unit as systemd has it — refused unless it is loaded in
    this user's manager and runs the recorded HQPlayer."""
    show = hqp_show(record["unit"])
    if show.get("LoadState") != "loaded":
        raise Refusal("refused", f"the unit {record['unit']} is not there any more: "
                                 f"run {console_command('hqplayer', root)} again")
    if not _runs(show, record["binary"]):
        raise Refusal("refused", f"the unit {record['unit']} no longer runs {record['binary']}: "
                                 f"run {console_command('hqplayer', root)} again")
    if not Path(record["binary"]).is_file():
        raise Refusal("refused", f"HQPlayer is not installed any more ({record['binary']} is gone)")
    return show


def alsa_cards(path: Optional[Path] = None) -> List[Dict[str, str]]:
    """This machine's sound cards, by the kernel's list: id and name."""
    path = path or ALSA_CARDS
    raw = _read_bounded(path, 64 * 1024) if path.exists() else None
    cards = []
    for line in (raw or b"").decode("utf-8", "replace").splitlines():
        m = ALSA_CARD_LINE.match(line)
        if m:
            cards.append({"id": m.group(2), "name": m.group(3).strip()[:80]})
    return cards


def _start_tag(text: str, element: str) -> Optional[re.Match]:
    """The one start tag of `element` in settings.xml, or None when there is
    not exactly one."""
    found = list(re.finditer(rf"<{re.escape(element)}(?=[\s/>])[^>]*>", text))
    return found[0] if len(found) == 1 else None


def _xml_value(text: str, element: str, attribute: str) -> Optional[str]:
    tag = _start_tag(text, element)
    if tag is None:
        return None
    found = re.findall(rf'\s{re.escape(attribute)}="([^"<>&]*)"', tag.group(0))
    return found[0] if len(found) == 1 else None


def _conf_span(text: str, section: str, key: str) -> Optional[Tuple[int, int]]:
    """Where the value of `key` in `[section]` of the .conf lies, or None
    unless it is there exactly once."""
    spans, current = [], None
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
        elif current == section and line.split("=", 1)[0].strip() == key and "=" in line:
            start = pos + line.index("=") + 1
            end = pos + len(line.rstrip("\r\n"))
            spans.append((start, end))
        pos += len(line)
    return spans[0] if len(spans) == 1 else None


def _conf_value(text: str, section: str, key: str) -> Optional[str]:
    span = _conf_span(text, section, key)
    return text[span[0]:span[1]].strip() if span else None


def _read_text(path: Path) -> Optional[str]:
    raw = _read_bounded(path, HQP_SETTINGS_MAX)
    return None if raw is None else raw.decode("utf-8", "surrogateescape")


def hqp_settings(record: dict) -> Dict[str, Optional[str]]:
    """Each allowlisted key as HQPlayer's files hold it now, by the
    allowlist's own words (`on`, `off`, a value), None where the files do
    not say it in one of them."""
    xml = _read_text(Path(record["folder"]) / "settings.xml") or ""
    conf = _read_text(Path(record["conf"])) or ""
    found: Dict[str, Optional[str]] = {}
    for key, values in HQP_SETTINGS.items():
        if values is None:
            continue
        found[key] = None
        for value, edits in values.items():
            held = [(_xml_value(xml, _element(xml, e.element) or "", e.attribute) if e.file == "xml"
                     else _conf_value(conf, e.element, e.attribute)) for e in edits]
            if all(h == e.value for h, e in zip(held, edits)):
                found[key] = value
                break
    device = _xml_value(xml, "alsa", "device")
    m = ALSA_DEVICE.fullmatch(device or "")
    found["alsa-device"] = f"{m.group(1)}-{m.group(2)}" if m else None
    found["output"] = _xml_value(xml, "engine", "type")
    # Read, never written: the node's benchmark keeps its runs under it
    found["cuda"] = _xml_value(xml, "engine", "cuda")
    for key, (attribute, _) in HQP_START.items():
        found[key] = _xml_value(xml, "defaults", attribute)
    return found


def hqp_answers(port: int = HQP_PORT, wait: float = 4.0) -> bool:
    """HQPlayer on this machine answers a GetInfo naming a product within
    `wait` seconds — on loopback, the agent's own socket."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=min(wait, 2.0)) as sock:
            sock.settimeout(wait)
            sock.sendall(b"<GetInfo />")
            data = b""
            deadline = time.monotonic() + wait
            while b"\n" not in data and len(data) < 4096 and time.monotonic() < deadline:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return False
    return b"<GetInfo" in data and b'product="' in data


def hqp_wait_answering(port: int = HQP_PORT, limit: float = HQP_ANSWER_WAIT, sleep=time.sleep) -> bool:
    """After a start: HQPlayer answers within `limit` seconds. It says
    nothing when its port opens, so a connect is tried again at a growing
    interval — bounded, and only here."""
    deadline, gap = time.monotonic() + limit, 0.25
    while True:
        if hqp_answers(port, wait=min(4.0, max(0.5, deadline - time.monotonic()))):
            return True
        if time.monotonic() + gap > deadline:
            return False
        sleep(gap)
        gap = min(gap * 2, 4.0)


def hqp_state(root: Path = None, answering: Optional[bool] = None) -> str:
    """What the node is told of HQPlayer here, as the answer's report (JSON,
    bounded — host_channel.read_hqplayer reads it): the package, the unit
    and its state, whether it answered (when the verb asked), the cards, the
    allowlisted settings."""
    state: Dict[str, object] = {"v": 1, "at": round(time.time(), 3), "answering": answering,
                                "cards": alsa_cards()[:16]}
    record = hqp_record(root)
    state["binary"] = next((str(p) for p in (Path("/usr/bin/hqplayer6desktop"), Path("/usr/bin/hqplayer5desktop"))
                            if p.is_file()), None)
    if record is None:
        state["unit"] = None
        return json.dumps(state)
    show = hqp_show(record["unit"])
    state["unit"] = {"name": record["unit"], "made": bool(record.get("made")),
                     "loaded": show.get("LoadState") == "loaded",
                     "runs_hqplayer": _runs(show, record["binary"]),
                     "active": show.get("ActiveState", ""), "sub": show.get("SubState", ""),
                     "result": show.get("Result", ""), "boot": show.get("UnitFileState", "")}
    state["settings"] = hqp_settings(record)
    return json.dumps(state)


def _hqp_floor(state: dict, now: float) -> Optional[str]:
    last = state.get("hqplayer_act_at")
    if last is not None and now - last < HQP_ACT_FLOOR:
        return f"HQPlayer was stopped or restarted {int(now - last)} s ago; at most once in {HQP_ACT_FLOOR} s"
    return None


def _hqp_unit_or_refuse(root: Path) -> Tuple[dict, Dict[str, str]]:
    record = hqp_record(root)
    if record is None:
        raise Refusal("refused", "Sautium does not know how HQPlayer runs here: "
                                 f"run {console_command('hqplayer', root)}")
    return record, _checked_unit(record, root)


def _hqp_said(show: Dict[str, str]) -> str:
    return (f"{show.get('ActiveState', '?')} ({show.get('SubState', '?')}, "
            f"result {show.get('Result', '?')}, exit {show.get('ExecMainStatus', '?')})")


def verb_hqplayer(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """A look: HQPlayer's state as the host sees it, nothing done."""
    last = state.get("hqplayer_look_at")
    if last is not None and now - last < HQP_LOOK_FLOOR:
        return "floor", f"looked {int(now - last)} s ago", None, _hqp_state_or_none("hqplayer", root)
    state["hqplayer_look_at"] = now
    return "done", "HQPlayer here, as the host sees it", None, hqp_state(root)


def _hqp_act(action: str, state: dict, now: float, root: Path) -> Tuple[str, str, Optional[str], Optional[str]]:
    root = root or ROOT
    record, show = _hqp_unit_or_refuse(root)
    ran = show.get("ActiveState") == "active"
    if action != "start":
        floor = _hqp_floor(state, now)
        if floor:
            return "floor", floor, None, _hqp_state_or_none("hqplayer", root)
        state["hqplayer_act_at"] = now
    done = _systemctl(action, record["unit"], timeout=300)
    after = hqp_show(record["unit"])
    if done.returncode != 0:
        err = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return "failed", (f"systemctl {action} {record['unit']}: {err[-1] if err else 'exit ' + str(done.returncode)}"
                          f"; now {_hqp_said(after)}")[:DETAIL_MAX], None, _hqp_state_or_none("hqplayer", root)
    answering = None
    if action in ("start", "restart") and after.get("ActiveState") == "active":
        answering = hqp_wait_answering()
    said = f"{action}: {record['unit']} {_hqp_said(after)}"
    if answering is not None:
        said += "; HQPlayer answers" if answering else f"; {HQP_SILENT}"
    # only an HQPlayer that ran has exited
    wrote = state.pop("hqplayer_wrote", None) if action in ("stop", "restart") and ran else None
    if wrote:
        # HQPlayer writes its files at its exit: the first exit after a write says what it kept of it
        held = hqp_settings(record)
        lost = [f"{key} {value} (now {held.get(key)})" for key, value in wrote.items() if held.get(key) != value]
        said += f"; its exit did not keep {', '.join(lost)}" if lost else "; its exit kept what was written"
    return "done", said[:DETAIL_MAX], None, _hqp_state_or_none("hqplayer", root, answering)


def verb_hqplayer_start(state: dict, now: float, root: Path = None):
    return _hqp_act("start", state, now, root)


def verb_hqplayer_stop(state: dict, now: float, root: Path = None):
    return _hqp_act("stop", state, now, root)


def verb_hqplayer_restart(state: dict, now: float, root: Path = None):
    return _hqp_act("restart", state, now, root)


def _device_edits(value: str) -> List[_Edit]:
    """`alsa-device.<id>-<dev>`: a card this machine has, by its id — the
    output made ALSA's and its device that card's by NAME, which survives
    the card's number moving."""
    m = re.fullmatch(r"([A-Za-z0-9_]{1,15})-(\d{1,2})", value)
    if m is None or m.group(1) not in {card["id"] for card in alsa_cards()}:
        raise Refusal("refused", f"no sound card {value.rsplit('-', 1)[0]!r} on this machine")
    return [_Edit("xml", "engine", "type", "alsa"),
            _Edit("xml", "alsa", "device", f"hw:CARD={m.group(1)},DEV={m.group(2)}")]


def hqp_conflicts(xml: str) -> List[str]:
    """The combinations of settings.xml HQPlayer 6.3 warns about in a box on its own screen, in words. Seen on the lab
    (HQP-HERE-2 § 2.5): Adaptive rate on, SDM the default mode, the output's 48k DSD off — "may lead to 48k source
    rate family being unplayable". Held as that one observation states it, adaptive's family switch aside."""
    # an output's 48k DSD not said "1" (absent, or no output named) is taken as off: the box is the cost of a guess
    element = _element(xml, OUTPUT)
    if (_xml_value(xml, "engine", "adaptive_rate") == "1" and _xml_value(xml, "defaults", "mode") == "1"
            and (element is None or _xml_value(xml, element, "any_dsd") != "1")):
        return ["Adaptive rate with SDM as the default mode and 48k DSD off — HQPlayer warns that 48k sources may "
                "then be unplayable"]
    return []


def hqp_edits(names: List[str]) -> List[Tuple[str, str, List[_Edit]]]:
    """The asked names as edits — the whole batch refused on any name the
    allowlist does not know, a value it does not take, or one key asked
    twice."""
    pairs = []
    for name in names:
        if len(name.encode()) > HQP_SET_MAX or not HQP_SET_NAME.fullmatch(name):
            raise Refusal("refused", f"no request of HQPlayer's settings: {name[:64]!r}")
        # keys and values hold no dot: the name's parts alternate
        parts = name.split(".")[1:]
        pairs += zip(parts[::2], parts[1::2])
    out, seen = [], set()
    for key, value in sorted(pairs):
        if key not in HQP_SETTINGS and key not in HQP_START:
            raise Refusal("refused", f"no such setting of HQPlayer's: {key!r}")
        if key in seen:
            raise Refusal("refused", f"{key} asked twice at once")
        seen.add(key)
        if key == "alsa-device":
            edits = _device_edits(value)
        elif key in HQP_START:
            attribute, form = HQP_START[key]
            if not re.fullmatch(form, value):
                raise Refusal("refused", f"{key} takes a value of HQPlayer's lists, not {value!r}")
            edits = [_Edit("xml", "defaults", attribute, value, may_add=True)]
        else:
            edits = (HQP_SETTINGS[key] or {}).get(value)
            if edits is None:
                raise Refusal("refused", f"{key} takes {', '.join(HQP_SETTINGS[key])}, not {value!r}")
        out.append((key, value, edits))
    return out


def _apply(text: str, file: str, edits: List[_Edit]) -> str:
    """`text` with each edit of `file` made in place — every other byte as it
    was. An element or attribute not found exactly once is a refusal: this
    HQPlayer keeps that setting elsewhere, or not at all."""
    for e in (e for e in edits if e.file == file):
        if file == "xml":
            element = _element(text, e.element)
            tag = _start_tag(text, element) if element else None
            found = list(re.finditer(rf'(\s{re.escape(e.attribute)}=")([^"<>&]*)(")', tag.group(0))) if tag else []
            if tag and not found and e.may_add:
                end = tag.end() - (2 if tag.group(0).endswith("/>") else 1)
                text = text[:end] + f' {e.attribute}="{e.value}"' + text[end:]
                continue
            if len(found) != 1:
                raise Refusal("refused", f"this HQPlayer does not keep {element or 'its output'}@{e.attribute} "
                                         "in settings.xml")
            start = tag.start() + found[0].start(2)
            text = text[:start] + e.value + text[tag.start() + found[0].end(2):]
        else:
            span = _conf_span(text, e.element, e.attribute)
            if span is None:
                raise Refusal("refused", f"this HQPlayer does not keep [{e.element}] {e.attribute} in its .conf")
            text = text[:span[0]] + e.value + text[span[1]:]
    return text


def _replace_keeping_mode(path: Path, text: str) -> None:
    """HQPlayer's file replaced whole by one rename, its own mode kept (the
    person's unit makes them private: UMask 0077)."""
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    tmp = path.with_name(f".{path.name}.sautium-{os.getpid()}")
    try:
        tmp.unlink()            # one an earlier run of this pid left
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _keep_copy(path: Path, stamp: str) -> None:
    """A copy of HQPlayer's file beside it before an edit, the newest
    HQP_COPIES kept."""
    copy = path.with_name(f"{path.name}.sautium-{stamp}")
    _write_private(copy, _read_bounded(path, HQP_SETTINGS_MAX) or b"", stat.S_IMODE(os.lstat(path).st_mode))
    copies = sorted(path.parent.glob(f"{glob_escape(path.name)}.sautium-*"))
    for old in copies[:-HQP_COPIES]:
        old.unlink()


def glob_escape(name: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", name)


def _wrote(state: dict, edits) -> None:
    """What a write left for HQPlayer's next exit to keep, beside what earlier writes left unchecked: the next Stop
    or Restart the agent makes reads them all back (_hqp_act)."""
    state["hqplayer_wrote"] = {**state.get("hqplayer_wrote", {}), **{key: value for key, value, _ in edits}}


def verb_hqplayer_set(state: dict, now: float, root: Path = None,
                      names: Optional[List[str]] = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """The asked settings written to HQPlayer's files, HQPlayer stopped first
    (so no exit of its writes over them), a copy of each file kept, started
    again and read back; a start that fails or does not answer puts the
    copies back and starts it again."""
    root = root or ROOT
    edits = hqp_edits(names or [])
    if not edits:
        raise Refusal("refused", "no setting asked")
    record, _show = _hqp_unit_or_refuse(root)
    floor = _hqp_floor(state, now)
    if floor:
        return "floor", floor, None, _hqp_state_or_none("hqplayer", root)
    files = {"xml": Path(record["folder"]) / "settings.xml", "conf": Path(record["conf"])}
    wanted = [e for _, _, es in edits for e in es]
    used = sorted({e.file for e in wanted})

    said = ", ".join(f"{key} {value}" for key, value, _ in edits)

    def edited() -> Dict[str, Tuple[str, str]]:
        texts = {}
        for file in used:
            text = _read_text(files[file])
            if text is None:
                raise Refusal("refused", f"{files[file]} is not there")
            texts[file] = (text, _apply(text, file, wanted))
            # never a combination HQPlayer would stop on to ask about: a screenless machine could not answer it
            made = [c for c in hqp_conflicts(texts[file][1]) if c not in hqp_conflicts(text)] if file == "xml" else []
            if made:
                raise Refusal("refused", f"{said} would make a combination HQPlayer stops to ask about: {made[0]}")
        return texts

    if all(before == after for before, after in edited().values()):     # every refusal before anything stops
        return "done", f"HQPlayer holds {said} already", None, _hqp_state_or_none("hqplayer", root)
    was_active = hqp_show(record["unit"]).get("ActiveState") == "active"
    if not was_active:
        # Stopped by the person (or never started): written, and taken at
        # its next start — a setting never starts an HQPlayer someone stopped
        texts = edited()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        for file, (before, after) in texts.items():
            if before != after:
                _keep_copy(files[file], stamp)
                _replace_keeping_mode(files[file], after)
        held = hqp_settings(record)
        if all(held.get(key) == value for key, value, _ in edits):
            _wrote(state, edits)
            return "done", f"{said} written; HQPlayer is stopped and takes it at its next start", None, \
                _hqp_state_or_none("hqplayer", root)
        return "failed", f"{said} did not read back from HQPlayer's files", None, _hqp_state_or_none("hqplayer", root)
    state["hqplayer_act_at"] = now

    def stop() -> bool:
        done = _systemctl("stop", record["unit"], timeout=300)
        return done.returncode == 0 and hqp_show(record["unit"]).get("ActiveState") in ("inactive", "failed")

    if not stop():
        return "failed", f"HQPlayer did not stop ({_hqp_said(hqp_show(record['unit']))}): nothing written", \
            None, _hqp_state_or_none("hqplayer", root)
    # Read once HQPlayer is stopped: what its exit wrote is what is edited
    try:
        texts = edited()
    except Refusal as r:
        # What HQPlayer's exit wrote no longer takes the edit: nothing
        # written, HQPlayer started again — a restart all the same
        _systemctl("start", record["unit"], timeout=300)
        answering = hqp_wait_answering()
        return "failed", f"{r.detail} (read once HQPlayer stopped): nothing written, HQPlayer started again", \
            None, _hqp_state_or_none("hqplayer", root, answering)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    for file, (before, after) in texts.items():
        if before != after:
            _keep_copy(files[file], stamp)
            _replace_keeping_mode(files[file], after)
    started = _systemctl("start", record["unit"], timeout=300)
    answering = started.returncode == 0 and hqp_show(record["unit"]).get("ActiveState") == "active" \
        and hqp_wait_answering()
    held = hqp_settings(record)
    if answering and all(held.get(key) == value for key, value, _ in edits):
        _wrote(state, edits)
        return "done", f"HQPlayer took {said}", None, _hqp_state_or_none("hqplayer", root, True)
    if answering:
        why = "did not keep it"
    else:
        why = f"did not start ({HQP_SILENT})" if started.returncode == 0 else "did not start"
    if not stop():
        return "failed", (f"HQPlayer {why} with {said}, and did not stop to have the previous settings put "
                          f"back: the copies are beside its files ({stamp})"), None, _hqp_state_or_none("hqplayer", root)
    for file, (before, after) in texts.items():
        if before != after:
            _replace_keeping_mode(files[file], before)
    _systemctl("start", record["unit"], timeout=300)
    back = hqp_wait_answering()
    return "failed", (f"HQPlayer {why} with {said}: the previous settings are back"
                      f"{'' if back else f'; {HQP_SILENT}'}"), \
        None, _hqp_state_or_none("hqplayer", root, back)


def _hqp_state_or_none(verb: str, root: Path, answering: Optional[bool] = None) -> Optional[str]:
    """The state an HQPlayer verb says — the node's screen reads it from any
    of them — or None for another verb, or where it cannot be read (the
    record refused, a file not HQPlayer's form): what the verb did stands."""
    if not verb.startswith("hqplayer"):
        return None
    try:
        return hqp_state(root, answering)
    except Refusal:
        return None
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log(f"HQPlayer's state not read: {e}")
        return None


def _hqplayer_asked(asked: List[str]) -> Dict[str, str]:
    """Which HQPlayer verbs of one run act, and which are answered by
    another's act: a stop asked with anything else is the person's last word
    — the rest are refused; a setting restarts HQPlayer, so a start or a
    restart asked with it is answered by it; a restart covers a start."""
    hq = [v for v in asked if v.startswith("hqplayer-")]
    if "hqplayer-stop" in hq:
        return {v: "hqplayer-stop" for v in hq}
    for lead in ("hqplayer-set", "hqplayer-restart", "hqplayer-start"):
        if lead in hq:
            return {v: lead for v in hq}
    return {}


# -- the power supply (MORE-BUILD-1, B-302) ------------------------------------


def _cell(path: Path) -> Optional[int]:
    """One 4-byte big-endian cell, or None: no file, or any other length."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return int.from_bytes(raw, "big") if len(raw) == 4 else None


def power_report(power_dir: Path = None, model: Path = None) -> dict:
    power_dir = power_dir or POWER_DIR
    try:
        board = (model or BOARD_MODEL).read_bytes()[:256].rstrip(b"\0\n").decode("utf-8", "replace") or None
    except OSError:
        board = None
    high = _cell(power_dir / "usb_max_current_enable")
    return {"v": 1, "model": board, "max_current_ma": _cell(power_dir / "max_current"),
            "usb_high": None if high is None else high != 0}


def verb_power(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """A read of three small files, and of what logind lets this user do to
    the machine (machine_power — the node draws Turn off and Restart by it):
    no floor (the node asks it once a start, and a page's Check again)."""
    report = {**power_report(), "machine": machine_power()}
    said = (f"the supply negotiated {report['max_current_ma']} mA" if report["max_current_ma"] is not None
            else "no supply's current in the device tree")
    return "done", said, None, json.dumps(report)


# -- the machine turned off or restarted (PI-POWER-1, B-361) ---------------------
#
# Holding a case's button cut the master Pi hard on 2026-12-10, and PostgreSQL
# ran its crash recovery. An OS shutdown is no cleaner a stop for the node:
# Docker stops every container at once and the system's own bounds (a Pi OS
# reboot watchdog of 2 min, systemd's 90 s for a scope) are far under the
# backend's grace of 600 s, which a pass inside a model may take
# (desktop/node_stop.py). So the agent stops the node itself first — the
# backend within its grace, then PostgreSQL within its own, its shutdown
# checkpoint written — and only then asks logind for the machine's act.
# PostgreSQL by a fast shutdown (SIGINT): the compose files' SIGTERM is its
# smart one, which waits for every client — a console's pg_dump, a person's
# psql — and a grace run out ends in a kill, the very stop this avoids; the
# fast one ends their sessions and writes the same checkpoint.
#
# The right is the person's, installed once as root (./sautium power prints
# it): a polkit rule that lets this user power the machine off and restart it,
# the two actions and their "other users are signed in" forms, nothing else.
# Never a sudoers line: the agent's units run with NoNewPrivileges, under which
# sudo cannot raise anything, and they keep it. Never the actions that ignore
# an inhibitor: what another user's program holds — a system upgrade — is
# waited for, and said. A node an attacker controls can now turn the machine
# off: what that costs is a person at the machine's button, the same order as
# what it could do before and still can (stop itself — the Stop Sautium act —
# or refuse to start).
#
# Neither logind act is made within POWER_FLOOR of the machine's start
# (/proc/uptime: a Pi with no clock battery may set its clock back at a
# boot). Not a security bound — a node taken over can stop itself anyway —
# but the net under a boot loop: a request stuck or replayed that restarted
# the machine at each start would leave a headless Pi no one can reach; ten
# minutes is the owner's time to sign in and stop it. The guard before it is
# the request spent once (the requests folder emptied by the run that reads
# it, the parked stop keyed by the boot's id, an answer never said again).
# Stop Sautium has no floor — stopped, the node asks nothing more — and is
# the way around it when the machine must go down at once: a person then
# turns it off at its button or unplugs it, and the boot unit starts the node
# at the machine's next start.
#
# The polkit rule names the user, and the backend's container runs as that
# user's uid (node_user.py): it is safe while no compose file mounts the
# system bus (/run/dbus) — a mount of it would let the container ask logind
# directly, past the node's stop and the floor.

LOGIND = ("org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager")
LOGIND_WORDS = {"yes", "no", "challenge", "na"}
LOGIND_ASK = {"poweroff": "CanPowerOff", "reboot": "CanReboot"}
POWER_WHAT = {"poweroff": "turn it off", "reboot": "restart it"}
POLKIT_ACTIONS = ("org.freedesktop.login1.power-off", "org.freedesktop.login1.power-off-multiple-sessions",
                  "org.freedesktop.login1.reboot", "org.freedesktop.login1.reboot-multiple-sessions")
# A user name a polkit rule can name in a JavaScript string as it is
POLKIT_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")
DATABASE_STOP_TIMEOUT = 720              # PostgreSQL's grace (660 s, every compose file) and the kill's own
UPTIME = Path("/proc/uptime")
POWER_DOES = {"poweroff": "turns it off", "reboot": "restarts it"}
UPDATE_UNFINISHED = "an update has not finished: nothing is stopped until it has"
ACT_NAME = {"stop": "a stop of Sautium", "reboot": "a restart", "poweroff": "a turn-off"}


def _logind(method: str):
    """logind's answer to a method of its Manager that takes nothing, as
    busctl's JSON gives it; None where it did not answer."""
    try:
        result = _run(["busctl", "--system", "--json=short", "call", *LOGIND, method], timeout=30, check=False)
        return json.loads(result.stdout)["data"][0] if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, IndexError, TypeError):
        return None


def lingers() -> bool:
    """Whether this user's service manager runs with nobody signed in: the
    agent's boot unit starts the node again after the machine's start only
    then."""
    user = pwd.getpwuid(os.getuid()).pw_name
    result = _run(["loginctl", "show-user", user, "-p", "Linger", "--value"], timeout=30, check=False)
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == "yes"


def machine_power() -> dict:
    """What logind says of this user's right to turn the machine off and to
    restart it — asked from the agent's own place, its user's service
    manager, in no session: a terminal on the machine's own screen may be
    allowed what the agent is not — whether the node would come back after
    the machine's start (lingering), and what another user's program holds
    the shutdown with (an inhibitor that blocks, never this user's own)."""
    said = {act: _logind(method) for act, method in LOGIND_ASK.items()}
    held = []
    for entry in _logind("ListInhibitors") or []:
        try:
            what, who, why, mode, uid, _pid = entry
        except (TypeError, ValueError):
            continue
        if mode == "block" and "shutdown" in str(what).split(":") and uid != os.getuid():
            held.append({"who": str(who)[:80], "why": str(why)[:160]})
    return {**{act: word if word in LOGIND_WORDS else None for act, word in said.items()},
            "linger": lingers(), "held": held[:4]}


def power_refusal(act: str, machine: dict, root: Path = None) -> Optional[str]:
    """Why the machine's act would not go, in the words an answer says; None
    where it would."""
    if machine[act] == "yes":
        if machine["linger"]:
            return None
        return (f"after the machine's start Sautium would stay stopped until you sign in to it: let its services "
                f"run while you are signed out — run {console_command('power', root)}")
    if machine["held"]:
        holds = "; ".join(f"{h['who']} ({h['why']})" for h in machine["held"])
        return f"another program holds this machine's shutdown: {holds}"
    return (f"this machine does not let Sautium {POWER_WHAT[act]} (logind answered {machine[act] or 'nothing'}): "
            f"run {console_command('power', root)} once")


def machine_up() -> float:
    """Seconds since the machine's start, by the kernel's monotonic count."""
    return float(UPTIME.read_text().split()[0])


def boot_id() -> Optional[str]:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _power_ready(act: str, state: dict, now: float, root: Path) -> Tuple[str, str, Optional[str], Optional[str]]:
    """Whether the act goes, asked before anything is stopped: refused while
    an update has not finished, or where the machine does not let it go;
    neither within POWER_FLOOR of the machine's start. `done` means the node
    is told now — it stops what sounds before it takes the answer, and
    hears nothing after: the act follows in `park_and_go`."""
    root = root or ROOT
    if state.get("moving"):
        return "refused", UPDATE_UNFINISHED, None, None
    up = machine_up()
    if up < POWER_FLOOR:
        return "floor", (f"this machine started {int(up) // 60} min ago: Sautium {POWER_DOES[act]} only "
                         f"{POWER_FLOOR // 60} min after its start"), None, None
    why = power_refusal(act, machine_power(), root)
    if why:
        return "refused", why, None, None
    return "done", ("Sautium stops, then this machine " +
                    ("restarts" if act == "reboot" else "turns off")), None, None


def verb_stop(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """Stop Sautium, as _power_ready asks the machine's acts, but no right
    of logind's and no floor: only the lingering that starts the node at the
    machine's next start."""
    root = root or ROOT
    if state.get("moving"):
        return "refused", UPDATE_UNFINISHED, None, None
    if not lingers():
        return "refused", (f"after the machine's next start Sautium would stay stopped until you sign in to it: "
                           f"let its services run while you are signed out — run {console_command('power', root)}"
                           ), None, None
    return "done", "Sautium stops; this machine stays on", None, None


def verb_reboot(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    return _power_ready("reboot", state, now, root)


def verb_poweroff(state: dict, now: float, root: Path = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    return _power_ready("poweroff", state, now, root)


def park_and_go(act: str, state: dict, now: float, root: Path = None
                ) -> Optional[Tuple[str, str, Optional[str], Optional[str]]]:
    """The node stopped — the backend within its grace (its stop keeps the
    queue and where it stopped, and lets a pass finish the track it is on),
    then PostgreSQL within its own — and the machine's act asked of logind,
    or for Stop Sautium nothing more: the machine is the person's to turn
    off or restart by hand. None once done: the machine goes down, or the
    node stays stopped. A failure past the stop starts
    the node again and is the answer. The stop is remembered with the boot
    it was made in: compose's stop leaves the containers stopped for good
    (restart: unless-stopped), and the agent's start after the machine's —
    the boot unit's — starts them again (start_parked)."""
    root = root or ROOT
    state["parked"] = {"act": act, "at": now, "boot": boot_id()}
    save_state(state, root)
    try:
        stop_backend(root)
        log("the backend has stopped; the database stops next")
        compose("kill", "-s", "SIGINT", "postgres", root=root, timeout=60)
        compose("stop", "postgres", root=root, timeout=DATABASE_STOP_TIMEOUT)
        ended = compose("ps", "--all", "--format", "{{.ExitCode}}", "postgres", root=root, timeout=60)
        code = (ended.stdout or b"").decode("utf-8", "replace").strip()
        if code != "0":
            raise Refusal("failed", f"the database did not stop cleanly (exit {code or 'unknown'})"
                          + ("" if act == "stop" else ": the machine is left as it is"))
        if act == "stop":
            log("the node is stopped: the machine is the person's to turn off, and its next start starts the node")
            return None
        done = _run(["systemctl", "--no-ask-password", act], cwd=root, timeout=60, check=False)
        if done.returncode == 0:
            log(f"the node is stopped and logind took the {act}")
            return None
        err = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        why = f"systemctl {act} said: {err[-1] if err else 'exit ' + str(done.returncode)}"
    except Refusal as e:
        why = e.detail
    except subprocess.TimeoutExpired as e:
        why = f"{' '.join(e.cmd[:3])} did not end in {int(e.timeout)} s"
    except Exception as e:      # any other failure past the stop: the node must not stay down until a boot
        log(f"the machine's {act} failed past the node's stop:\n{traceback.format_exc()}")
        why = f"{type(e).__name__}: {e}"
    state.pop("parked", None)
    save_state(state, root)
    try:
        back = _healthy_unchanged(root)
    except subprocess.TimeoutExpired as e:
        back = f"docker compose up did not end in {int(e.timeout)} s"
    return "failed", (f"{why}. " + ("Sautium was started again." if back is None
                                     else f"Sautium did not come back: {back}"))[:DETAIL_MAX], None, None


def _healthy_unchanged(root: Path) -> Optional[str]:
    """The node started again as it was — no container made again, no image
    built — and up when Docker reads it healthy: None, else Docker's words."""
    return _up(root, "--no-recreate")


def start_parked(state: dict, root: Path = None) -> Optional[str]:
    """The node the agent stopped for the machine's act, started again once
    the machine has started anew (another boot than the stop's): what was
    done, or None. In the same boot the machine is going down — or its act
    was taken back on the machine, or Sautium alone was stopped and the
    machine left on for a person to power by hand (./sautium starts it
    sooner) — and the node stays as it is.
    Docker not up yet is NotReady: the boot unit starts the agent again."""
    parked = state.get("parked")
    if not parked or parked.get("boot") == boot_id():
        return None
    root = root or ROOT
    result = compose("up", "-d", "--no-build", "--no-recreate", root=root, timeout=2500, check=False)
    if result.returncode != 0:
        said = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise NotReady(f"the node did not start at the machine's start ({ACT_NAME[parked['act']]} stopped it): "
                       f"{said[-1] if said else 'exit ' + str(result.returncode)}")
    state.pop("parked")
    return f"the node is started again at the machine's start ({ACT_NAME[parked['act']]} stopped it)"


VERB = {"check": verb_check, "update": verb_update, "diagnostics": verb_diagnostics,
        "hqplayer": verb_hqplayer, "hqplayer-start": verb_hqplayer_start, "hqplayer-stop": verb_hqplayer_stop,
        "hqplayer-restart": verb_hqplayer_restart, "hqplayer-set": verb_hqplayer_set, "power": verb_power,
        "stop": verb_stop, "reboot": verb_reboot, "poweroff": verb_poweroff}


# -- the answer ----------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def answer(verb: str, outcome: str, detail: str, release: Optional[str], report: Optional[str],
           key: bytes, api: str = NODE_API, replayed: bool = False, root: Path = None,
           times: Optional[dict] = None) -> bool:
    """The answer through the node's API, signed as auth_hmac's canonical
    string has it with the channel's key: False when the node did not take it
    (logged). `replayed`: an earlier run's answer the node missed, said again
    — no answer to what the node asks now. `root`, this checkout's folder:
    what the node's words say a console command with (B-303). `times`, an
    update's: what the last update measured here (UPDATE_TIMES)."""
    said = {"verb": verb, "outcome": outcome, "detail": detail[:DETAIL_MAX], "release": release,
            "report": report, "replayed": replayed, "root": str(root or ROOT)}
    if times:
        said["times"] = times
    return _post(said, key, api, f"the answer to {verb}")


def tell_stage(stage: str, size: Optional[int], key: bytes, api: str = NODE_API, root: Path = None) -> bool:
    """An update's stage, told to the node as the update enters it (B-412):
    `size`, a download's bytes at most. Said once, never again in a later
    run — a stage told late is no longer the stage — and never the update's
    failure: a node that does not take it is logged, and the update goes on."""
    return _post({"verb": "update", "stage": stage, "size": size, "root": str(root or ROOT)}, key, api,
                 f"the update's stage {stage}")


def _post(said: dict, key: bytes, api: str, what: str) -> bool:
    """`said` through the node's API on the answer's path, signed as
    auth_hmac's canonical string has it with the channel's key: False when
    the node did not take it (logged). The node may be hostile: no
    redirect, ten seconds, its body unread."""
    body = json.dumps(said).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    digest = hashlib.sha256(body).hexdigest()
    sig = hmac.new(key, f"POST\n{ANSWER_PATH}\n{ts}\n{nonce}\n{digest}".encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(api + ANSWER_PATH, data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce,
        "X-Sautium-Body-Sha256": digest, "X-Sautium-Sig": sig})
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))

    def late(signum, frame):
        raise TimeoutError("no answer within 20 s")

    # The socket's own timeout bounds each read, not the whole: a node that
    # sends a byte every few seconds would hold the agent for hours
    before = signal.signal(signal.SIGALRM, late)
    signal.alarm(20)
    try:
        with opener.open(request, timeout=10) as response:
            return 200 <= response.status < 300
    # A status line http.client cannot parse (BadStatusLine) is no OSError:
    # a hostile node must not fail an update by a stage's answer
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        log(f"the node did not take {what}: {e!r}")
        return False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


# -- the starter ---------------------------------------------------------------

def starter_text(api: int = STARTER_API) -> bytes:
    return STARTER.format(api=api).encode()


def _starter_paths(root: Path = None) -> Tuple[Path, Path, Path]:
    bin_dir = host_dir(root) / "bin"
    return bin_dir / STARTER_NAME, bin_dir / f"{STARTER_NAME}.previous", bin_dir / "starter-trial"


def maintain_starter(state: dict, now: float, root: Path = None, start_probe=None) -> Optional[str]:
    """The starter's own update, under PI5-PLAN's four conditions; what
    happened, or None. A trial in progress ends here: the starter that ran
    this run is the new one, so it is kept. One the restore unit put back
    is never tried again."""
    current, previous, trial = _starter_paths(root)
    if trial.exists():
        trial.unlink()
        state.pop("starter_trying", None)
        state["starter_since"] = now
        return "the new starter ran: kept"
    wanted = starter_text()
    digest = hashlib.sha256(wanted).hexdigest()
    if state.get("starter_trying"):
        state["starter_refused"] = state.pop("starter_trying")
        return "the new starter failed its starts and the previous one is back: it is not tried again"
    installed = state.get("installed")
    if (not installed or now - installed["at"] < STARTER_AFTER or state.get("failed_since_installed")
            or installed.get("runs_ok", 0) < 1 or state.get("starter_refused") == digest):
        return None
    try:
        held = _read_bounded(current, STATE_MAX)
    except OSError:
        held = None
    if held == wanted or held is None or installed["commit"] != head(root):
        return None             # nothing to change, or HEAD is no release the agent verified and moved to
    _write_private(previous, held, 0o755)
    _write_private(trial, b"0\n", 0o600)
    state["starter_trying"] = digest
    _write_private(current, wanted, 0o755)
    (start_probe or _start_probe)()
    log("a new starter is in place; the probe tries it, and the previous one comes back "
        f"after {STARTER_TRIES} failed starts")
    return "a new starter is on trial"


def _start_probe() -> None:
    _run(["systemctl", "--user", "start", "--no-block", f"{UNIT}-probe.service"], check=False)


# -- a run ---------------------------------------------------------------------

def run(root: Path = None, api: str = NODE_API, now: Optional[float] = None,
        verbs: Optional[dict] = None, start_probe=None) -> int:
    """One start of the service: an update a run did not finish undone, the
    requests drained, each asked verb run and answered, the starter looked
    after. 0 unless the body itself broke — a verb's failure is an answer,
    not a failed start."""
    root = root or ROOT
    api_version = os.environ.get("SAUTIUM_HOST_STARTER_API", "")
    if not api_version.isdigit() or int(api_version) < 1:
        log("not started by a starter (no SAUTIUM_HOST_STARTER_API): refused")
        return 2
    key = channel_key(root)
    agent_log = host_dir(root) / "agent.log"
    if agent_log.is_file() and agent_log.stat().st_size > LOG_MAX:
        os.replace(agent_log, agent_log.with_name("agent.log.1"))   # this run writes on in the old one
    lock = os.open(host_dir(root) / "agent.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state(root)
        failed = False

        def said(verb: str, outcome: str, detail: str, release: Optional[str], report: Optional[str],
                 replayed: bool = False) -> None:
            nonlocal failed
            # The body's health (the starter's update waits on it): an
            # HQPlayer verb fails for HQPlayer's reasons — a node can make one
            # fail at will — never for the body's; nor a machine's act that
            # logind refused (its right is the person's to install)
            failed = failed or (outcome == "failed" and not verb.startswith("hqplayer") and verb not in MACHINE_ACTS)
            # A support bundle carries this log (diagnostics' "log: the host
            # agent"): the checkout a refusal says the command in stays out
            log(f"{verb}: {outcome} — {detail.replace(str(root), '<checkout>')}")
            unsent = state.setdefault("unsent", {})
            if answer(verb, outcome, detail, release, report, key, api, replayed, root,
                      times=state.get(UPDATE_TIMES) if verb == "update" else None):
                unsent.pop(verb, None)
            elif verb != "power" and verb not in MACHINE_ACTS:
                # The node was down (an update that could not start it): the
                # next run, whatever its request, says it first. The last
                # answer of each verb only. Never a power read: it is of its
                # moment and a replay carries no report, so said later it
                # would date an old read as new; the node asks at its start.
                # Nor a machine's act: its `done` said after the machine's
                # start would read as a stop still to come
                unsent[verb] = [outcome, detail, release]
            if not unsent:
                state.pop("unsent")
            save_state(state, root)

        for verb, (outcome, detail, release) in list((state.get("unsent") or {}).items()):
            said(verb, outcome, detail, release, None, replayed=True)
        settings: List[str] = []
        asked, _left = drain(root, settings)
        try:
            resumed = resume(state, time.time() if now is None else now, root)
        except NotReady as e:
            # Nothing touched; a failed start, which the boot unit retries.
            # What was asked meanwhile is dropped with the node down: it asks again
            log(f"an unfinished update waits: {e}")
            save_state(state, root)
            return 3
        if resumed:
            said("update", *resumed)
        try:
            started = start_parked(state, root)
        except NotReady as e:
            log(f"the node waits for Docker: {e}")
            save_state(state, root)
            return 3
        if started:
            log(started)
            save_state(state, root)
        hqplayer = _hqplayer_asked(asked)
        acted: Dict[str, tuple] = {}
        for verb in asked:
            if verb in MACHINE_ACTS:
                continue                    # last, below: it ends the node
            lead = hqplayer.get(verb)
            if lead is not None and lead != verb:
                continue                    # answered with its lead's act, below
            moment = time.time() if now is None else now
            table = verbs or VERB
            if verb == "hqplayer-set":
                act = lambda s, m, r: table["hqplayer-set"](s, m, r, names=settings)
            elif verb == "update":
                act = lambda s, m, r: table["update"](
                    s, m, r, say=lambda stage, size=None: tell_stage(stage, size, key, api, root))
            else:
                act = table[verb]
            try:
                outcome, detail, release, report = act(state, moment, root)
            except Refusal as r:
                outcome, detail, release, report = r.outcome, r.detail, r.release, _hqp_state_or_none(verb, root)
            except Exception as e:        # the verb's failure is its answer; the log keeps the trace
                log(traceback.format_exc().rstrip())
                outcome, detail, release, report = ("failed", f"{type(e).__name__}: {e}", None,
                                                    _hqp_state_or_none(verb, root))
            said(verb, outcome, detail, release, report)
            acted[verb] = (outcome, detail, release, report)
        # The verbs a lead answers: a stop refuses them; a lead that acted
        # (done, or failed past its stop) restarted HQPlayer for them; one
        # that did not act (refused, its floor) leaves the next of them to
        # act itself — a restart the node asked at its DAC's return is never
        # swallowed by a setting refused beside it
        rest = [v for v in ORDER if hqplayer.get(v) not in (None, v)]
        while rest:
            lead = hqplayer[rest[0]]
            outcome, detail, release, report = acted[lead]
            if lead == "hqplayer-stop":
                why = ("asked together with a stop: HQPlayer was stopped" if outcome == "done" else
                       f"asked together with a stop, which did not act: {detail}")
                for verb in rest:
                    said(verb, "refused", why[:DETAIL_MAX], None, report)
                break
            if outcome in ("done", "failed"):
                for verb in rest:
                    said(verb, outcome, f"answered by the {lead[len('hqplayer-'):]} asked with it: {detail}"[:DETAIL_MAX],
                         release, report)
                break
            verb = "hqplayer-restart" if "hqplayer-restart" in rest else rest[0]
            rest.remove(verb)
            try:
                result = (verbs or VERB)[verb](state, time.time() if now is None else now, root)
            except Refusal as r:
                result = (r.outcome, r.detail, r.release, _hqp_state_or_none(verb, root))
            except Exception as e:        # the verb's failure is its answer; the log keeps the trace
                log(traceback.format_exc().rstrip())
                result = ("failed", f"{type(e).__name__}: {e}", None, _hqp_state_or_none(verb, root))
            said(verb, *result)
            acted[verb] = result
            hqplayer = {**hqplayer, **{v: verb for v in rest}}
        acts = [v for v in asked if v in MACHINE_ACTS]
        if acts:
            # One act a run, the one that ends the most: a turn-off asked with
            # a restart or a stop is the last word, a restart a stop's
            act = max(acts, key=MACHINE_ACTS.index)
            for verb in acts:
                if verb != act:
                    said(verb, "refused", f"asked together with {ACT_NAME[act]}, which this run took", None, None)
            moment = time.time() if now is None else now
            if "update" in asked:
                result = ("refused", "asked together with an update: the update went first, and "
                                     + ("Sautium is left running" if act == "stop" else "the machine is left as it is"),
                          None, None)
            else:
                try:
                    result = (verbs or VERB)[act](state, moment, root)
                except Exception as e:        # the verb's failure is its answer; the log keeps the trace
                    log(traceback.format_exc().rstrip())
                    result = ("failed", f"{type(e).__name__}: {e}", None, None)
            said(act, *result)
            if result[0] == "done":
                after = park_and_go(act, state, moment, root)
                if after is None:
                    # The machine goes down, or the node stays stopped: nothing more of this run
                    return 0
                said(act, *after)
        installed = state.get("installed")
        if failed:
            state["failed_since_installed"] = True
        elif installed and asked:
            installed["runs_ok"] = installed.get("runs_ok", 0) + 1
        note = maintain_starter(state, time.time() if now is None else now, root, start_probe)
        if note:
            log(note)
        save_state(state, root)
    finally:
        os.close(lock)
    return 0


def selftest(root: Path = None) -> int:
    """What an update asks of a release's body before it keeps the release:
    it starts, under a starter's interface, reads its own folder, has the
    table its own next update sizes PostgreSQL by, and loads the module it
    reads the next release's image list with."""
    root = root or ROOT
    api_version = os.environ.get("SAUTIUM_HOST_STARTER_API", "")
    if not api_version.isdigit() or int(api_version) < 1:
        return 2
    channel_key(root)
    load_state(root)
    units(root)
    machine_tier().pg_settings(4.0)
    release_images().plan(None, lambda path: None, "m1-a1-s1", None)
    return 0


# -- install -------------------------------------------------------------------

_UNSAFE_PATH = re.compile(r"[^A-Za-z0-9._/+-]")


def units(root: Path) -> Dict[str, str]:
    """The user units, for a checkout at `root` (a path systemd needs no
    escaping for). The restore unit's shell is written here once and never
    by a body: it is the floor of the starter's update."""
    bin_dir = host_dir(root) / "bin"
    starter = bin_dir / STARTER_NAME
    restore = (
        f"t={bin_dir}/starter-trial; [ -f \"$t\" ] || exit 0; "
        f"n=$(( $(cat \"$t\") + 1 )); "
        f"if [ \"$n\" -ge {STARTER_TRIES} ]; then "
        f"mv -f {bin_dir}/{STARTER_NAME}.previous {starter} && rm -f \"$t\"; "
        f"else echo \"$n\" > \"$t\"; fi; "
        f"systemctl --user start --no-block {UNIT}-probe.service")
    # The agent's own log, beside its files: a person's user journal is not
    # always kept, nor readable by them
    log_file = host_dir(root) / "agent.log"
    # A start's steps are bounded each (the image: a pull of six hours at
    # the longest for every registry together and ten minutes for each
    # after the time is spent — release_images.pull — then the build 3 h;
    # each database step an hour, the waits for health 40 min and, at the
    # new release's start alone, STEPS_WAIT for its one-time steps): the
    # unit's bound is above their sum at worst, so a run ends by its own steps
    service = (f"[Unit]\nDescription=Sautium host agent: %s\nOnFailure={UNIT}-restore.service\n%s\n"
               f"[Service]\nType=oneshot\nExecStart={starter}\nTimeoutStartSec=20h\n"
               f"StandardOutput=append:{log_file}\nStandardError=append:{log_file}\n"
               "NoNewPrivileges=yes\n%s")
    return {
        f"{UNIT}.path": (f"[Unit]\nDescription=Sautium host agent: the node's requests\n\n"
                         f"[Path]\nDirectoryNotEmpty={root}/run/requests\nUnit={UNIT}.service\n\n"
                         "[Install]\nWantedBy=default.target\n"),
        f"{UNIT}.service": service % ("a request from the node", "", ""),
        f"{UNIT}-probe.service": service % ("a new starter tried", "", ""),
        # At the user manager's start — at boot, with lingering on — so an
        # update the machine's power cut short is finished or undone with no
        # request; started again until Docker and the database are up
        f"{UNIT}-boot.service": service % ("an unfinished update, at the start", "StartLimitIntervalSec=0\n",
                                           "Restart=on-failure\nRestartSec=30s\n\n"
                                           "[Install]\nWantedBy=default.target\n"),
        f"{UNIT}-restore.service": (f"[Unit]\nDescription=Sautium host agent: the previous starter back "
                                    f"after {STARTER_TRIES} failed starts\n\n"
                                    f"[Service]\nType=oneshot\nExecStart=/bin/sh -c '{restore}'\n"),
    }


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def install(root: Path = None, systemctl=None, by_hand: bool = False) -> int:
    """The agent for this checkout, as the person: its folder, the channel's
    key, the requests folder, the starter, the units. Run again, it writes
    the starter and the units again and keeps the key. `by_hand`: installed
    by this file's own command, not by the console setup — which prints the
    lingering step among its own root steps and starts the node next, so
    neither is said to it a second time."""
    root = root or ROOT
    if os.geteuid() == 0:
        raise SystemExit("[host-agent] run install as the person who owns the checkout, not as root")
    if _UNSAFE_PATH.search(str(root)):
        raise SystemExit(f"[host-agent] the checkout's path {root} has a character the units cannot "
                         "carry: put the checkout at a plain path (letters, digits, . _ - /)")
    if root.stat().st_uid != os.getuid():
        raise SystemExit(f"[host-agent] {root} is not this user's: run install as its owner")
    left = leftovers(root)
    if left:
        raise SystemExit("[host-agent] files git does not know of lie among the code (a node from before its "
                         "code was read-only could have left them, and they would run in every release): "
                         + ", ".join(left[:20]) + " — remove them, or check them out again from git")
    host = host_dir(root)
    host.mkdir(mode=0o700, exist_ok=True)
    (host / "bin").mkdir(mode=0o700, exist_ok=True)
    for path in (host, host / "bin"):
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise SystemExit(f"[host-agent] {path} is not this user's own folder")
    (root / "run").mkdir(mode=0o755, exist_ok=True)
    requests = root / "run" / "requests"
    requests.mkdir(mode=0o700, exist_ok=True)
    st = os.lstat(requests)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise SystemExit(f"[host-agent] {requests} is not this user's own folder (Docker makes it "
                         "root's when the node starts before the agent is installed, and the node "
                         f"hands it over at its next start): `{by_hand_command('up', '-d', root=root)}`, "
                         "then install again")
    env = host / "agent.env"
    if read_env(env).get("SAUTIUM_HOST_CHANNEL_KEY") is None:
        _write_private(env, f"SAUTIUM_HOST_CHANNEL_KEY={secrets.token_hex(32)}\n".encode())
    current, previous, trial = _starter_paths(root)
    try:
        held = _read_bounded(current, STATE_MAX)
    except OSError:
        held = None
    if held is not None and held != starter_text():
        _write_private(previous, held, 0o755)
    _write_private(current, starter_text(), 0o755)
    trial.unlink(missing_ok=True)
    folder = unit_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in units(root).items():
        _write_private(folder / name, text.encode(), 0o644)
    ctl = systemctl or (lambda *args: _run(["systemctl", "--user", *args], cwd=root))
    ctl("daemon-reload")
    ctl("enable", f"{UNIT}-boot.service")
    ctl("enable", "--now", f"{UNIT}.path")
    print(f"The host agent is installed for {root}.")
    if by_hand:
        user = os.environ.get("USER") or str(os.getuid())
        linger = _run(["loginctl", "show-user", user, "-p", "Linger", "--value"], cwd=root, check=False)
        if linger.stdout.decode().strip() != "yes":
            print("It runs while you are logged in. To keep it running with nobody logged in, the "
                  f"machine's administrator runs once:\n    sudo loginctl enable-linger {user}")
        print(f"The node learns of the agent when it is made again: {by_hand_command('up', '-d', root=root)}")
    return 0


def uninstall(root: Path = None, systemctl=None) -> int:
    """The units removed, and the channel's key: the node made again then
    knows it has no agent. ./host/ keeps the agent's log and state."""
    root = root or ROOT
    ctl = systemctl or (lambda *args: _run(["systemctl", "--user", *args], check=False))
    ctl("disable", "--now", f"{UNIT}.path")
    ctl("disable", f"{UNIT}-boot.service")
    folder = unit_dir()
    for name in units(root):
        (folder / name).unlink(missing_ok=True)
    ctl("daemon-reload")
    (host_dir(root) / "agent.env").unlink(missing_ok=True)
    print("The host agent's units and key are removed. The node learns of it when it is made again: "
          + by_hand_command("up", "-d", root=root))
    return 0


def status(root: Path = None) -> int:
    root = root or ROOT
    state = load_state(root)
    print(json.dumps({"body": BODY_VERSION, "starter_api": STARTER_API, "state": state}, indent=1))
    _run(["systemctl", "--user", "--no-pager", "status", f"{UNIT}.path"], cwd=root, check=False,
         stdout=sys.stdout.buffer)
    return 0


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="host_agent.py", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("run", "install", "uninstall", "status", "selftest", "power-check"))
    args = parser.parse_args(argv)
    if args.command == "run":
        return run()
    if args.command == "power-check":
        # What the console setup asks in the agent's own place (a unit of the
        # user's service manager): whether the right it prints is in place
        print(json.dumps(machine_power()))
        return 0
    if args.command == "selftest":
        return selftest()
    if args.command == "install":
        return install(by_hand=True)
    if args.command == "uninstall":
        return uninstall()
    return status()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
