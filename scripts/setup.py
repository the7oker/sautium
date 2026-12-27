#!/usr/bin/env python3
"""Sautium on a Linux machine, from a clone: the console setup (`./sautium`).

    ./sautium            set the node up, or go on where a run stopped (it moves
                         the folder to a release only before the host agent is
                         installed, and never to one older than its own; after
                         that, releases are the host agent's: ./sautium update);
                         --steps prints the root steps left out before, too
    ./sautium status     what is installed, what runs, what is mounted
    ./sautium roots      the folders it may read music from; --forget <folder>
    ./sautium pair       a code and its QR to sign another device in
    ./sautium identity   export this node's identity to a file, or import one
                         (export [--no-passphrase] [--out FILE], import FILE)
    ./sautium power      let the Web UI restart and turn off this machine, and stop
                         Sautium (prints the root steps, checks them, tells the node)
    ./sautium update     ask the host agent for the newest signed release
    ./sautium remove     take Sautium off this machine

One file, the standard library, Python 3.9's language, run as the person who
owns the checkout — never root, and it never calls sudo: a step that needs
root is PRINTED, whole, with this machine's own values in it, for the person
to paste into a terminal that may; the setup then checks the result and goes
on. It asks nothing about the node: how much the machine does is read off the
machine and shown, and everything else — the account, the music folder, the
assistant, the output — is the Web UI's (PI-NODE-2B §5).

What it reads that a container wrote (the setup code, the API secret) it
reads as a stranger's bytes: without following a link, a regular file only,
bounded, and used only in the form it must have.

The .env's reading and writing are the host agent's (scripts/host_agent.py,
loaded from beside this file): one parser of that file, not two.
"""

import sys

if sys.version_info < (3, 9):       # before anything a later Python alone has (os.pidfd_open)
    sys.exit("./sautium needs Python 3.9 or newer; this is " + sys.version.split()[0])

import argparse
import getpass
import hashlib
import hmac
import http.client
import importlib.util
import ipaddress
import json
import os
import platform
import pwd
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = "docker-compose.pi.yml"
ROOTS_OVERRIDE = "host/compose.roots.yml"
AUTOMOUNT_BASE = "/media/sautium"
NO_LIBRARY = "./data/no-library"
NODE_API = "http://127.0.0.1:8800"
WEB_PORT = 8800
# What the node binds on the host's network (docker-compose.pi.yml): the Web
# UI, the media proxy, the DLNA events, the peer surface, the DHT
TCP_PORTS = (8800, 8830, 8831, 8801)
UDP_PORTS = (19001,)
DOCKER_MIN, COMPOSE_MIN = (25, 0), (2, 24)
# A checkout on these cannot be private to its owner, and the node's user is
# taken from the checkout's owner
FOREIGN_FILESYSTEMS = {"exfat", "vfat", "msdos", "ntfs", "ntfs3", "fuseblk"}
# Free space Docker's data root needs for what the preset builds and keeps
NEED_GB = {"nano": 8, None: 25}
SMALL_FILE = 4096
# The version a tree states, as desktop/updater.py reads it
STATED_VERSION = re.compile(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', re.M)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = _load("sautium_host_agent", ROOT / "scripts" / "host_agent.py")
machine_tier = _load("sautium_machine_tier", ROOT / "desktop" / "machine_tier.py")
system_folders = _load("sautium_system_folders", ROOT / "backend" / "system_folders.py")
# The backend's stop waits for a pass inside a model to finish what it is on
# (B-293): its words, and how long a stop of it is waited for
node_stop = _load("sautium_node_stop", ROOT / "desktop" / "node_stop.py")
console_command = _load("sautium_console_command", ROOT / "desktop" / "console_command.py")


class Stop(Exception):
    """The setup cannot go on: one sentence, and what to do."""


def say(text: str = "") -> None:
    print(text, flush=True)


def run(args: List[str], *, timeout: int = 120, check: bool = False, cwd: Path = None,
        stdin: bytes = None, env: Dict[str, str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, cwd=str(cwd or ROOT), input=stdin, capture_output=True,
                              timeout=timeout, check=check, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, b"", f"{args[0]}: not found".encode())
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, b"", f"{args[0]}: no answer in {timeout} s".encode())


def printable(text: str) -> str:
    """A tool's line as the terminal may show it: no control character."""
    return "".join(c if c.isprintable() else " " for c in text)[:400]


def out(result: subprocess.CompletedProcess) -> str:
    return result.stdout.decode("utf-8", "replace").strip()


# -- the machine -----------------------------------------------------------------------

def mem_total_kib(meminfo: str) -> int:
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1])
    raise Stop("this machine's memory could not be read (/proc/meminfo has no MemTotal)")


def version_tuple(text: str) -> Tuple[int, ...]:
    """The leading numbers of a version, as far as they go."""
    match = re.match(r"v?(\d+)(?:\.(\d+))?", text.strip())
    return tuple(int(g) for g in match.groups(default="0")) if match else (0, 0)


def device_chain(source: str, lsblk_json: str) -> List[dict]:
    """lsblk's own tree (its JSON) walked from the whole disk down to the
    block device `source` — a mount's source as findmnt names it, a swap's
    device; empty where it is no block device lsblk lists."""
    name = os.path.basename(re.sub(r"\[.*\]$", "", source))     # btrfs names a subvolume after it

    def walk(nodes, above):
        for node in nodes or []:
            here = above + [node]
            if node.get("name") == name:
                return here
            found = walk(node.get("children"), here)
            if found:
                return found
        return None
    try:
        return walk(json.loads(lsblk_json).get("blockdevices"), []) or []
    except (ValueError, AttributeError):
        return []


def mount_of(path: str) -> Dict[str, str]:
    """{source, fstype, target} of the mount holding `path` (findmnt's JSON)."""
    result = run(["findmnt", "-J", "-o", "SOURCE,FSTYPE,TARGET", "-T", path])
    try:
        return json.loads(out(result))["filesystems"][0]
    except (ValueError, KeyError, IndexError):
        return {}


def read_line(path: str) -> str:
    """A small file of the kernel's (sysfs, procfs): its text, "" where it
    cannot be read."""
    try:
        with open(path, "rb") as f:
            return f.read(SMALL_FILE).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def file_size(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def swaps(proc_swaps: str, lsblk_json: str, sysfs: str = "/sys/block",
          source_of=lambda path: mount_of(path).get("source", ""), size_of=file_size) -> List[dict]:
    """Where this machine swaps to, from /proc/swaps and sysfs alone: each
    swap as {path, kind: file | partition | zram, medium} — and for a zram
    device with a backing file (Raspberry Pi OS writes idle pages of its
    compressed swap to one, which /proc/swaps does not show) `writeback`,
    the file's path, its `medium`, its `size_bytes` (None where it cannot be
    read) and `written_mb`, what the kernel counted as written there since
    the machine started."""
    def medium(device: str) -> str:
        return machine_tier.storage_medium(device_chain(device, lsblk_json), sysfs)

    found = []
    for line in proc_swaps.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 2:
            continue
        # The kernel writes a space in a path as \040
        path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[0])
        name = os.path.basename(path)
        if re.fullmatch(r"zram\d+", name):
            swap = {"path": path, "kind": "zram", "medium": "memory"}
            backing = read_line(f"{sysfs}/{name}/backing_dev")
            if backing not in ("", "none"):
                loop = os.path.basename(backing)
                file = read_line(f"{sysfs}/{loop}/loop/backing_file") if loop.startswith("loop") else ""
                stat = read_line(f"{sysfs}/{name}/bd_stat").split()
                swap["writeback"] = {
                    "path": file or backing, "medium": medium(source_of(file) if file else backing),
                    "size_bytes": size_of(file) if file else None,
                    # bd_stat's third figure: 4 KiB units written to the backing device
                    "written_mb": int(stat[2]) * 4 / 1024 if len(stat) == 3 and stat[2].isdigit() else None}
            found.append(swap)
        elif fields[1] == "file":
            found.append({"path": path, "kind": "file", "medium": medium(source_of(path))})
        else:
            found.append({"path": path, "kind": "partition", "medium": medium(path)})
    return found


def machine() -> dict:
    """What the setup reads of this machine, once."""
    with open("/proc/meminfo") as f:
        ram_gib = mem_total_kib(f.read()) / 1024 ** 2
    docker_root = out(run(["docker", "info", "--format", "{{.DockerRootDir}}"])) or "/var/lib/docker"
    where = docker_root if os.path.isdir(docker_root) else os.path.dirname(docker_root) or "/"
    holding = mount_of(where)
    lsblk = out(run(["lsblk", "-J", "-o", "NAME,RM,TRAN,ROTA"]))
    try:
        free_gb = shutil.disk_usage(where).free / 1e9
    except OSError:
        free_gb = None
    return {"ram_gib": ram_gib, "cores": machine_tier.machine_cores(), "arch": platform.machine(),
            "docker_root": docker_root, "docker_root_free_gb": free_gb,
            "docker_root_medium": machine_tier.storage_medium(device_chain(holding.get("source", ""), lsblk)),
            "swaps": swaps(read_line("/proc/swaps"), lsblk)}


def machine_line(m: dict, preset: Optional[str]) -> str:
    """The machine as read, and what the node is. The arrow is the machine's
    own verdict; a node that is something else — asked for with --preset, or
    born before the machine changed — is said as that, not as read. The
    medium is Docker's data root's, named as read: a USB bridge that reports
    a stick as a fixed disk is read wrong, and --preset is the answer."""
    read = machine_tier.birth_preset(m["ram_gib"], m["docker_root_medium"], m["docker_root_free_gb"])[0]
    name = "Nano" if preset == "nano" else "the full node"
    said = f" → {name}" if read == preset else f"; set up as {name}"
    return (f"{round(m['ram_gib'])} GB RAM, {m['cores']} cores, "
            f"{machine_tier.MEDIA[m['docker_root_medium']]}{said}")


# Where a machine is made Nano, and where one that is says so: the way to the
# other node, which the machine's own reading may be wrong to refuse it
FULL_COMMAND = "./sautium setup --preset full"


def models_wait(born: Optional[str]) -> bool:
    """The AI models wait for their switch: a node born Nano
    (db_migrate._apply_birth_preset) keeps them off when --preset full brings
    them to its image, until the person turns them on in Sautium. Asked of
    the node itself, which has just started; one that does not say is taken
    to wait still."""
    return born == "nano" and (signed_get("/api/settings/hardware") or {}).get("models_switch") is not True


# -- the checks ------------------------------------------------------------------------

def refuse_root() -> None:
    if os.geteuid() == 0:
        raise Stop("run ./sautium as the person who owns this folder, not as root: the node runs as "
                   "that person, and the setup prints every step that needs root for you to run")


def check_checkout() -> None:
    if ROOT.stat().st_uid != os.getuid():
        raise Stop(f"{ROOT} is not this user's folder: run ./sautium as its owner")
    if agent._UNSAFE_PATH.search(str(ROOT)):
        raise Stop(f"the folder's path {ROOT} has a character the setup cannot carry: put Sautium at "
                   "a plain path (letters, digits, . _ - /)")
    fstype = mount_of(str(ROOT)).get("fstype", "")
    if fstype in FOREIGN_FILESYSTEMS:
        raise Stop(f"this folder is on a {fstype} disk, where files cannot be private to you: put the "
                   "Sautium folder on the system disk")
    if run(["git", "--version"]).returncode != 0:
        raise Stop("git is not installed: install it (sudo apt install git) and run ./sautium again")
    changed = out(run(["git", "status", "--porcelain", "--untracked-files=no"]))
    if changed:
        raise Stop("this folder has local changes to Sautium's own files, and an update never moves a "
                   "tree someone edits: undo them (git checkout -- .) and run ./sautium again")


def check_machine() -> None:
    arch = platform.machine()
    if arch not in ("aarch64", "arm64", "x86_64", "amd64"):
        raise Stop(f"this machine is {arch}: Sautium's image is built for 64-bit ARM and x86-64")
    if out(run(["getconf", "LONG_BIT"])) == "32":
        raise Stop("this system is 32-bit: install the 64-bit system (Raspberry Pi OS 64-bit) and "
                   "run ./sautium again")


def docker_state() -> Tuple[str, str]:
    """("ok" | "absent" | "denied" | "old" | "compose", a sentence)"""
    if shutil.which("docker") is None:
        return "absent", ("Docker is not installed. Install Docker Engine from docs.docker.com/engine/"
                          "install (the page for your system), then run ./sautium again")
    server = run(["docker", "version", "--format", "{{.Server.Version}}"])
    if server.returncode != 0:
        why = server.stderr.decode("utf-8", "replace")
        if "permission denied" in why.lower():
            return "denied", "Docker is installed, and this user may not use it yet"
        return "absent", f"Docker does not answer ({why.strip().splitlines()[-1][:160] if why.strip() else 'no answer'}): start it and run ./sautium again"
    if version_tuple(out(server)) < DOCKER_MIN:
        return "old", f"Docker Engine {out(server)} is older than 25: update Docker and run ./sautium again"
    compose = run(["docker", "compose", "version", "--short"])
    if compose.returncode != 0 or version_tuple(out(compose)) < COMPOSE_MIN:
        return "compose", ("Docker's compose plugin is missing or older than 2.24: install "
                           "docker-compose-plugin and run ./sautium again")
    return "ok", f"Docker {out(server)}, Compose {out(compose)}"


BUILDX_PACKAGES = ("docker-buildx-plugin from Docker's own repository, docker-buildx in Debian's and Ubuntu's")


def buildx_missing() -> bool:
    """Whether Docker here has no buildx plugin. The image's Dockerfile is
    BuildKit's (COPY --link), which Docker's old builder does not read: a
    machine without the plugin downloads its image and cannot build one."""
    return run(["docker", "buildx", "version"]).returncode != 0


def buildx_note() -> Optional[str]:
    """What the setup and `status` say of a missing plugin — said, never a
    refusal: a machine whose release names its image never builds. It is
    the update to a release that names none for the install, or whose
    image no registry serves, that would meet it."""
    if not buildx_missing():
        return None
    return ("Docker's buildx plugin is not installed: this machine can download Sautium's image and cannot "
            f"build one — an update that has to build would fail. Install it ({BUILDX_PACKAGES}).")


def backend_ids(*status: str) -> List[str]:
    """The backend service's own containers — never a one-off `compose run
    backend` (an identity's import, a restore), which `compose ps` lists
    under the service as well: compose's own label tells them apart."""
    # Compose refuses the Linux file whole while .env names no music folder,
    # and the first setup asks what runs before it has written one: it is
    # asked with the folder the setup will name (from 2026-12-01 to
    # 2026-12-27 every new Linux install stopped here)
    env = None
    if not agent.read_env(ROOT / ".env").get("MUSIC_LIBRARY_PATH"):
        env = {**os.environ, "MUSIC_LIBRARY_PATH": NO_LIBRARY}
    listed = run(agent.compose_cmd(ROOT) + ["ps", "-q", *status, "backend"], env=env)
    if listed.returncode != 0:
        raise Stop("docker compose could not say what runs: " + node_said(listed))
    ids = out(listed).split()
    if not ids:
        return []
    # one line a container, its full id beside the label: matched by id, so
    # a container gone between the two reads drops out without shifting any
    inspected = run(["docker", "inspect", "--format",
                     '{{.Id}} {{index .Config.Labels "com.docker.compose.oneoff"}}', *ids])
    labelled = out(inspected)
    if inspected.returncode != 0 and not labelled:
        raise Stop("docker could not say what the backend's containers are: " + node_said(inspected))
    own = {full for full, _, label in (line.partition(" ") for line in labelled.splitlines()) if label == "False"}
    return [i for i in ids if any(full.startswith(i) for full in own)]


def node_running() -> bool:
    return bool(backend_ids("--status", "running"))


def ports_taken() -> List[str]:
    """The node's ports another program holds now."""
    taken = []
    for kind, ports in ((socket.SOCK_STREAM, TCP_PORTS), (socket.SOCK_DGRAM, UDP_PORTS)):
        for port in ports:
            with socket.socket(socket.AF_INET, kind) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("0.0.0.0", port))
                except OSError:
                    taken.append(f"{port}/{'tcp' if kind == socket.SOCK_STREAM else 'udp'}")
    return taken


def undervoltage_now() -> Optional[bool]:
    """A Raspberry Pi's supply under its voltage at this moment; None where
    the kernel has no such flag."""
    for device in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            if (device / "name").read_text().strip() == "rpi_volt":
                return (device / "in0_lcrit_alarm").read_text().strip() == "1"
        except OSError:
            continue
    return None


# -- root steps: printed, never run ----------------------------------------------------

def block(title: str, why: str, commands: List[str], undo: List[str]) -> None:
    """One root step as the person pastes it: commands only, whole, this
    machine's values in them — and its undo beside it."""
    say()
    say(f"── {title} " + "─" * max(4, 70 - len(title)))
    say(why)
    say()
    say("Paste into a terminal that may use sudo:")
    say()
    for line in commands:
        say(f"    {line}")
    say()
    say("To undo it later:")
    say()
    for line in undo:
        say(f"    {line}")
    say()


def group_takes_effect() -> str:
    """What gives this user the docker group, said after its block: a
    sign-in reads it — but this user's services (the host agent's) keep the
    groups they started with, and with lingering they run from the machine's
    start to its stop, whoever signs out."""
    if lingering():
        return ("then restart this machine (sudo reboot) and run ./sautium again: signing out is not enough here, "
                "this user's services run from the machine's start and take the group only when they start again")
    return ("then sign out of every session of this user, wait ten seconds and sign in again (the group is "
            "read at sign-in), and run ./sautium again")


def docker_socket_group() -> Optional[int]:
    """The group Docker's own socket is open to — None where Docker is
    reached another way (a DOCKER_HOST, a rootless daemon) or by root's."""
    if os.environ.get("DOCKER_HOST"):
        return None
    try:
        gid = os.stat("/var/run/docker.sock").st_gid
    except OSError:
        return None
    return gid or None


def manager_lacks_docker(proc: str = "/proc") -> bool:
    """Whether this user's service manager — where the host agent's units
    run — lacks the group Docker's socket is open to, though this terminal
    has it: a manager that started before the user joined the group (a
    lingering one, or a session kept open)."""
    gid = docker_socket_group()
    if gid is None or gid not in os.getgroups():
        return False
    pid = out(run(["systemctl", "show", f"user@{os.getuid()}.service", "-p", "MainPID", "--value"]))
    if not pid.isdigit() or pid == "0":
        return False
    try:
        with open(f"{proc}/{pid}/status", encoding="ascii", errors="replace") as f:
            groups = next((line.split()[1:] for line in f if line.startswith("Groups:")), None)
    except OSError:     # the manager went between the two reads
        return False
    return groups is not None and str(gid) not in groups


def lingering() -> bool:
    user = os.environ.get("USER") or str(os.getuid())
    return out(run(["loginctl", "show-user", user, "-p", "Linger"])).endswith("=yes")


AUTOMOUNT_RULE = """\
# Sautium: a plugged disk is mounted read-only for the music library
# (written by ./sautium; installed by the person, as root).
# USB storage and the card slot; the script leaves the system's own medium
# and anything already mounted alone. Every event but a removal: a card put
# into a reader that was already plugged in is a "change", never an "add".
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", ENV{ID_FS_USAGE}=="filesystem", TAG+="systemd", ENV{SYSTEMD_WANTS}+="sautium-automount@%k.service"
ACTION!="remove", SUBSYSTEM=="block", KERNEL=="mmcblk[0-9]*", ENV{ID_FS_USAGE}=="filesystem", TAG+="systemd", ENV{SYSTEMD_WANTS}+="sautium-automount@%k.service"
# A volume the system names no filesystem on at all (none found, or the marks
# of two: a quick format over an older one) is the script's to say; one that
# is named and is no filesystem of files (swap, an encrypted volume) is not.
# No size: a card reader's empty slot. Never an optical drive: an empty tray
# and an audio CD are no volume a format was lost on.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", KERNEL!="sr[0-9]*", ENV{ID_FS_USAGE}!="?*", ATTR{size}!="0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="sautium-automount@%k.service"
ACTION!="remove", SUBSYSTEM=="block", KERNEL=="mmcblk[0-9]*", ENV{ID_FS_USAGE}!="?*", ATTR{size}!="0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="sautium-automount@%k.service"
# A USB card reader keeps its device when the card is pulled, with no size.
# systemd is told the device is not there then (as it is told of an optical
# drive with no disc), so the unit bound to it stops with the card — what it
# mounted is unmounted, what it said of a card is taken back — and the next
# card starts it afresh. The state follows the medium, not the reader.
# Only a device whose medium can leave it, by the kernel's own word
# (removable): a fixed disk that reports no size for a moment — a
# revalidation after a reset — is a disk that is still there, and nothing
# mounted from it is to be taken away. An optical drive is systemd's own.
ACTION!="remove", SUBSYSTEM=="block", SUBSYSTEMS=="usb", KERNEL!="sr[0-9]*", ATTR{removable}=="1", ATTR{size}=="0", ENV{SYSTEMD_READY}="0"
"""

AUTOMOUNT_UNIT = """\
# Sautium: one plugged disk, mounted read-only while it is there
# (written by ./sautium; installed by the person, as root). Bound to the
# disk's device: it stops when the device goes — a disk pulled, or a card
# pulled from a reader that stays (the rule says such a device is not there).
[Unit]
Description=Sautium: a plugged disk, mounted read-only (%I)
BindsTo=dev-%i.device
After=dev-%i.device

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/lib/sautium/automount mount %I
ExecStop=/usr/local/lib/sautium/automount unmount %I
"""

# The one program of Sautium's that runs as root, and only when a disk is
# plugged in or pulled. It mounts read-only, never writes to the disk, and
# takes nothing from the disk into a command but its UUID, checked first.
# What it writes for the node is under its base folder, which the node has
# read-only: a mounted volume's label (.names/<mount point>) and, for a
# volume it did not mount, .unread/<kernel name> — the boot's id, the
# filesystem's type as blkid names it, the label, the driver that was tried
# (so that "NTFS, and no ntfs-3g here" is told from "ntfs-3g refused it"),
# each cut here and read as a stranger's text there
# (backend/library_root.py). The unit stays active for such a volume, so
# that its stop at the pull takes the file away. Where blkid names no
# filesystem the type line is one of the script's own two words:
# `ambivalent` (wipefs lists the marks of more than one), `unknown` (it lists
# none; said only of a volume that can be one of files, see the script).
# Never by `blkid -p`'s exit: 8 for two marks on an older util-linux, 2 for
# the same disk on 2.41 (Debian trixie), as for a blank one.
AUTOMOUNT_SCRIPT = """\
#!/bin/sh
# Sautium: mount a plugged disk read-only under {base}/<its UUID>, for the
# music library to read (written by ./sautium; installed by the person, as
# root, at /usr/local/lib/sautium/automount). Called by the unit
# sautium-automount@<kernel name>.service with "mount" or "unmount".
set -eu
BASE={base}
OWNER={uid}:{gid}
STATE={state}
SYSFS={sysfs}
verb="${{1:-}}"
name="${{2:-}}"
case "$name" in ""|*[!A-Za-z0-9]*) exit 64 ;; esac     # a kernel name, nothing else
dev="/dev/$name"

# A volume that is not mounted here is said to Sautium, and why to the
# journal: $1 the reason, $2 the driver that was tried ("-": none was). Four
# lines — the boot's id, the filesystem as blkid names it, the label, the
# driver — each one line whatever the disk says of itself.
unread() {{
    mkdir -p "$BASE/.unread"
    said=$(printf '%s' "$type" | head -c 16)
    case "$said" in ""|*[!a-z0-9_]*) said=unknown ;; esac
    label=$(blkid -o value -s LABEL "$dev" 2>/dev/null | head -c 120 | tr -d '\\n' || true)
    {{
        cat /proc/sys/kernel/random/boot_id
        printf '%s\\n%s\\n%s\\n' "$said" "$label" "$2"
    }} > "$BASE/.unread/.$name.tmp"
    mv -f "$BASE/.unread/.$name.tmp" "$BASE/.unread/$name"
    echo "sautium-automount: $name ($said) is not mounted: $1" >&2
    exit 0
}}

if [ "$verb" = unmount ]; then
    rm -f "${{BASE:?}}/.unread/$name" "${{BASE:?}}/.unread/.$name.tmp"
    [ -r "$STATE/$name" ] || exit 0
    point=$(cat "$STATE/$name")
    case "$point" in ""|*[!A-Za-z0-9-]*) exit 64 ;; esac
    umount -l "${{BASE:?}}/${{point:?}}" 2>/dev/null || true
    rmdir "${{BASE:?}}/${{point:?}}" 2>/dev/null || true
    rm -f "${{BASE:?}}/.names/${{point:?}}" "${{STATE:?}}/$name"
    exit 0
fi
[ "$verb" = mount ] || exit 64
[ -b "$dev" ] || exit 0
rm -f "${{BASE:?}}/.unread/$name"      # what a start cut short left under this name

# Never the medium the system runs from, never what something else mounted
# or a line of /etc/fstab mounts (the setup's own line mounts its disk at the plug)
root_src=$(findmnt -n -o SOURCE / || true)
root_disk=$(lsblk -n -o PKNAME "$root_src" 2>/dev/null | head -n 1 || true)
dev_disk=$(lsblk -n -o PKNAME "$dev" 2>/dev/null | head -n 1 || true)
[ -n "$dev_disk" ] || dev_disk="$name"
if [ -n "$root_disk" ] && [ "$dev_disk" = "$root_disk" ]; then exit 0; fi
if [ "$dev" = "$root_src" ]; then exit 0; fi
if findmnt -n -S "$dev" >/dev/null 2>&1; then exit 0; fi
if findmnt --fstab -n -S "$dev" >/dev/null 2>&1; then exit 0; fi
# A whole disk that holds partitions is not a volume, whatever signature an
# earlier format left on it (lsblk's own tree: blkid reads a FAT volume's
# boot sector as a partition table)
if [ "$(lsblk -n -o NAME "$dev" 2>/dev/null | wc -l)" -gt 1 ]; then exit 0; fi

type=$(blkid -o value -s TYPE "$dev" || true)
uuid=$(blkid -o value -s UUID "$dev" || true)
if [ -z "$type" ]; then
    # No filesystem the system names. The person plugged a disk in and is
    # owed why it shows nothing — but never for what is no volume of files:
    # an eMMC's own areas; an empty reader slot and an extended partition's
    # container (under 1 MiB)
    case "$name" in mmcblk*boot*|mmcblk*rpmb) exit 0 ;; esac
    size=$(lsblk -n -d -b -o SIZE "$dev" 2>/dev/null | head -n 1 | tr -d ' ' || true)
    case "$size" in ""|*[!0-9]*) exit 0 ;; esac
    [ "$size" -ge 1048576 ] || exit 0
    # What is on it, as wipefs lists it (read only): a filesystem once for
    # each offset it is found at, and a partition table's signature, which a
    # FAT or NTFS boot sector carries too — no filesystem (libblkid's
    # partition probers; `minix` names a filesystem as well, so it counts)
    if ! listed=$(wipefs --no-act --noheadings --parsable --output TYPE "$dev"); then
        echo "sautium-automount: $name: no filesystem named, and wipefs could not list its signatures" >&2
        exit 0
    fi
    marks=$(printf '%s\\n' "$listed" | grep -v -x -e '' -e aix -e atari -e bsd -e dos -e gpt -e mac -e PMBR \\
            -e sgi -e solaris -e sun -e ultrix -e unixware | sort -u)
    count=0
    [ -z "$marks" ] || count=$(printf '%s\\n' "$marks" | wc -l)
    case "$count" in
        0)  ;;
        1)  echo "sautium-automount: $name: no filesystem named, and wipefs finds $marks" >&2
            exit 0 ;;
        *)  type=ambivalent
            unread "it carries the marks of more than one filesystem (wipefs lists them)" - ;;
    esac
    # None found. Beside other partitions, only one whose type is for data:
    # a disk Windows partitioned carries a reserved partition with nothing on
    # it next to its NTFS one, and others a boot or recovery partition —
    # nobody put music there. A disk's only volume is said whatever its type.
    # The type is the partition table's, by partx: udev exports none for a
    # partition its probe found no filesystem on, which this one is.
    if [ "$dev_disk" != "$name" ] && [ "$(lsblk -n -o NAME "/dev/$dev_disk" 2>/dev/null | wc -l)" -gt 2 ]; then
        number=$(cat "$SYSFS/class/block/$name/partition" 2>/dev/null || true)
        case "$number" in ""|*[!0-9]*) exit 0 ;; esac
        if ! parttype=$(partx -g -o TYPE -n "$number" "/dev/$dev_disk"); then
            echo "sautium-automount: $name: no filesystem named, and partx could not read its partition type" >&2
            exit 0
        fi
        parttype=$(printf '%s' "$parttype" | head -n 1 | tr -d ' ' | tr 'A-F' 'a-f')
        case "$parttype" in
            ebd0a0a2-b9e5-4433-87c0-68b6b72699c7) ;;    # GPT: Microsoft basic data (FAT, exFAT, NTFS)
            0fc63daf-8483-4772-8e79-3d69d8477de4) ;;    # Linux filesystem
            933ac7e1-2eb4-4f13-b844-0e14e2aef915) ;;    # Linux /home
            48465300-0000-11aa-aa11-00306543ecac) ;;    # Apple HFS+
            7c3457ef-0000-11aa-aa11-00306543ecac) ;;    # Apple APFS
            0x1|0x4|0x6|0x7|0xb|0xc|0xe|0x83|0xaf) ;;   # MBR: FAT, NTFS and exFAT, Linux, HFS
            *) exit 0 ;;
        esac
    fi
    unread "no filesystem is found on it" -
fi
safe="ro,nosuid,nodev,noexec"
owned="uid=${{OWNER%%:*}},gid=${{OWNER##*:}},fmask=0133,dmask=0022"
# FAT keeps its stamps in local time: pinned to UTC, a file's stamp is the
# same number at every mount, whatever this machine's zone or summer time.
# NTFS by ntfs-3g where it is installed: the kernel's ntfs3 refuses a stick
# as Windows formats one (seen on 6.12 and later), and what ntfs-3g refuses
# is said, never handed to a second parser
case "$type" in
    vfat)  fs=vfat;  opts="$safe,$owned,tz=UTC" ;;
    exfat) fs=exfat; opts="$safe,$owned,time_offset=0" ;;
    ntfs)  if command -v ntfs-3g >/dev/null 2>&1; then fs=ntfs-3g; else fs=ntfs3; fi
           opts="$safe,$owned" ;;
    ext4)  fs=ext4;  opts="$safe,noload" ;;
    swap|crypto_LUKS|LVM2_member|linux_raid_member|zfs_member) exit 0 ;;   # no filesystem of files
    *) unread "not a format this script mounts (FAT, exFAT, NTFS, ext4)" - ;;
esac
case "$uuid" in ""|*[!A-Za-z0-9-]*) unread "it has no UUID to name its mount point by" - ;; esac

point="$uuid"
if findmnt -n "$BASE/$point" >/dev/null 2>&1; then point="$uuid-$name"; fi   # a second volume claiming the UUID
mkdir -p "$BASE/.names" "$STATE"
mkdir -p "$BASE/$point"
# The volume's label, a stranger's text, as a file the node reads as text —
# before the mount, whose change of the mount table is what wakes the node
blkid -o value -s LABEL "$dev" 2>/dev/null | head -c 120 > "$BASE/.names/$point" || true
if ! mount -t "$fs" -o "$opts" "$dev" "$BASE/$point"; then
    # An exFAT driver that does not know time_offset: mounted without it, said
    if [ "$fs" = exfat ] && mount -t exfat -o "$safe,$owned" "$dev" "$BASE/$point"; then
        echo "sautium-automount: $name mounted without time_offset (this kernel's exfat refused it)" >&2
    else
        rm -f "${{BASE:?}}/.names/${{point:?}}"
        rmdir "${{BASE:?}}/${{point:?}}" 2>/dev/null || true
        unread "mount -t $fs refused it" "$fs"
    fi
fi
printf '%s\\n' "$point" > "$STATE/$name"
"""


def automount_files(folder: Path, uid: int, gid: int, base: str = AUTOMOUNT_BASE,
                    state: str = "/run/sautium-automount", sysfs: str = "/sys") -> Dict[str, Path]:
    """The automount's three files, written into ./host/automount for the
    person to read and install."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = {"rule": folder / "99-sautium-automount.rules",
             "unit": folder / "sautium-automount@.service",
             "script": folder / "automount"}
    agent._write_private(files["rule"], AUTOMOUNT_RULE.encode(), 0o644)
    agent._write_private(files["unit"], AUTOMOUNT_UNIT.encode(), 0o644)
    agent._write_private(files["script"],
                         AUTOMOUNT_SCRIPT.format(base=shlex.quote(base), uid=uid, gid=gid,
                                                 state=shlex.quote(state),
                                                 sysfs=shlex.quote(sysfs)).encode(), 0o755)
    return files


# Where the person's paste puts the three files; world-readable there
AUTOMOUNT_PLACES = {"rule": "/etc/udev/rules.d/99-sautium-automount.rules",
                    "unit": "/etc/systemd/system/sautium-automount@.service",
                    "script": "/usr/local/lib/sautium/automount"}


def automount_installed() -> bool:
    return (os.path.exists(AUTOMOUNT_PLACES["rule"]) and os.path.exists(AUTOMOUNT_PLACES["script"])
            and os.path.isdir(AUTOMOUNT_BASE))


def automount_stale(files: Dict[str, Path], places: Dict[str, str] = None) -> bool:
    """Whether an installed automount is not the one this setup writes: any
    of the three files differs from its bytes here (an earlier release's
    script knows no ntfs-3g, or says nothing of a disk it could not mount or
    of one it finds no one filesystem on)."""
    def same(kind: str) -> bool:
        try:
            with open((places or AUTOMOUNT_PLACES)[kind], "rb") as f:
                return f.read(65536) == files[kind].read_bytes()
        except OSError:
            return False
    return not all(same(kind) for kind in files)


# What takes the automount back: one list, printed beside the block and by `remove`
AUTOMOUNT_UNDO = ["sudo rm -f /etc/udev/rules.d/99-sautium-automount.rules",
                  "sudo rm -f /etc/systemd/system/sautium-automount@.service",
                  "sudo rm -f /usr/local/lib/sautium/automount",
                  "sudo systemctl daemon-reload",
                  "sudo udevadm control --reload"]


def automount_block(files: Dict[str, Path], update: bool = False) -> None:
    # Short lines: a line a terminal or a chat wrapped arrives as two commands
    # (seen: `install` without its destination). The folders go in variables.
    title, why = ("Plugged disks (optional)",
                  "So that a USB disk or a card with music appears in Sautium when it is plugged in, three small\n"
                  "files go into the system. They mount a plugged disk read-only and never write to it.\n")
    if update:
        title, why = ("Plugged disks: an update of the automount",
                      "The three small files that mount a plugged disk are an earlier release's. This release's\n"
                      "open a disk formatted by Windows where the old ones could not, and tell Sautium of a disk\n"
                      "they could not open or tell the format of. A disk that is plugged in now stays as it is\n"
                      "until it is plugged in again.\n")
    block(title, why + f"Read them first: {files['rule'].parent}/",
          [f"A={shlex.quote(str(files['rule'].parent))}",
           f"B={AUTOMOUNT_BASE}",
           'sudo install -d -m 0755 "$B" "$B/.names" "$B/.unread"',
           "sudo install -d -m 0755 /usr/local/lib/sautium",
           f'sudo install -m 0755 "$A/{files["script"].name}" /usr/local/lib/sautium/',
           f'sudo install -m 0644 "$A/{files["rule"].name}" /etc/udev/rules.d/',
           f'sudo install -m 0644 "$A/{files["unit"].name}" /etc/systemd/system/',
           "sudo systemctl daemon-reload",
           "sudo udevadm control --reload"],
          AUTOMOUNT_UNDO)


def ntfs_3g() -> bool:
    """Whether the userspace NTFS driver is installed — looked for where
    root's mount finds it, which a person's own PATH may leave out."""
    return shutil.which("ntfs-3g", path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin") is not None


# -- the roots -------------------------------------------------------------------------

# What a container has of its own: a root that is one of these, or holds one
OWN_OF_THE_SYSTEM = ("/", "/app", "/home", "/usr", "/var", "/run", "/etc", "/proc", "/sys", "/dev",
                     "/bin", "/sbin", "/lib", "/lib64", "/boot", "/root", "/opt", "/srv", "/tmp")
# Broader than a folder a person would call music
TOO_BROAD = ("/mnt", "/media", "/run/media")


def root_refusal(path: str, checkout: Path = ROOT, docker_root: Optional[str] = None) -> Optional[str]:
    """Why `path` may not be a root the node reads music under, or None. The
    roots are the mount, and the mount is the boundary: nothing that is, or
    holds, a part of the system, Docker's own data or this checkout, and
    nothing as broad as a whole home. The name itself may be any a folder
    has — a space, any alphabet — but for the two characters the roots' list
    and the compose file read as their own (`:` and `$`)."""
    if not os.path.isabs(path):
        return "give the folder's whole path, from /"
    if re.search(r"[:$]", path) or not path.isprintable():
        return "the path has a character the setup cannot carry (a colon, a $ or a control character)"
    real = os.path.realpath(path)
    if re.search(r"[:$]", real) or not real.isprintable():
        return "the folder it leads to has a character the setup cannot carry (a colon, a $ or a control character)"
    if not os.path.isdir(real):
        closed = next((p for p in reversed(Path(real).parents) if p.is_dir() and not os.access(p, os.X_OK)), None)
        return (f"{printable(str(closed))}, on the way to it, does not let this user in" if closed
                else "there is no such folder")
    # A mount a person makes with FUSE (rclone, sshfs) is theirs alone, root's
    # neither: Docker cannot bind it, and the node named with it never starts
    kind, _, options = out(run(["findmnt", "-n", "-o", "FSTYPE,OPTIONS", "-T", real])).partition(" ")
    if kind.startswith("fuse") and re.search(r"\buser_id=[1-9]", options) and "allow_other" not in options:
        return ("it is mounted for this user alone, and Docker may not open it: mount it with the option allow_other "
                "(user_allow_other in /etc/fuse.conf permits it)")
    parts = Path(real).parts

    def holds_or_is(own: str) -> bool:
        own_real = os.path.realpath(own)
        return real == own_real or (own_real + "/").startswith(real.rstrip("/") + "/")

    def inside(own: str) -> bool:
        return (real + "/").startswith(os.path.realpath(own).rstrip("/") + "/")

    for own in OWN_OF_THE_SYSTEM + (str(checkout),):
        if holds_or_is(own):
            return f"it is, or holds, {own}: a folder of the system or of Sautium itself, not a folder of music"
    if inside(str(checkout)):
        return "it lies inside the Sautium folder"
    if docker_root and (holds_or_is(docker_root) or inside(docker_root)):
        return (f"it is, holds or lies inside Docker's own data ({docker_root}): every container's files "
                "would be readable there. Name the folder the music is in")
    # /home/<user>; /media/<user> and /run/media/<user>, where a desktop
    # mounts a person's disks — but a disk mounted AT /media/<name> is a disk
    if real in TOO_BROAD or (len(parts) == 3 and parts[1] == "home") or (
            len(parts) == 3 and parts[1] == "media" and real != AUTOMOUNT_BASE and not os.path.ismount(real)) or (
            len(parts) == 4 and parts[1:3] == ("run", "media")):
        return "it is a whole home or every mounted disk at once: name the folder the music is in"
    for system in ("/proc", "/sys", "/dev", "/run", "/etc", "/usr", "/boot", "/bin", "/sbin", "/lib"):
        # A desktop mounts a signed-in person's disks under /run/media/<user>/<disk>
        if inside(system) and not (system == "/run" and len(parts) >= 5 and parts[1:3] == ("run", "media")):
            return f"it lies inside {system}"
    return None


def quoted(text: str) -> str:
    """A string as YAML's double-quoted scalar and JSON both read it: the
    letters themselves, never an escape a YAML reader would not join."""
    return json.dumps(text, ensure_ascii=False)


def cut_label(text: str) -> str:
    """A volume's label as the setup carries it: a stranger's text, its
    first 120 bytes, nothing a terminal or a file would read as control."""
    cut = text.encode("utf-8", "replace")[:120].decode("utf-8", "ignore")
    return "".join(c for c in cut if c.isprintable()).strip()


def root_label(root: str) -> str:
    """The label of the volume mounted AT `root` (a disk a line of /etc/fstab
    mounts there), "" where the root is a plain folder or the volume has
    none. findmnt reads it without root; the node in its container cannot."""
    try:
        mount = json.loads(out(run(["findmnt", "-J", "-o", "TARGET,LABEL", "-T", root])))["filesystems"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        return ""
    return cut_label(str(mount.get("label") or "")) if mount.get("target") == root else ""


def roots_override(roots: List[str], labels: Optional[Dict[str, str]] = None) -> str:
    """The compose override that gives the node its roots: each bound
    read-only at its own host path, `rslave` so a disk mounted beneath one
    later reaches the container, and their list in the node's environment.
    Lives in ./host/, which no container mounts: the node cannot widen it.
    A root whose folder is gone must never stop the node's start (Docker
    refuses a bind whose source is not there — at an update, at the machine's
    own boot): `create_host_path` makes an empty folder in its place, and an
    empty root is a library that is away. `labels`: a root's volume label
    where it is a mount point, for the node to show (it cannot ask)."""
    lines = ["# Written by ./sautium: the folders this node may read music from.",
             "# Each is mounted read-only at its own path; change them with",
             "# ./sautium --music <folder> and ./sautium roots --forget <folder>,",
             "# never by hand.",
             "services:", "  backend:", "    environment:",
             f"      SAUTIUM_LIBRARY_ROOTS: {quoted(':'.join(roots))}"]
    known = {root: label for root, label in (labels or {}).items() if root in roots and label}
    if known:
        # JSON inside a YAML string; a `$` is compose's own letter, doubled to mean itself
        text = quoted(json.dumps(known, ensure_ascii=False, sort_keys=True)).replace("$", "$$")
        lines.append(f"      SAUTIUM_LIBRARY_ROOT_LABELS: {text}")
    # The automount's folder before the automount is installed is named and
    # not bound: made by Docker, it would read as an automount half installed
    bound = [r for r in roots if r != AUTOMOUNT_BASE or os.path.isdir(r)]
    if bound:
        lines.append("    volumes:")
    for root in bound:
        lines += ["      - type: bind", f"        source: {quoted(root)}",
                  f"        target: {quoted(root)}", "        read_only: true",
                  "        bind:", "          propagation: rslave", "          create_host_path: true"]
    return "\n".join(lines) + "\n"


def _override_value(override: Path, key: str):
    """One environment value of the override an earlier run wrote, as the
    JSON string it was written as; None where the file or the line is not there."""
    raw = agent._read_bounded(override, 65536) or b""
    match = re.search(rf'^\s*{key}: (".*")\s*$', raw.decode("utf-8", "replace"), re.M)
    try:
        return json.loads(match.group(1)) if match else None
    except ValueError:
        return None


def held_roots(override: Path) -> List[str]:
    """The roots an earlier run wrote: the override file is their record."""
    return [r for r in (_override_value(override, "SAUTIUM_LIBRARY_ROOTS") or "").split(":") if r]


def held_labels(override: Path) -> Dict[str, str]:
    """The labels an earlier run read: kept for a root whose disk is not
    plugged in at this run."""
    try:
        found = json.loads((_override_value(override, "SAUTIUM_LIBRARY_ROOT_LABELS") or "{}").replace("$$", "$"))
    except ValueError:
        return {}
    return {str(k): cut_label(str(v)) for k, v in found.items()} if isinstance(found, dict) else {}


def write_roots(roots: List[str]) -> None:
    """The override for `roots`, each root's label read now or kept from the
    run before."""
    path = ROOT / ROOTS_OVERRIDE
    labels = held_labels(path)
    for root in roots:
        label = root_label(root)
        if label:
            labels[root] = label
    agent._write_private(path, roots_override(roots, labels).encode(), 0o644)


def root_state(root: str, mount_points: List[str]) -> str:
    """"there", "empty" or "gone": a root that is not a folder is gone (the
    node's next start makes an empty one in its place); a folder with
    nothing in it and no disk mounted on it is empty — its disk is not
    plugged in, or what was there was removed. The automount's folder holds
    plugged disks, and none is not a library gone."""
    if not os.path.isdir(root):
        return "gone"
    if root == AUTOMOUNT_BASE or root in mount_points:
        return "there"
    try:
        with os.scandir(root) as entries:
            return "there" if next(entries, None) is not None else "empty"
    except OSError:
        return "there"


def root_lines(roots: List[str], findmnt_rn: str, labels: Dict[str, str],
               stepped: Optional[List[str]] = None, held: Optional[Dict[str, bool]] = None,
               forgotten: Optional[List[str]] = None) -> List[str]:
    """What `status` and `roots` say of each root: there, empty or gone, what
    is mounted on or under it (each mount under the root it lies in — the
    nearest, where one root lies in another), its label. A root that is itself a mount point
    is named as that — the node holds what was mounted there at its start —,
    and `stepped` are the roots the setup has a step for (the line of before
    2026-11-24, whose mount point is the root whether its disk is in or out;
    a disk someone mounted by hand). `held`: for each empty root, whether the
    node's library holds copies from it (held_by_the_node) — one it never
    read is a new folder, not a library that is away; where the node gave no
    answer the root is said as one that may have lost its music. `forgotten`:
    the mount points of the setup's old lines no root names
    (forgotten_old_lines), whose disks never appear in Sautium."""
    mounted = mounts_under(roots, findmnt_rn)
    points = [mount_target(line) for line in mounted]
    owner = [max((r for r in roots if p == r or p.startswith(r.rstrip("/") + "/")), key=len) for p in points]
    lines = []
    for root in roots:
        state = root_state(root, points)
        if root == AUTOMOUNT_BASE and state == "gone":
            lines.append(f"Music root {root}: plugged disks — the automount is not installed ({STEPS_COMMAND} shows how)")
        elif root != AUTOMOUNT_BASE and (root in points or (OLD_BOOT_MOUNT_POINT.fullmatch(root)
                                                            and root in (stepped or []))):
            lines.append(f"Music root {root}: a disk mounted at the root itself — Sautium sees it only as it was "
                         "when Sautium started" + (" (./sautium shows the step)" if root in (stepped or []) else ""))
        elif state == "there":
            label = f'  "{printable(labels[root])}"' if labels.get(root) else ""
            lines.append(f"Music root {root}: there{label}" + ("  (plugged disks)" if root == AUTOMOUNT_BASE else ""))
        elif state == "empty" and (held or {}).get(root) is False:
            lines.append(f"Music root {root}: empty — nothing is in it yet")
        else:
            lines.append(f"Music root {root}: {state} — its disk is not mounted, or the folder was removed. "
                         f"Its albums show as not connected. To forget it: ./sautium roots --forget {shlex.quote(root)}")
        lines += ["  mounted: " + printable(line) for line, of in zip(mounted, owner) if of == root]
    return lines + [f"A line of /etc/fstab mounts the disk {OLD_BOOT_MOUNT_POINT.fullmatch(point).group(1)} at "
                    f"{point}, where Sautium does not look: it never appears in Sautium (./sautium shows the step)"
                    for point in forgotten or []]


def held_by_the_node() -> Optional[Dict[str, bool]]:
    """For each root the node lists as an empty folder: whether its library
    holds copies from under it. The node's own answer (the folder sheet's
    listing), read as a stranger's; None where it gave none."""
    asked = signed_get("/api/settings/library/folders")
    places = asked.get("places") if isinstance(asked, dict) else None
    if not isinstance(places, list):
        return None
    return {p["path"]: p["held"] for p in places
            if isinstance(p, dict) and isinstance(p.get("path"), str) and isinstance(p.get("held"), bool)}


def refuse_root_of(music: str, docker_root: Optional[str]) -> None:
    why = root_refusal(music, docker_root=docker_root)
    if why:
        raise Stop(f"--music {music}: {why}")


def chosen_roots(music: Optional[str], held: List[str], docker_root: Optional[str] = None) -> List[str]:
    """The roots of this install: the folders an earlier run named, a folder
    named now, and — always — the automount's folder, where plugged disks
    appear once the person installed the automount."""
    roots = [r for r in held if r != AUTOMOUNT_BASE]
    if music:
        refuse_root_of(music, docker_root)
        real = os.path.realpath(music)
        inside = next((r for r in roots + [AUTOMOUNT_BASE] if real == r or real.startswith(r.rstrip("/") + "/")), None)
        if inside is None:
            roots.append(real)
        elif real != inside:
            say(f"{music} is inside {inside}, which this node already reads: add it as a music folder "
                "in Sautium (More › Library).")
    return roots + [AUTOMOUNT_BASE]


def keeps_music_line(held: Dict[str, str]) -> bool:
    """An install whose .env names its music folder (made by hand, before the
    setup) keeps reading it there: no roots, no folder to pick in the Web UI.
    Roots would move every file to another path, and the library would be
    read again from its first file."""
    return held.get("MUSIC_LIBRARY_PATH", "") not in ("", NO_LIBRARY)


def birth_of(held: Dict[str, str], asked: Optional[str], read: Optional[str], volume_exists: bool) -> Optional[str]:
    """The preset this node is, or will be, born with: what its .env holds
    once it lives; before that, --preset when given, else an earlier run's
    line, else what was read off the machine."""
    line = held.get("SAUTIUM_BIRTH_PRESET", "").strip().lower()
    if line not in ("", "nano"):
        raise Stop(f".env's SAUTIUM_BIRTH_PRESET is {printable(line)!r}: the setup knows nano, or no such line")
    if volume_exists:
        return line or None
    if asked:
        return "nano" if asked == "nano" else None
    if "SAUTIUM_BIRTH_PRESET" in held:
        return line or None
    return read


# -- .env ------------------------------------------------------------------------------

def database_volume_exists() -> bool:
    """Whether this node's database was ever born: its volume is there. The
    project's name as compose itself derives it, where the files resolve;
    the folder's name before the first .env exists."""
    project = None
    resolved = run(agent.compose_cmd(ROOT) + ["config", "--format", "json"])
    if resolved.returncode == 0:
        try:
            project = json.loads(out(resolved)).get("name")
        except ValueError:
            project = None
    project = project or re.sub(r"[^a-z0-9_-]", "", ROOT.name.lower())
    names = out(run(["docker", "volume", "ls", "--format", "{{.Name}}",
                     "--filter", f"label=com.docker.compose.project={project}"]))
    return any("postgres" in name for name in names.split())


def env_plan(held: Dict[str, str], *, preset: Optional[str], asked_preset: Optional[str],
             ram_gib: float, assistant: str, volume_exists: bool,
             roots: bool = True, hqplayer: Optional[str] = None) -> Dict[str, Optional[str]]:
    """The keys the setup owns and their values, given what .env holds — None
    for a key that is to have no line (PostgreSQL's, where the compose
    file's own defaults fit this machine's memory). A key
    it does not own is never in the plan. The database's password is made
    only at the volume's birth, and a node that already lives is not born
    again: `preset` (birth_of) is written only before that birth. What the
    IMAGE carries follows the birth at first, what .env holds afterwards,
    and `asked_preset` (--preset) whenever it is given — the way an install
    set up without the models gets them. `roots` false (keeps_music_line):
    the music line and the compose files stay as they are. `hqplayer`:
    HQPlayer Desktop's folder on this machine (hqplayer_folder), named for
    the playback diagnostics where .env names none — a line of the person's
    own, an empty one included, is theirs."""
    plan: Dict[str, Optional[str]] = {}
    if "POSTGRES_PASSWORD" not in held and not volume_exists:
        plan["POSTGRES_PASSWORD"] = secrets.token_urlsafe(24)
    plan.update(machine_tier.pg_settings(ram_gib))
    if not volume_exists and (preset or "SAUTIUM_BIRTH_PRESET" in held):
        plan["SAUTIUM_BIRTH_PRESET"] = preset or ""
    plan.update(image_choice(held, preset=preset, asked_preset=asked_preset, assistant=assistant))
    # One variant carries both agents' CLIs, so either name says the same of
    # the image; which agent answers is the Web UI's pick
    carried = "true" if assistant != "none" else "false"
    plan["CLAUDE_CODE_ENABLED"] = carried
    plan["CODEX_CLI_ENABLED"] = carried
    if "DEFAULT_PROVIDER" not in held:
        plan["DEFAULT_PROVIDER"] = "none"
    if hqplayer and "HQPLAYER_DATA_DIR" not in held:
        plan["HQPLAYER_DATA_DIR"] = hqplayer
    if roots:
        plan["COMPOSE_FILE"] = f"{COMPOSE_FILE}:{ROOTS_OVERRIDE}"
        # The base file's own mount needs a folder: an empty one of the
        # node's, while the node reads its music under the roots
        plan["MUSIC_LIBRARY_PATH"] = NO_LIBRARY
    elif "COMPOSE_FILE" not in held:
        plan["COMPOSE_FILE"] = COMPOSE_FILE
    return plan


def hqplayer_folder() -> Optional[str]:
    """HQPlayer Desktop's own folder on this machine — its settings and its
    log, which the playback diagnostics read through the compose files'
    read-only mount — where this user runs it: `~/.hqplayer`."""
    folder = Path.home() / ".hqplayer"
    return str(folder) if folder.is_dir() and not folder.is_symlink() else None


def image_choice(held: Dict[str, str], *, preset: Optional[str], asked_preset: Optional[str],
                 assistant: str) -> Dict[str, str]:
    """What the image carries, as .env records it: the birth's at first,
    what .env holds afterwards, `asked_preset` (--preset) whenever given."""
    if asked_preset is not None:
        small = asked_preset == "nano"
    elif "SAUTIUM_IMAGE_MODELS" in held:
        small = held["SAUTIUM_IMAGE_MODELS"] == "0"
    else:
        small = preset == "nano"
    return {"SAUTIUM_IMAGE_MODELS": "0" if small else "1", "SAUTIUM_IMAGE_STREAMING": "0" if small else "1",
            "SAUTIUM_IMAGE_ASSISTANT_CLI": "0" if assistant == "none" else "1"}


def write_env(plan: Dict[str, Optional[str]]) -> List[str]:
    """.env brought to the plan; the keys set. A key the plan gives no line
    (None) is removed where it has one, and that is said here: compose then
    reads its file's own default."""
    path = ROOT / ".env"
    if not path.exists():
        agent._write_private(path, b"# Sautium on this machine. Written by ./sautium; your own lines are kept.\n")
    changed, removed = agent.apply_env(path, plan)
    os.chmod(path, 0o600)
    if removed:
        say(f".env: {', '.join(removed)} removed: this machine's memory fits the compose file's "
            f"default{'s' if len(removed) > 1 else ''}")
    return changed


# -- state, build, start ---------------------------------------------------------------

def state_path() -> Path:
    return agent.host_dir(ROOT) / "setup.state"


def load_state() -> dict:
    raw = agent._read_bounded(state_path(), 65536)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def save_state(state: dict) -> None:
    agent.host_dir(ROOT).mkdir(mode=0o700, exist_ok=True)
    agent._write_private(state_path(), json.dumps(state, indent=1, sort_keys=True).encode())


def image_key(env: Dict[str, str]) -> str:
    """What decides the image: the commit and the three arguments."""
    args = ",".join(env.get(key, "1") for _, key in agent.IMAGE_ARGS)
    return f"{agent.head(ROOT)}:{args}"


def wait_for(pid: int) -> None:
    """Block until `pid` ends — by its own descriptor, never by looking for
    its name in a process list."""
    try:
        fd = os.pidfd_open(pid)
    except (ProcessLookupError, OSError):
        return
    try:
        import select
        select.select([fd], [], [])
    finally:
        os.close(fd)


def born(pid: int) -> Optional[str]:
    """When the process `pid` started, in the kernel's own ticks since boot
    (/proc/<pid>/stat, the field after the name's last bracket + 20) — what
    tells a build this setup started from another process that has since
    been given its number."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as f:
            return f.read(4096).rsplit(b")", 1)[1].split()[19].decode()
    except (OSError, ValueError, IndexError):
        return None


def image_built(state: dict, env: Dict[str, str]) -> bool:
    """Whether the image this commit and these choices make is built and
    still there: a run again builds nothing. Built by this setup (its own
    record), or by the host agent's update, which names its image
    `<release>-<commit12>` in .env and builds what .env's choices say."""
    image = agent.image_of(ROOT)
    images = agent.release_images()
    described = run(["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image])
    if described.returncode != 0:
        return False
    # Docker prints null for an image with no labels
    said = out(described)
    said = (json.loads(said) if said.startswith("{") else {}).get(images.LABEL_VARIANT)
    by_setup = state.get("built") == image_key(env)
    # An image says what it carries (a pulled one, and one this release's
    # agent built); one an earlier agent built says nothing, and is taken by
    # what .env held when it was read
    held = agent.read_env(ROOT / ".env")
    carries = (said == images.variant(*(env.get(key, "") for _, key in agent.IMAGE_ARGS)) if said is not None
               else all(held.get(key, "1") == env.get(key, "1") for _, key in agent.IMAGE_ARGS))
    return by_setup or (image.endswith(f"-{agent.head(ROOT)[:12]}") and carries)


def image_plan(env: Dict[str, str]):
    """How the image of this checkout and these choices reaches this
    machine, by the checkout's own list of the release's images
    (desktop/release_images.py): pulled by digest, or built here."""
    return agent.image_plan(ROOT, "HEAD", env)


def no_image_anywhere() -> Optional[str]:
    """Why this machine can be set up from this checkout in no way — it
    cannot build the image, and the release names none for any install on
    its architecture; None otherwise. Needs no Docker, so it is asked before
    the person is told to install it."""
    refusal = machine_tier.image_build_refusal(machine_tier.machine_memory_kib())
    if refusal is None:
        return None
    for preset in ("nano", None):
        for assistant in ("none", "claude"):
            if image_plan(image_choice({}, preset=preset, asked_preset=None, assistant=assistant)).kind == "pull":
                return None
    return (f"{refusal}, and this release has no ready image for this machine: Sautium cannot be set up on it "
            "from this release")


def build_refusal(state: dict, env: Dict[str, str], planned) -> Optional[str]:
    """Why this machine cannot have the image the run needs — it cannot
    build it, and the release names none for this install; None where the
    image is here, is to be pulled, or can be built. Asked before the setup
    asks the person anything of root's."""
    refusal = machine_tier.image_build_refusal(machine_tier.machine_memory_kib())
    if refusal is None or planned.kind == "pull" or image_built(state, env):
        return None
    return (f"{refusal}, and this release has no ready image for this install ({planned.why}): Sautium cannot be "
            "set up on it from this release")


def shown_pull(args: List[str], timeout: int) -> Tuple[int, str, str]:
    """`docker pull` with its own progress on the terminal: hundreds of
    megabytes went by under one line. Its errors are read as before."""
    try:
        result = subprocess.run(["docker", *(arg for arg in args if arg != "--quiet")], cwd=str(ROOT),
                                stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"no answer in {timeout} s"
    return result.returncode, "", result.stderr.decode("utf-8", "replace")


def pulled(state: dict, env: Dict[str, str], planned) -> bool:
    """The image the release names, made this install's: already here or
    downloaded, then tagged with the name .env gives the node's image. False
    where no registry served it and this machine can build instead."""
    images, docker = agent.release_images(), agent.docker(ROOT)
    reference, why = images.held(planned, docker), ""
    if reference is None:
        short = agent.room_refusal(planned, ROOT)
        if short:
            raise Stop(f"{short}: free some space and run ./sautium again")
        say("Downloading Sautium's image …")
        reference, why = images.pull(
            planned, lambda args, timeout: (shown_pull if "pull" in args and sys.stdout.isatty() else docker)(args, timeout),
            agent.anonymous_config(ROOT), lambda line: say("  " + printable(line)))
    if reference is None:
        refusal = machine_tier.image_build_refusal(machine_tier.machine_memory_kib())
        if refusal:
            raise Stop(f"Sautium's image could not be downloaded ({printable(why)}), and {refusal}. Nothing is "
                       "lost: run ./sautium again later")
        say(f"Sautium's image could not be downloaded ({printable(why)}): it is built on this machine instead.")
        return False
    tagged = run(["docker", "tag", reference, agent.image_of(ROOT)])
    if tagged.returncode != 0:
        raise Stop("the downloaded image could not be named: "
                   + printable(tagged.stderr.decode("utf-8", "replace").strip()[-300:]))
    state["built"] = image_key(env)
    save_state(state)
    return True


def build(state: dict, env: Dict[str, str], planned) -> None:
    """The image: the one the release names, pulled by its digest — or,
    where the release names none for this install or no registry serves it,
    built detached with its log in ./host/: a dropped terminal does not end
    a build, and a second run attaches to the same one."""
    key = image_key(env)
    if image_built(state, env):
        return
    host = agent.host_dir(ROOT)
    log, code = host / "setup-build.log", host / "setup-build.exit"
    running = state.get("build") or {}
    under_way = bool(running.get("key") == key and running.get("pid") and running.get("born")
                     and born(running["pid"]) == running["born"])
    # A build an earlier run started is attached to, never raced by a pull:
    # when it ends it names the image, whatever was pulled meanwhile
    if not under_way and planned.kind == "pull" and pulled(state, env, planned):
        return
    if not under_way:
        # The image's Dockerfile is BuildKit's (COPY --link), which Docker's
        # old builder does not read: asked for here, where a build starts —
        # never of a machine that only downloads its image
        if buildx_missing():
            raise Stop(f"building Sautium's image needs Docker's buildx plugin: install it ({BUILDX_PACKAGES}) "
                       "and run ./sautium again")
        code.unlink(missing_ok=True)
        command = " ".join(shlex.quote(part) for part in agent.compose_cmd(ROOT) + ["build", "backend"])
        # One retry: a build lost to a passing download failure is common
        script = (f"{command} > {shlex.quote(str(log))} 2>&1 || {command} >> {shlex.quote(str(log))} 2>&1; "
                  f"echo $? > {shlex.quote(str(code))}")
        child = subprocess.Popen(["sh", "-c", script], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        running = {"key": key, "pid": child.pid, "born": born(child.pid)}
        state["build"] = running
        save_state(state)
        say(f"Building Sautium's image (its first build compiles Python: most of an hour on a small board; "
            f"its log: {log}) …")
    else:
        say(f"A build is under way (its log: {log}) …")
    wait_for(running["pid"])
    result = (agent._read_bounded(code, 16) or b"").decode().strip()
    state.pop("build", None)
    if result != "0":
        save_state(state)
        tail = (agent._read_bounded(log, 50 * 1024 * 1024) or b"").decode("utf-8", "replace").splitlines()[-12:]
        raise Stop("the image did not build. The last lines of its log:\n    " + "\n    ".join(tail)
                   + f"\nThe whole log: {log}. Run ./sautium again to try once more.")
    state["built"] = key
    save_state(state)


def backend_container() -> str:
    """The backend container's id, running or not; "" where there is none."""
    return " ".join(backend_ids("--all"))


def lines_moved(service: str, container: str) -> bool:
    """Whether `service`, as the compose files and .env define it now, is not
    the one its running `container` was made from — by compose's own hash of
    the service, which it keeps as a label on the container: `up` makes it
    again then."""
    wanted = out(run(agent.compose_cmd(ROOT) + ["config", "--hash", service])).split()
    made_from = out(run(["docker", "inspect", "--format",
                         '{{index .Config.Labels "com.docker.compose.config-hash"}}', container]))
    return len(wanted) == 2 and bool(made_from) and made_from != wanted[1]


def postgres_remade() -> bool:
    """Whether `up` would make PostgreSQL's container again. (A PG_* line of
    .env that moved with the machine's memory; a release that changed the
    service's lines.)"""
    held = out(run(agent.compose_cmd(ROOT) + ["ps", "-q", "--status", "running", "postgres"])).split()
    return bool(held) and lines_moved("postgres", held[0])


def backend_remade() -> bool:
    """Whether `up` would make the running backend's container again: its
    lines moved (a music folder), or its image did."""
    held = backend_ids("--status", "running")
    if not held:
        return False
    runs = out(run(["docker", "inspect", "--format", "{{.Image}}", held[0]]))
    return lines_moved("backend", held[0]) or runs != out(
        run(["docker", "image", "inspect", "--format", "{{.Id}}", agent.image_of(ROOT)]))


# While the account's key is one of these a start again loses it: the node
# holds in memory the one being made, and the one it asks the person about
KEY_IN_MEMORY = ("deriving", "another_identity")
KEY_WAIT = ("Making your account's key takes {took}. Sautium has to restart, and that would lose the key,\n"
            "so the setup waits.")
KEY_NOW = ("To restart without waiting, type now and press Enter: Sautium then asks for your password and makes\n"
           "the key from the start.")
KEY_ASKED = ("The key is made, but it is not the identity this node had before. Answer the question on Sautium's\n"
             "page; the setup waits.")
KEY_MADE = "The key is made."


def let_the_key_finish() -> None:
    """Before the running node is started again: an account's key it is
    making, minutes of work no start again keeps, is waited for (B-705) — on
    the node's own word, the identity event of its stream — or left at the
    person's: with nobody at the terminal the key alone is waited for, never
    an answer to the node's question. The key's file ends the wait whatever
    the state says: an older node, or one whose database was away, may leave
    "deriving" behind it. A node with no such key is not held a moment, and
    one whose stream ends has nothing left to cut."""
    import select
    import threading
    stream = signed_open("/api/events", timeout=90)       # its keepalives come far within
    if stream is None:
        return
    told, tell = os.pipe()
    laid = ROOT / "data" / "node_identity" / "node_ed25519.key"

    def listen() -> None:
        with stream, os.fdopen(tell, "wb", buffering=0) as pipe:
            try:
                for line in iter(lambda: stream.readline(SMALL_FILE), b""):
                    if laid.exists():                     # on the stream's own lines, its keepalives too: no polling
                        pipe.write(b'{"status": "made"}\n')
                        return
                    if line.startswith(b'data: {"t": "identity"'):
                        pipe.write(json.dumps(json.loads(line[6:])["d"]).encode() + b"\n")
            except (OSError, http.client.HTTPException):
                return                                    # the node or this wait is over: the pipe's end says it
    threading.Thread(target=listen, daemon=True, name="key-wait").start()
    asks, status = sys.stdin.isatty(), None
    held_for = KEY_IN_MEMORY if asks else KEY_IN_MEMORY[:1]
    try:
        while True:
            ready = select.select([told] + ([sys.stdin] if asks else []), [], [])[0]
            if told not in ready:
                typed = sys.stdin.readline()
                if typed.strip().lower() == "now":
                    return
                if not typed:                             # a terminal gone answers no question either
                    asks, held_for = False, KEY_IN_MEMORY[:1]
                    if status not in (None, *held_for):
                        return
                continue
            news = os.read(told, 65536).splitlines()
            was, held = status, json.loads(news[-1]) if news else {}
            status = held.get("status")
            if status not in held_for:
                if was and status not in (None, "interrupted", "another_identity", "refused"):
                    say(KEY_MADE)
                return
            if status == was:
                continue
            took = held.get("expected_s")
            say(KEY_ASKED if status == "another_identity" else KEY_WAIT.format(
                took=f"about {max(2, round(took / 60))} minutes" if isinstance(took, int) else "some minutes"))
            if asks:
                say(KEY_NOW)
    finally:
        os.close(told)


def start() -> None:
    before = backend_container()
    database = bool(before) and postgres_remade()
    if before and (database or backend_remade()):
        let_the_key_finish()
    say("Starting Sautium (its first start prepares the database: a few minutes) …")
    # `up` makes the backend's container again where its image or its lines
    # changed, and the old one's log goes with it: taken first, and kept only
    # if the container did go — a run that changed nothing must not push an
    # update's kept log out
    kept = agent.take_log(ROOT, "setup") if before else None
    if database and node_running():
        # PostgreSQL is stopped by its smart shutdown, which waits for its
        # clients to leave: made again under a running backend it would wait
        # its whole grace out and be killed. The backend goes first, as at
        # the host agent's update, and `up` starts it again.
        say(node_stop.STOP_WAIT_WORDS)
        stopped = run(agent.compose_cmd(ROOT) + ["stop", "backend"], timeout=node_stop.COMPOSE_STOP_TIMEOUT_S)
        if stopped.returncode != 0:
            said = stopped.stderr.decode("utf-8", "replace").strip().splitlines()
            say("  the node could not be stopped before its database is made again: "
                + (printable(said[-1]) if said else "docker compose said nothing"))
    up = agent.compose_cmd(ROOT) + ["up", "-d", "--no-build", "--wait", "--wait-timeout", "2400"]
    result = run(up, timeout=2500)
    if result.returncode != 0 and agent._through_steps(ROOT, lambda: say(
            "Sautium is still preparing its database: the start goes on.")):
        result = run(up, timeout=2500)          # compose's word is the last one (host_agent._up)
    if kept is not None:
        if backend_container() == before:
            kept.unlink()
        else:
            agent.trim_logs(ROOT)
    if result.returncode != 0:
        why = result.stderr.decode("utf-8", "replace").strip().splitlines()[-6:]
        closed = next((r for r in held_roots(ROOT / ROOTS_OVERRIDE) if any(f"{r}: permission denied" in line
                                                                          for line in why)), None)
        raise Stop("Sautium did not start:\n    " + "\n    ".join(why)
                   + (f"\nTo start without that folder: ./sautium roots --forget {shlex.quote(closed)}, then ./sautium"
                      if closed else "\nIts log: docker compose logs backend"))


# -- the last screen -------------------------------------------------------------------

def own_addresses() -> List[str]:
    """This machine's IPv4 addresses a device on the home network could open:
    the one the default route leaves by first, then every other private one."""
    first = None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))            # no packet is sent: the kernel names the source
            first = s.getsockname()[0]
        except OSError:
            pass
    return lan_addresses(first, out(run(["ip", "-o", "-4", "addr", "show"])))


def lan_addresses(first: Optional[str], ip_addr: str) -> List[str]:
    """The private addresses of `ip -o -4 addr show` that are a door from
    another device — never a container runtime's bridge, never a tailnet's
    (named apart) — the default route's own first."""
    found = []
    for line in ip_addr.splitlines():
        match = re.search(r"^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)/", line)
        if match and not machine_tier.container_bridge(match.group(1)):
            found.append(match.group(2))
    usable = [a for a in found if machine_tier.home_address(a)]
    return sorted(dict.fromkeys(usable), key=lambda a: a != first)


def tailnet_address() -> Optional[str]:
    for line in out(run(["ip", "-o", "-4", "addr", "show"])).splitlines():
        match = re.search(r"^\d+:\s+(tailscale\S*)\s+inet (\d+\.\d+\.\d+\.\d+)/", line)
        if match and ipaddress.ip_address(match.group(2)) in ipaddress.ip_network("100.64.0.0/10"):
            return match.group(2)
    return None


def funnel_on(serve_json: str, status_text: str) -> bool:
    """Whether Tailscale Funnel publishes anything of this machine: its
    serve configuration's AllowFunnel map, else the words of its status."""
    try:
        allowed = json.loads(serve_json).get("AllowFunnel")
    except (ValueError, AttributeError):
        return "Funnel on" in status_text
    return isinstance(allowed, dict) and any(allowed.values())


def key_expiry(status_json: str) -> Optional[str]:
    """The day this machine's tailnet key expires, where Tailscale names one
    (a key with expiry disabled has none)."""
    try:
        expiry = json.loads(status_json)["Self"]["KeyExpiry"]
    except (ValueError, KeyError, TypeError):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})", str(expiry))
    return match.group(1) if match else None


def read_small(path: Path) -> Optional[bytes]:
    """A file a container wrote, as a stranger's bytes: no link followed, a
    regular file only, bounded; None for anything else."""
    try:
        return agent._read_bounded(path, SMALL_FILE)
    except OSError:
        return None


def setup_code() -> Optional[str]:
    """The node's setup code, printed only in the form it must have."""
    raw = read_small(ROOT / "data" / "node_identity" / "setup_code.txt")
    if raw is None or len(raw) > 64:
        return None
    text = raw.decode("ascii", "replace").strip()
    return text if agent.SETUP_CODE.fullmatch(text) else None


def qr(text: str) -> Optional[str]:
    """`text` as a QR of block characters with its value as text under it —
    the one presentation of a printed QR, backend/pairing.present (the
    checkout's own file, which no container writes), run by the image's
    encoder in a container that sees no network, no mount and no capability;
    the text goes in on stdin, never on a command line a process list would
    show."""
    source = (ROOT / "backend" / "pairing.py").read_text(encoding="utf-8")
    code = ("import sys\nns = {'__name__': 'sautium_pairing'}\n"
            f"exec(compile({source!r}, 'pairing.py', 'exec'), ns)\n"
            "sys.stdout.write(ns['present'](sys.stdin.read()))\n")
    result = run(["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges:true", "--user", f"{os.getuid()}:{os.getgid()}",
                  "--label", "com.docker.compose.project=sautium-setup",
                  "--entrypoint", "python3", agent.image_of(ROOT), "-I", "-c", code],
                 stdin=text.encode(), timeout=60)
    drawn = result.stdout.decode("utf-8", "replace")
    tail = "\n\n" + text + "\n"
    picture = drawn[:-len(tail)] if drawn.endswith(tail) else ""
    # Only block characters and spaces are a picture, and only the text sent is its value
    if result.returncode != 0 or not picture.strip() or re.search(r"[^\s\u2580\u2584\u2588\u00a0]", picture):
        return None
    return drawn


RPI_SWAP_CONF = "/etc/rpi/swap.conf"


def swap_lines(found: List[dict], step: bool) -> None:
    """What is said of this machine's swap. A file or a partition on a card
    or a stick: the sentence, and where `step` the root step for the systems
    whose swap the setup knows how to keep in memory instead (Raspberry Pi
    OS's rpi-swap; dphys-swapfile before it). A compressed swap that writes
    its idle pages back to a card: a fact, never a step, and only where
    `step` is not asked (`status`). Swap in memory alone: nothing."""
    for swap in found:
        where = {"sd_card": "its card", "usb_stick": "a USB stick"}.get(swap["medium"])
        if swap["kind"] in ("file", "partition") and where:
            why = (f"This machine's swap is a {swap['kind']} on {where} ({printable(swap['path'])}).\n"
                   "When memory runs short the system writes there: slow, and it wears the card.\n"
                   "Swap kept in compressed memory is the better choice.")
            if step and (os.path.exists(RPI_SWAP_CONF) or os.path.isdir(RPI_SWAP_CONF + ".d")):
                block("Swap in memory, not on the card (optional)",
                      why + "\nIt acts from the machine's next start.",
                      [f"F={RPI_SWAP_CONF}.d/90-sautium.conf", f"sudo mkdir -p {RPI_SWAP_CONF}.d",
                       "printf '[Main]\\nMechanism=zram\\n' | sudo tee \"$F\""],
                      [f"sudo rm -f {RPI_SWAP_CONF}.d/90-sautium.conf"])
            elif step and shutil.which("dphys-swapfile", path="/usr/sbin:/sbin:/usr/bin:/bin"):
                block("Swap in memory, not on the card (optional)", why,
                      ["sudo dphys-swapfile swapoff", "sudo dphys-swapfile uninstall",
                       "sudo systemctl disable --now dphys-swapfile", "sudo apt-get install -y zram-tools"],
                      ["sudo apt-get remove -y zram-tools", "sudo systemctl enable --now dphys-swapfile"])
            else:
                say()
                say(why)
                if not step:
                    say("./sautium setup shows the step for it, where it knows one.")
        back = swap.get("writeback")
        if back and not step and back["medium"] in machine_tier.CARD_MEDIA:
            written = "" if back["written_mb"] is None else f": {back['written_mb']:.0f} MB written there since this start"
            size = "" if back.get("size_bytes") is None else f" (a {back['size_bytes'] / 1024 ** 3:.1f} GB file)"
            say(f"Swap: compressed memory ({os.path.basename(swap['path'])}), with idle pages written back to "
                f"{printable(back['path'])}{size} on {machine_tier.MEDIA[back['medium']]}{written}.")


# What the master's stops taught (B-297, B-298): a Pi 5's PCIe link at Gen 3,
# and a journal kept in memory, which a sudden stop takes with it
BOOT_CONFIG = "/boot/firmware/config.txt"
CONFIG_MAX = 64 * 1024
PI5_FAMILY = re.compile(r"Raspberry Pi (5|500|Compute Module 5)\b")
# config.txt's filters that name the Pi 5's boards, each by the model it names ([pi5] the three); a line
# under another board's filter applies to no Pi 5
PI5_FILTERS = {"pi5": PI5_FAMILY, "pi500": re.compile(r"Raspberry Pi 500\b"),
               "cm5": re.compile(r"Raspberry Pi Compute Module 5\b")}
OTHER_BOARDS = {"pi0", "pi0w", "pi02", "pi1", "pi2", "pi3", "pi3+", "pi4", "pi400", "cm0", "cm1", "cm3", "cm3+",
                "cm4", "cm4s", "none"}
JOURNALD_DIRS = ("/etc/systemd", "/run/systemd", "/usr/local/lib/systemd", "/usr/lib/systemd")
JOURNAL_DROPIN = "/etc/systemd/journald.conf.d/50-persistent.conf"
JOURNAL_STORAGE = ("volatile", "persistent", "auto", "none")


def read_text(path: str) -> Optional[str]:
    """A configuration file's text, a link followed (one to /dev/null reads
    empty, as a mask does); None where it cannot be read, or is larger than
    any such file."""
    try:
        with open(path, "rb") as f:
            data = f.read(CONFIG_MAX + 1)
    except OSError:
        return None
    return None if len(data) > CONFIG_MAX else data.decode("utf-8", "replace")


def pcie_gen3(config: str = BOOT_CONFIG, model: str = str(agent.BOARD_MODEL)) -> Optional[str]:
    """The file that runs a Pi 5's PCIe link at Gen 3: `pciex1_gen=3` the
    last value of that dtparam that applies to this board, config.txt read
    as the firmware reads it — after [all] a line applies, after [none] or
    another board's filter it does not, [tryboot] only on a trial boot (not
    this one), a filter this read cannot test (a display, a GPIO) leaves it
    as it was; `include` reads its file in place. None on another board, or
    where the link runs at its default."""
    board_model = read_line(model)
    if not PI5_FAMILY.match(board_model):
        return None
    found: List[Tuple[str, str]] = []
    board = boot = True

    def read(path: str, depth: int) -> None:
        nonlocal board, boot
        for line in (read_text(path) or "").splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                if section == "all":
                    board = boot = True
                elif section in PI5_FILTERS:
                    board = bool(PI5_FILTERS[section].match(board_model))
                elif section in OTHER_BOARDS:
                    board = False
                elif section == "tryboot":
                    boot = False
            elif not (board and boot) or line.startswith("#"):
                continue
            elif line.startswith("include ") and depth < 4:
                read(os.path.join(os.path.dirname(path), line.split(None, 1)[1]), depth + 1)
            elif line.startswith("dtparam="):
                for param in line[len("dtparam="):].split(","):
                    key, _, value = param.partition("=")
                    if key.strip() == "pciex1_gen":
                        found.append((value.strip(), path))
    read(config, 0)
    return found[-1][1] if found and found[-1][0] == "3" else None


def pcie_block(path: str) -> None:
    block("PCIe at its default speed (recommended)",
          f"{printable(path)} runs this Pi's PCIe link — its connection to an NVMe drive — at Gen 3\n"
          "(dtparam=pciex1_gen=3). Raspberry Pi does not certify the Pi 5 for Gen 3, and says such a link\n"
          "might be unstable. pciex1_gen=2 in its place takes it back to the default, Gen 2.\n"
          "It acts from the machine's next start.",
          [f"sudo sed -i 's/pciex1_gen=3\\b/pciex1_gen=2/g' {shlex.quote(path)}"],
          [f"sudo sed -i 's/pciex1_gen=2\\b/pciex1_gen=3/g' {shlex.quote(path)}"])


def pcie_line(path: str) -> str:
    return (f"PCIe: Gen 3, set in {printable(path)} (dtparam=pciex1_gen=3). Raspberry Pi does not certify the "
            "Pi 5 for Gen 3, and says such a link might be unstable; pciex1_gen=2 in its place takes it back to "
            f"the default, Gen 2, from the machine's next start. {STEPS_COMMAND} shows the command.")


def journal_in_memory(root: str = "/") -> Optional[dict]:
    """Where journald keeps the journal in memory alone — its effective
    Storage= volatile, or auto with no /var/log/journal folder — read as
    journald.conf(5) says: the main file, the first found of JOURNALD_DIRS'
    journald.conf, then the drop-ins journald.conf.d/*.conf of all of them
    in the order of their names, a name in an earlier directory hiding the
    same name in a later one (/etc's linked to /dev/null masks the
    vendor's); [Journal]'s lines, a value journald knows, the last standing.
    {"said": what decides it, "step": whether JOURNAL_DROPIN would keep it
    on disk — no such file yet, and no drop-in named after it names a
    Storage (every drop-in overrides the main file)}.
    None where it is kept on disk, kept nowhere (Storage=none, someone's
    choice), or a file cannot be read. `root`: the tree read (a test's)."""
    def under(path: str) -> str:
        return os.path.join(root, path.lstrip("/"))
    mains = [under(d + "/journald.conf") for d in JOURNALD_DIRS if os.path.lexists(under(d + "/journald.conf"))]
    dropins: Dict[str, str] = {}
    for d in JOURNALD_DIRS:
        for path in sorted(Path(under(d)).glob("journald.conf.d/*.conf")):
            dropins.setdefault(path.name, str(path))
    storage, decided, naming = "auto", None, []
    for path in mains[:1] + [dropins[name] for name in sorted(dropins)]:
        dropin = path not in mains
        text = read_text(path)
        if text is None:
            return None
        section = None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                section = line
            elif section == "[Journal]" and not line.startswith(("#", ";")) and "=" in line:
                key, value = (part.strip() for part in line.split("=", 1))
                if key == "Storage" and value in JOURNAL_STORAGE:
                    storage, decided = value, path
                    if dropin:
                        naming.append(os.path.basename(path))
    if storage == "volatile":
        said = f"Storage=volatile in /{os.path.relpath(decided, root)}"
    elif storage == "auto" and not os.path.isdir(under("/var/log/journal")):
        said = "no folder /var/log/journal"
    else:
        return None
    later = [name for name in naming if name > os.path.basename(JOURNAL_DROPIN)]
    return {"said": said, "step": not later and not os.path.lexists(under(JOURNAL_DROPIN))}


def journal_disk() -> str:
    """The medium the journal would be kept on: the disk /var/log lies on."""
    lsblk = out(run(["lsblk", "-J", "-o", "NAME,RM,TRAN,ROTA"]))
    return machine_tier.storage_medium(device_chain(mount_of("/var/log").get("source", ""), lsblk))


def journal_belongs_on(medium: str) -> bool:
    return medium not in machine_tier.CARD_MEDIA and medium != "unknown"


def journal_lines(found: dict, medium: str, step: bool) -> bool:
    """What is said of a journal kept in memory, where the disk is known to
    be no memory card or stick (on one, memory is the system's own choice,
    to spare it): where `step` and the drop-in would keep it on disk, the
    root step; else the fact. Whether the step was shown."""
    if not journal_belongs_on(medium):
        return False
    if step and found["step"]:
        block("The system's journal on disk (recommended)",
              f"This system keeps its journal — the system's log — in memory only ({printable(found['said'])}),\n"
              "so a sudden stop takes the log of its last minutes with it. On "
              f"{machine_tier.MEDIA[medium]}, keep it on disk.",
              [f"F={JOURNAL_DROPIN}", f"sudo mkdir -p {os.path.dirname(JOURNAL_DROPIN)}",
               "printf '[Journal]\\nStorage=persistent\\n' | sudo tee \"$F\"",
               "sudo systemctl restart systemd-journald", "sudo journalctl --flush"],
              [f"sudo rm -f {JOURNAL_DROPIN}", "sudo systemctl restart systemd-journald"])
        return True
    say(f"Journal: kept in memory only ({printable(found['said'])}): a sudden stop takes the log of its last "
        f"minutes with it. On {machine_tier.MEDIA[medium]}, keep it on disk: "
        + (f"{STEPS_COMMAND} shows the step." if found["step"] else
           f"the setup's step, {JOURNAL_DROPIN}, would not decide it here — that file is there already, or a "
           "drop-in named after it names a Storage."))
    return False


# -- two links on one network (NET-ADDR-1, B-473) --------------------------------------
# Linux answers ARP for each of the machine's addresses on every link (the
# kernel's defaults, arp_ignore=0 and arp_announce=0). With a cable and Wi-Fi
# on one network, the cable's link answered for the Wi-Fi's address too, and
# after the cable was pulled the network still answered the Wi-Fi's conflict
# probe with the cable's MAC: NetworkManager dropped the Wi-Fi's address, and
# the master was off its network until the cable was back. Each link
# answering for its own addresses alone, and speaking from them, ends it.

ARP_SYSCTL = "/etc/sysctl.d/90-sautium-arp.conf"
ARP_CONF = "/proc/sys/net/ipv4/conf"


def links_on_one_network(ip_addr: str) -> List[Tuple[str, List[str]]]:
    """(network, its links) for each home network two links or more of
    `ip -o -4 addr show` hold an address on — never a container runtime's
    bridge, which is no link of the machine's own."""
    by_network: Dict[str, List[str]] = {}
    for line in ip_addr.splitlines():
        match = re.search(r"^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+/\d+)", line)
        if not match or machine_tier.container_bridge(match.group(1)):
            continue
        address = ipaddress.ip_interface(match.group(2))
        if address.network.prefixlen < 32 and machine_tier.home_address(str(address.ip)):
            links = by_network.setdefault(str(address.network), [])
            if match.group(1) not in links:
                links.append(match.group(1))
    return [(network, links) for network, links in by_network.items() if len(links) > 1]


def answers_for_others(links: List[str], conf: str = ARP_CONF) -> bool:
    """Whether one of `links` answers ARP for an address of another link, or
    speaks from one: its arp_ignore 0, or its arp_announce below 2 — each the
    greater of the link's own and `all`'s, as the kernel reads them. A value
    that cannot be read is the kernel's default."""
    def value(link: str, name: str) -> int:
        read = [read_line(f"{conf}/{where}/{name}") for where in ("all", link)]
        return max(int(v) if v.isdigit() else 0 for v in read)
    return any(value(link, "arp_ignore") == 0 or value(link, "arp_announce") < 2 for link in links)


def arp_block(network: str, links: List[str]) -> None:
    named = " and ".join(printable(link) for link in links)
    block("Two network links on one network (recommended)",
          f"{named} both hold an address on the network {network}. By default each answers for the\n"
          "other's address, and once one is unplugged the network can go on taking its answer for the\n"
          "other's: the address left is then dropped as taken, and this machine is off its network until the\n"
          "cable is back. With this each link answers for its own address alone. It acts at once.",
          [f"F={ARP_SYSCTL}",
           "echo 'net.ipv4.conf.all.arp_ignore = 1' | sudo tee \"$F\"",
           "echo 'net.ipv4.conf.all.arp_announce = 2' | sudo tee -a \"$F\"",
           'sudo sysctl -p "$F"'],
          [f"sudo rm -f {ARP_SYSCTL}",
           "sudo sysctl -w net.ipv4.conf.all.arp_ignore=0",
           "sudo sysctl -w net.ipv4.conf.all.arp_announce=0"])


def shared_network() -> Optional[Tuple[str, List[str]]]:
    """The first network two links of this machine share while one of them
    answers for the other's address — None where none does."""
    for network, links in links_on_one_network(out(run(["ip", "-o", "-4", "addr", "show"]))):
        if answers_for_others(links):
            return network, links
    return None


def last_screen(m: dict, preset: Optional[str], born: Optional[str] = None) -> None:
    """`preset`: what the node is now; `born`: what it was born as."""
    addresses = own_addresses()
    address = addresses[0] if addresses else "127.0.0.1"
    url = f"http://{address}:{WEB_PORT}/"
    code = setup_code()
    # An account whose key was never made keeps its code: it begins the
    # account anew, and is no invitation to set the node up
    keyless = code is not None and (ROOT / "data" / "node_identity" / "account.json").exists()
    say()
    say("Sautium is running.")
    say()
    say(f"  Open           {url:<32} on any device on your home network")
    for other in addresses[1:]:
        say(f"                 http://{other}:{WEB_PORT}/")
    tailnet = tailnet_address()
    if tailnet:
        say(f"  With Tailscale http://{tailnet}:{WEB_PORT}/")
    if keyless:
        say("  This node has its account: sign in with its nickname and password.")
        say("  Password lost? The account has no key yet, so you can start over on the sign-in page, and")
        say(f"                 your library stays. The setup code it asks for: {code}")
    elif code:
        say(f"  Setup code     {code:<32} asked once, when you create your account")
        picture = qr(f"{url}#setup={code}")
        if picture:
            say()
            say(picture.rstrip("\n"))
        else:
            say(f"                 {url}#setup={code}")
    elif any((ROOT / "data" / "node_identity" / name).exists() for name in ("account.json", "node_info.json")):
        say("  This node has its account already: sign in with its nickname and password.")
    else:
        say("  Setup code     in the node's log: docker compose logs backend")
    if not keeps_music_line(agent.read_env(ROOT / ".env")):
        folders = [r for r in held_roots(ROOT / ROOTS_OVERRIDE) if r != AUTOMOUNT_BASE]
        if not folders:
            # The Web UI has no folder to offer then, and cannot ask for one
            say("  Your music     " + ("plug in its disk, or name its folder:" if automount_installed()
                                       else "name its folder:") + " ./sautium --music /path/to/your/music")
        elif code:
            say(f"  Your music     {printable(folders[0])}   then add it in Sautium: More › Library › Add a folder")
    say()
    if preset == "nano":
        say(f"  This machine: {machine_line(m, preset)}. Nothing is analysed here; sound features")
        say("  arrive from other Sautium nodes. Your node asks other Sautium nodes about your artists and")
        say("  recordings and takes the sound features they hold, and answers them in turn — you can")
        say("  switch that off in Sautium (More › Network).")
        say(f"  To analyse your music on this machine instead: {FULL_COMMAND}")
    elif models_wait(born):
        say(f"  This machine: {machine_line(m, preset)}. One step is left: turn the AI models")
        say("  on in Sautium (More › This machine › AI models › Turn on). Until then nothing is analysed here.")
    else:
        say(f"  This machine: {machine_line(m, preset)}.")
    say("  This node answers on your home network. Never forward ports 8800, 8830 or 8831 on your router.")
    say("  Stop: docker compose stop     Start: docker compose up -d     Another device: ./sautium pair")
    say()
    swap_lines(m.get("swaps") or [], step=True)


# -- the commands ----------------------------------------------------------------------

def agent_installed() -> bool:
    return bool(agent.read_env(agent.host_dir(ROOT) / "agent.env").get("SAUTIUM_HOST_CHANNEL_KEY"))


def stated_version(commit: str) -> Tuple[int, int, int]:
    """The version `commit`'s tree states (desktop/build_common.py, the
    updater's own reading); (0, 0, 0) when it states none."""
    match = STATED_VERSION.search(out(run(["git", "show", f"{commit}:desktop/build_common.py"])))
    return tuple(int(part) for part in match.groups()) if match else (0, 0, 0)


def head_release() -> Optional[str]:
    """The release HEAD is on: a tag of the version its tree states, naming
    HEAD's commit — the clone's own, or one the host agent fetched."""
    name = "v%d.%d.%d" % stated_version("HEAD")
    refs = out(run(["git", "for-each-ref", "--points-at", "HEAD", "--format=%(refname)",
                    f"refs/tags/{name}", f"{agent.RELEASE_REFS}{name}"]))
    return name if refs else None


def release_step() -> None:
    """Born on a release where the clone holds one whose tree has this setup;
    said plainly otherwise. The setup does not pretend to verify its own
    clone: the check that means something is the person's, against the key
    the site publishes.

    It moves a checkout only before the host agent exists, and only forward
    of the version HEAD's tree states: once the agent is installed the
    release is the agent's, which moves the checkout only to a release its
    chain walk verified. The releases the agent fetched (RELEASE_REFS) are
    unverified until that walk, so they are never one the setup moves to
    (PI-NODE-2E F22: a setup run again after an update went back to the
    clone's own older tag)."""
    head = agent.head(ROOT)
    if agent_installed():
        name = head_release()
        if name is None:
            say(f"This folder is at commit {head[:12]}, on no release. The host agent takes the next signed "
                "release: ./sautium update")
            return
        say(f"This folder is on the release {name}. The host agent takes the next one: ./sautium update")
        verify_hint(name)
        return
    tags = [t for t in out(run(["git", "tag", "--list", "v*", "--sort=-v:refname"])).split()
            if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    newest = tags[0] if tags else None
    # The version its tree states, not its name: a tag is no way forward to
    # a tree older than HEAD's whatever it is called
    if newest is not None and stated_version(newest) < stated_version("HEAD"):
        newest = None
    if newest is not None and out(run(["git", "rev-parse", f"{newest}^{{commit}}"])) != head:
        # Moved to it only where that release carries this setup: an older
        # one would take the setup away from under its own run
        if run(["git", "cat-file", "-e", f"{newest}:scripts/setup.py"]).returncode == 0:
            moved = run(["git", "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", newest])
            if moved.returncode != 0:
                raise Stop(f"the release {newest} could not be checked out: git status says why")
            say(f"Moved this folder to the release {newest}; its own setup goes on from here.")
            os.execv(sys.executable, [sys.executable, "-I", str(ROOT / "scripts" / "setup.py")] + sys.argv[1:])
        newest = None
    newest = newest or head_release()
    if newest is None:
        say("This folder is not on a signed release (it holds none, or none that carries this setup):")
        say("updates begin with the next release.")
        return
    say(f"This folder is on the release {newest}.")
    verify_hint(newest)


def verify_hint(name: str) -> None:
    ref = name if run(["git", "show-ref", "--verify", "--quiet", f"refs/tags/{name}"]).returncode == 0 \
        else f"{agent.RELEASE_REFS}{name}"
    say("To check it against the key Sautium publishes")
    say("(sautium.net › Download), save the key line from that page as release_signers, then:")
    say(f"    git -c gpg.ssh.allowedSignersFile=release_signers verify-tag {ref}")


def desktop_automounter() -> bool:
    """Whether this system's desktop mounts plugged disks itself: udisks2
    under a graphical session (a Raspberry Pi OS with desktop; a Lite system
    has neither). Two automounters would mount the same disk twice."""
    return (out(run(["systemctl", "get-default"])) == "graphical.target"
            and run(["systemctl", "is-active", "--quiet", "udisks2.service"]).returncode == 0)


# A music disk mounted by a line of /etc/fstab with the automount's own
# options: by filesystem, the driver and what follows
# "ro,nofail,nosuid,nodev,noexec". exFAT without its time option: a kernel
# that refused it would refuse the whole line, and a line that fails is a
# disk that is not there. NTFS by the automount's own choice (fstab_driver).
FSTAB_FILESYSTEMS = {
    "vfat": ("vfat", ",uid={uid},gid={gid},fmask=0133,dmask=0022,tz=UTC"),
    "exfat": ("exfat", ",uid={uid},gid={gid},fmask=0133,dmask=0022"),
    "ntfs": ("ntfs3", ",uid={uid},gid={gid},fmask=0133,dmask=0022"),
    "ntfs3": ("ntfs3", ",uid={uid},gid={gid},fmask=0133,dmask=0022"),
    "ext4": ("ext4", ",noload"),
}
# Since this systemd a line of fstab can name the unit that wants its mount
WANTED_BY_SINCE = 245
# Where the setup's line mounts a music disk: the automount's own point for
# that disk, under the one root the node has for disks. A root is then never
# a mount point — bound into a container made while the disk was in, a mount
# point is the disk's filesystem itself, and the node sees neither its pull
# nor its return (PI-NODE-2D §2). Until 2026-11-24 the line mounted at
# /mnt/sautium-<UUID> and that point was a root: OLD_BOOT_MOUNT_POINT.
BOOT_MOUNT_POINT = re.compile(re.escape(AUTOMOUNT_BASE) + r"/([0-9A-Za-z-]{4,40})")
OLD_BOOT_MOUNT_POINT = re.compile(r"/mnt/sautium-([0-9A-Za-z-]{4,40})")
GENERATOR_DIR = "/run/systemd/generator"
# Where the automount's script keeps which point it mounted a device at
AUTOMOUNT_STATE = "/run/sautium-automount"
NAMES_DIR = ".names"
# What is true of a root that lies on a disk's own mount, said wherever one is met
SEEN_AT_START = "Sautium sees what is mounted there when Sautium starts."
NOT_SEEN_LATER = ("A disk unplugged or put back while Sautium runs is not seen until Sautium is started\n"
                  "again (./sautium).")


def disk_filesystem(device: str) -> str:
    """The filesystem as the disk itself says it (lsblk reads the disk, not
    the mount)."""
    lines = out(run(["lsblk", "-no", "FSTYPE", device])).splitlines()
    return lines[0].strip() if lines else ""


def systemd_version() -> int:
    """This system's systemd, 0 where it does not say."""
    match = re.match(r"systemd (\d+)", out(run(["systemctl", "--version"])))
    return int(match.group(1)) if match else 0


def unit_name(path: str, suffix: str) -> str:
    r"""systemd's unit name for a path (systemd-escape -p): `/` is `-`, and a
    letter outside [A-Za-z0-9:_.] — a UUID's own `-` above all — is \xNN."""
    escaped = "-".join("".join(c if re.fullmatch(r"[A-Za-z0-9:_.]", c) else "".join(f"\\x{b:02x}" for b in c.encode())
                               for c in part) for part in path.strip("/").split("/"))
    return f"{escaped}.{suffix}"


def plug_option(uuid: str) -> str:
    """The option that starts a line's mount whenever its disk appears, at a
    start of the machine and at a later plug alike: the disk's own device
    unit wants the mount. Since systemd 242 nothing else does — a line
    without it is acted on at boot and never again. The unit's NAME it must
    be: the generator does not convert a path given in its place."""
    return "x-systemd.wanted-by=" + unit_name(f"/dev/disk/by-uuid/{uuid}", "device")


def boot_line(uuid: str, point: str, driver: str, options: str, systemd: int) -> str:
    """The line of /etc/fstab for a music disk: read-only, by UUID, before
    Docker. `nofail` stays beside the plug option although systemd then
    ignores it: a systemd that does not know the option would otherwise hold
    the machine's start in emergency mode whenever the disk is out. Such a
    systemd (under 245) gets the line of before: mounted at a start only,
    waiting ten seconds at most for a disk that is not plugged in."""
    tail = plug_option(uuid) if systemd >= WANTED_BY_SINCE else "x-systemd.device-timeout=10s"
    return f"UUID={uuid} {point} {driver} ro,nofail,nosuid,nodev,noexec{options},x-systemd.before=docker.service,{tail} 0 0"


def fstab_driver(fstype: str) -> str:
    return "ntfs-3g" if fstype in ("ntfs", "ntfs3") and ntfs_3g() else FSTAB_FILESYSTEMS[fstype][0]


def boot_mount(real: str, findmnt_json: str, uid: int, gid: int, disk_type=disk_filesystem,
               systemd: int = WANTED_BY_SINCE) -> Optional[dict]:
    """For a folder on a disk something else mounts (a desktop, a person's
    own command): the /etc/fstab line that mounts that disk itself instead
    (boot_line) — where it then lies, the folder's path there and under the
    disk, the disk's label, and the device held now, by a name a command can
    carry. None where the mount cannot be read whole, is the system's own
    disk, or is not a filesystem the automount knows.
    `findmnt_json`: `findmnt -J -o SOURCE,TARGET,FSTYPE,UUID,LABEL -T <folder>`.
    A mount through FUSE says `fuseblk` for NTFS and exFAT alike: there
    `disk_type(device)` says which. The label is a stranger's text that the
    block carries between single quotes: one with a single quote is not
    carried, and its disk goes by its UUID."""
    try:
        mount = json.loads(findmnt_json)["filesystems"][0]
        target, fstype, uuid = str(mount["target"]), str(mount["fstype"]), str(mount["uuid"] or "")
        source = str(mount.get("source") or "")
        label = cut_label(str(mount.get("label") or ""))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    if target == "/" or not re.fullmatch(r"[0-9A-Za-z-]{4,40}", uuid):
        return None
    if not (real == target or real.startswith(target.rstrip("/") + "/")):
        return None
    device = source if re.fullmatch(r"/dev/[A-Za-z0-9/_-]{1,64}", source) else f"/dev/disk/by-uuid/{uuid}"
    if fstype == "fuseblk":
        fstype = disk_type(device)
    if fstype not in FSTAB_FILESYSTEMS:
        return None
    point = f"{AUTOMOUNT_BASE}/{uuid}"
    line = boot_line(uuid, point, fstab_driver(fstype), FSTAB_FILESYSTEMS[fstype][1].format(uid=uid, gid=gid), systemd)
    under = real[len(target.rstrip("/")):].strip("/")
    return {"uuid": uuid, "point": point, "line": line, "folder": f"{point}/{under}".rstrip("/"), "under": under,
            "device": device, "label": "" if "'" in label else label, "at_plug": systemd >= WANTED_BY_SINCE}


def in_pieces(line: str, width: int = 68) -> List[str]:
    """A long line of /etc/fstab as shell lines that build it in the variable
    L, each short enough that nothing wraps it: cut at its spaces and at the
    commas of its options, each piece carrying the separator before it — and
    inside an option longer than a line (the unit's name in the plug
    option). Every piece is single-quoted, where a shell reads each letter
    as itself: the line holds a backslash (the unit's name) and never a
    single quote."""
    if "'" in line:
        raise ValueError("a line with a single quote is not carried")
    tokens = re.split(r"([, ])", line)
    pieces, piece = [], tokens[0]
    for sep, text in zip(tokens[1::2], tokens[2::2]):
        if len(piece) + 1 + len(text) > width:
            pieces.append(piece)
            piece = sep + text
        else:
            piece += sep + text
    pieces.append(piece)
    pieces = [piece[i:i + width] for piece in pieces for i in range(0, len(piece), width)]
    return [f"L='{pieces[0]}'"] + [f"L=\"$L\"'{piece}'" for piece in pieces[1:]]


def boot_mount_undo(point: str) -> List[str]:
    # The mount point in a variable: with a 36-character UUID in it the sed
    # line would be long enough to be wrapped on its way to a root terminal
    lines = [f"P={point}", 'sudo umount "$P"',
             'sudo sed -i "\\|^UUID=[^ ]* $P |d" /etc/fstab',     # sed's address for that one line
             'sudo rmdir "$P"']
    match = BOOT_MOUNT_POINT.fullmatch(point)
    if match:
        lines.append(f"sudo rm -f {AUTOMOUNT_BASE}/{NAMES_DIR}/{match.group(1)}")
    return lines + ["sudo systemctl daemon-reload"]


def boot_mounts(fstab_targets: str) -> List[str]:
    """The mount points of this setup's own fstab lines, of `findmnt --fstab
    -n -o TARGET`'s answer — where it mounts a disk now and where it did
    until 2026-11-24: what `remove` prints the undo of."""
    return [t for t in fstab_targets.split() if BOOT_MOUNT_POINT.fullmatch(t) or OLD_BOOT_MOUNT_POINT.fullmatch(t)]


def let_go(found: dict, mounted_at: List[str], state: str = AUTOMOUNT_STATE) -> List[str]:
    """The commands that let go of the disk's present holds, so that the
    line's own mount can take it: the same disk is not mounted read-only
    beside a mount for writing. Where Sautium's automount holds it (its state
    file names the point) its unit is stopped — the unit's own stop unmounts
    and removes its label file, and no later pull's stop then takes the
    line's mount point and label with it. Any other hold (a desktop's, a
    person's own mount) goes by `umount` of the device, which names no
    folder: a mount point's name may be the disk's label, a stranger's text.
    `mounted_at`: where the disk is mounted now."""
    steps, others = [], list(mounted_at)
    name = os.path.basename(os.path.realpath(found["device"]))
    if re.fullmatch(r"[A-Za-z0-9]+", name):
        raw = read_small(Path(state) / name) or b""
        own = f"{AUTOMOUNT_BASE}/{raw.decode('ascii', 'replace').strip()}"
        if raw.strip() and own in others:
            steps.append(f"sudo systemctl stop sautium-automount@{name}.service")
            others.remove(own)
    if others:
        steps.append(f"sudo umount {found['device']}")
    return steps


def line_steps(found: dict) -> List[str]:
    """What puts a music disk's line into /etc/fstab and mounts it, in order:
    the folder disks are mounted in and its labels' folder (there already
    beside the automount), the mount point (systemd makes a mount unit's
    point itself; this one is for the `mount` below), the disk's label where
    it has one — the file the automount leaves for a disk it mounts, which
    the node reads as a stranger's text —, the line, its mount. The label
    goes in as data on tee's input, between single quotes where a shell
    reads each letter as itself."""
    label = [f"T='{found['label']}'",
             'printf \'%s\\n\' "$T" | sudo tee "$B/.names/$U" >/dev/null'] if found["label"] else []
    return [f"B={AUTOMOUNT_BASE}", f"U={found['uuid']}",
            f'sudo install -d -m 0755 "$B" "$B/{NAMES_DIR}"',
            'sudo mkdir -p "$B/$U"',
            *label,
            *in_pieces(found["line"]),
            # its own line whatever the file's last one ends with
            "printf '\\n%s\\n' \"$L\" | sudo tee -a /etc/fstab",
            "sudo systemctl daemon-reload",
            'sudo mount "$B/$U"']


def named(found: dict) -> str:
    """The disk and the folder on it as the folder sheet shows them."""
    disk = f'"{printable(found["label"])}"' if found["label"] else "the disk"
    return f"{disk} › {printable(found['under'])}" if found["under"] else disk


def boot_mount_block(found: dict, why: str, mounted_at: List[str], whose: str = "its present") -> None:
    hold = let_go(found, mounted_at)
    if found["at_plug"]:
        title = "The music disk, mounted whenever it is plugged in"
        when = (f"This mounts the same disk read-only at {found['point']} whenever it is\n"
                "plugged in — at a start of the machine and later. Sautium sees it come and go there by itself.")
    else:
        title = "The music disk, mounted when the machine starts"
        when = (f"This mounts the same disk at every start, read-only, at {found['point']},\n"
                "before Sautium starts (a disk that is not plugged in holds the start back ten seconds at most).\n"
                "This system's systemd is older than 245: the disk is mounted at a start of the machine only —\n"
                "plugged in later, it waits for the next start.")
    if hold:
        when += f"\nClose anything that has a file of the disk open first: {whose} hold is let go here."
    block(title, why + "\n" + when, hold + line_steps(found), boot_mount_undo(found["point"]))


def fstab_line(point: str) -> Optional[dict]:
    """The line of /etc/fstab that mounts at `point`, as findmnt reads the
    file: {source, fstype, options}; None where no line does."""
    try:
        line = json.loads(out(run(["findmnt", "--fstab", "-J", "-o", "SOURCE,FSTYPE,OPTIONS", point])))
        line = line["filesystems"][0]
        return {key: str(line[key]) for key in ("source", "fstype", "options")}
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def mounted_safely(options: str) -> bool:
    """Whether a line's options mount its disk read-only and with nothing of
    the disk's run or trusted — as mount(8) reads them: left to right, a
    later word undoing an earlier one. `rw`, `suid`, `dev` and `exec` each
    undo one of the four; `defaults` is all of those at once; `user` and
    `users` bring nosuid, nodev and noexec with them, `owner` and `group`
    the first two."""
    safe = {"ro": False, "nosuid": False, "nodev": False, "noexec": False}
    undone_by = {"rw": "ro", "suid": "nosuid", "dev": "nodev", "exec": "noexec"}
    for word in options.split(","):
        if word in safe:
            safe[word] = True
        elif word in undone_by:
            safe[undone_by[word]] = False
        elif word == "defaults":
            safe = dict.fromkeys(safe, False)
        elif word in ("user", "users", "owner", "group"):
            safe["nosuid"] = safe["nodev"] = True
            if word in ("user", "users"):
                safe["noexec"] = True
    return all(safe.values())


def own_line(line: dict, uuid: str) -> bool:
    """Whether a line of /etc/fstab at one of the setup's mount points is
    still as the setup writes one — the disk by its UUID, read-only and with
    nothing of the disk's run or trusted in effect (the node's bind does not
    make a mount that arrives later read-only: each mount says so itself), no
    letter a shell line cannot carry. The setup builds a new line from the
    options of such a line only; any other is the person's own."""
    return line["source"] == f"UUID={uuid}" and "'" not in line["options"] and mounted_safely(line["options"])


def old_boot_mount(root: str) -> Optional[dict]:
    """The line an earlier setup wrote for `root`, where the root is that
    line's own mount point (/mnt/sautium-<UUID>) and the line is still as the
    setup writes one: {uuid, fstype, options}."""
    match = OLD_BOOT_MOUNT_POINT.fullmatch(root)
    line = fstab_line(root) if match else None
    if line is None or not own_line(line, match.group(1)):
        return None
    return {"uuid": match.group(1), "fstype": line["fstype"], "options": line["options"]}


def mount_point_of(real: str) -> Optional[str]:
    """Where the disk `real` lies on is mounted; None for the system's own."""
    target = out(run(["findmnt", "-n", "-o", "TARGET", "-T", real])).splitlines()
    return target[0] if target and target[0] not in ("", "/") else None


def someone_mounts(target: str) -> bool:
    """Whether the mount at `target` is one a person set up to be there: a
    line of /etc/fstab, a .mount or .automount unit somebody wrote (systemd
    names a unit file for it — for a mount it merely saw being made, a
    desktop's or a hand's, it names none), an automount point of any kind
    (autofs under the filesystem). Such a mount is the person's own, not the
    setup's to move."""
    if run(["findmnt", "--fstab", "-n", target]).returncode == 0:
        return True
    units = out(run(["systemctl", "show", "-p", "FragmentPath", "--value",
                     unit_name(target, "mount"), unit_name(target, "automount")]))
    if units.strip():
        return True
    return "autofs" in out(run(["findmnt", "-rn", "-o", "FSTYPE", "--mountpoint", target])).split()


def mounted_outside_fstab(real: str) -> Optional[str]:
    """The mount point of the disk `real` lies on, where that disk is not the
    system's own and neither a line of /etc/fstab nor a unit of someone's
    mounts it (someone_mounts): a desktop mounted it, or a hand."""
    target = mount_point_of(real)
    if target is None or someone_mounts(target):
        return None
    return target


# What a person plugs in and pulls, by the medium lsblk's own columns say
# (machine_tier.storage_medium — the one reader of them): what the automount's
# rule takes. A disk or an SSD in a USB case says it is not removable and is
# pulled as a stick is; a card is one in the slot. Never an NVMe, a SATA disk
# or eMMC: an internal disk is the person's to mount, and a line that mounted
# it "whenever it is plugged in" would mount it a second time at every start.
PULLED_MEDIA = ("sd_card", "usb_stick", "usb_disk")


def pulled_disk(device: str, lsblk_json: str, system_source: str, sysfs: str = "/sys/block") -> bool:
    """Whether `device` lies on a disk a person plugs in and pulls
    (PULLED_MEDIA) that is not the medium the system itself runs from.
    `lsblk_json`: `lsblk -J -o NAME,RM,TRAN,ROTA`; `system_source`: the
    device mounted at /."""
    chain = device_chain(os.path.realpath(device), lsblk_json)
    if machine_tier.storage_medium(chain, sysfs) not in PULLED_MEDIA:
        return False
    system = device_chain(system_source, lsblk_json)
    return not system or system[0].get("name") != chain[0].get("name")


def disk_of(real: str, systemd: int) -> Optional[dict]:
    """For a folder on a removable disk that nobody set up a mount for (a
    desktop mounted it, or a hand), and not under the folder Sautium's disks
    are mounted in: the setup's own line for that disk (boot_mount) and where
    the disk is mounted now (`mounted_at`). None where the setup has no line
    to offer, and only says what the mount means (on_a_mount): the system's
    disk, a disk that is not pulled (an internal one, however it is mounted),
    someone's own line or unit, a network share, a filesystem the automount
    does not know."""
    if real == AUTOMOUNT_BASE or real.startswith(AUTOMOUNT_BASE + "/") or mounted_outside_fstab(real) is None:
        return None
    found = boot_mount(real, out(run(["findmnt", "-J", "-o", "SOURCE,TARGET,FSTYPE,UUID,LABEL", "-T", real])),
                       os.getuid(), os.getgid(), systemd=systemd)
    if found is None or not pulled_disk(found["device"], out(run(["lsblk", "-J", "-o", "NAME,RM,TRAN,ROTA"])),
                                        mount_of("/").get("source", "")):
        return None
    held = out(run(["findmnt", "-rn", "-o", "TARGET", "-S", f"UUID={found['uuid']}"]))
    found["mounted_at"] = [mount_target(line) for line in held.splitlines() if line]
    return found


def desktop_mounted(real: str) -> bool:
    """A folder on a disk the desktop mounts for the person signed in to it:
    under /media/<user>/ or /run/media/<user>/."""
    parts = Path(real).parts
    return (len(parts) > 3 and parts[1] == "media" and parts[2] != "sautium") or (
        len(parts) > 4 and parts[1:3] == ("run", "media"))


def moved_block(root: str, old: dict, label: str, systemd: int, forgotten: bool = False) -> None:
    """An install whose line mounts its disk at the root itself: the old
    line's undo and the line at the new point, as one step. The line keeps
    its own options; one written before the plug option gains it. The node
    takes the files and the library's folder along at its next start, by
    the UUID both points carry (library_root.apply). `forgotten`: the root was
    forgotten and the line left, so the disk is nowhere Sautium looks."""
    uuid = old["uuid"]
    point = f"{AUTOMOUNT_BASE}/{uuid}"
    options = old["options"].split(",")
    if systemd >= WANTED_BY_SINCE and plug_option(uuid) not in options:
        options = [o for o in options if not o.startswith("x-systemd.device-timeout=")] + [plug_option(uuid)]
    found = {"uuid": uuid, "point": point, "label": "" if "'" in label else label,
             "line": f"UUID={uuid} {point} {old['fstype']} {','.join(options)} 0 0"}
    block("The music disk, mounted " + ("whenever it is plugged in" if plug_option(uuid) in options
                                        else "when the machine starts") + " (optional)",
          (f"A line of /etc/fstab mounts the disk {uuid} at {root}, where Sautium does not\n"
           "look: it never appears in Sautium. The block below mounts it where Sautium sees it.\n"
           "Sautium finds its albums at the new place when it starts again; nothing is read or analysed again."
           if forgotten else
           f"The line of /etc/fstab that mounts the music disk at {root} gives Sautium the\n"
           "mount point itself: a disk pulled or put back while Sautium runs is not seen. This moves it to\n"
           f"{point}, where Sautium sees it come and go. Sautium finds its albums at the new\n"
           "place by itself; nothing is read or analysed again."),
          boot_mount_undo(root)[:-1] + line_steps(found), boot_mount_undo(point))


def forgotten_old_lines(roots: List[str], fstab_targets: str) -> List[Tuple[str, dict]]:
    """The setup's own lines of before 2026-11-24 (old_boot_mount) that no
    root names — the root was forgotten, the line left: the disk they mount
    never appears in Sautium. (point, the line), of `findmnt --fstab -n -o
    TARGET`'s answer."""
    return [(point, old) for point in boot_mounts(fstab_targets)
            if OLD_BOOT_MOUNT_POINT.fullmatch(point) and point not in roots
            for old in [old_boot_mount(point)] if old is not None]


def boot_mount_steps(roots: List[str], labels: Dict[str, str], shown: Optional[str] = None,
                     generator_dir: str = GENERATOR_DIR) -> None:
    """What the setup says, or prints as a root step, of the disks a line of
    /etc/fstab mounts for the node, and of a root that is a disk's own mount.

    Each of this setup's lines at the point where it mounts a disk now: that
    its disk is mounted at every plug — read off systemd's own generated
    units, which anyone may read — or what makes it so (a line written for a
    systemd older than 245 acts at a start of the machine only: its undo and
    the new line are one block).

    A root that is a mount point (the line of before 2026-11-24, a disk a
    person mounted by hand): the block that moves its disk under the folder
    disks are mounted in, and what follows it; and such a line whose root
    was forgotten, the same block with nothing after it. `shown`: the mount
    point of a disk whose block this run printed already."""
    systemd = systemd_version()
    targets = out(run(["findmnt", "--fstab", "-n", "-o", "TARGET"]))
    for point in boot_mounts(targets):
        match = BOOT_MOUNT_POINT.fullmatch(point)
        line = fstab_line(point) if match else None
        if line is None:
            continue
        uuid = match.group(1)
        wants = Path(generator_dir) / (unit_name(f"/dev/disk/by-uuid/{uuid}", "device") + ".wants") / unit_name(point, "mount")
        if plug_option(uuid) in line["options"].split(","):
            say(f"Music disk at {point}: " + ("mounted whenever it is plugged in." if wants.is_symlink() or wants.exists()
                                              else "its line is in /etc/fstab, and systemd has not read it yet — "
                                                   "run: sudo systemctl daemon-reload"))
        elif systemd < WANTED_BY_SINCE or not own_line(line, uuid):
            say(f"Music disk at {point}: mounted at a start of the machine only.")
        else:
            options = ",".join(o for o in line["options"].split(",") if not o.startswith("x-systemd.device-timeout="))
            new = f"UUID={uuid} {point} {line['fstype']} {options},{plug_option(uuid)} 0 0"
            block("The music disk, mounted whenever it is plugged in (optional)",
                  f"The line of /etc/fstab that mounts the music disk at {point} acts at a start of the\n"
                  "machine only: plugged in later, the disk waits for the next start. This puts in its place a\n"
                  "line that mounts the disk whenever it is plugged in — at a start of the machine and later.\n"
                  "It acts from the disk's next plug.",
                  [f"P={point}",
                   'sudo sed -i "\\|^UUID=[^ ]* $P |d" /etc/fstab',
                   *in_pieces(new),
                   "printf '\\n%s\\n' \"$L\" | sudo tee -a /etc/fstab",
                   "sudo systemctl daemon-reload"],
                  boot_mount_undo(point))
    for point, old in forgotten_old_lines(roots, targets):
        if fstab_line(f"{AUTOMOUNT_BASE}/{old['uuid']}") is None:
            moved_block(point, old, root_label(point), systemd, forgotten=True)
            continue
        # The disk's line at the new point is in already: the old one alone goes
        line = f"UUID={old['uuid']} {point} {old['fstype']} {old['options']} 0 0"
        block("An old line of /etc/fstab (optional)",
              f"A line of /etc/fstab still mounts the disk {old['uuid']} at {point} as well as at\n"
              f"{AUTOMOUNT_BASE}/{old['uuid']}, where Sautium sees it: the block takes the old line out.",
              boot_mount_undo(point),
              [f"sudo mkdir -p {shlex.quote(point)}", *in_pieces(line),
               "printf '\\n%s\\n' \"$L\" | sudo tee -a /etc/fstab", "sudo systemctl daemon-reload"])
    for root in roots:
        if root == AUTOMOUNT_BASE:
            continue
        old = old_boot_mount(root)
        found = None
        if old is not None:
            moved_block(root, old, labels.get(root, ""), systemd)
        else:
            found = disk_of(root, systemd)
            if found is None or found["point"] == shown:
                continue
            boot_mount_block(found, f"{root} is {on_a_mount(root)}: {SEEN_AT_START}", found["mounted_at"])
        follows(root, found)


def follows(root: str, found: Optional[dict]) -> None:
    """What follows the block that moves a root's disk under the folder disks
    are mounted in: the root, an empty folder from then on, is forgotten —
    which writes the override again (the disks' folder bound, where the block
    made it) and makes the node again — and `found`'s folder is added at its
    new place. None after the move of the setup's own old line: the node
    takes the library's folder along with its files."""
    say(f"Then run:  ./sautium roots --forget {shlex.quote(root)}")
    if found is not None:
        say(f"and add {named(found)} as a music folder in Sautium (More › Library).")
    say()


def on_a_mount(real: str) -> Optional[str]:
    """How a root that lies on a disk's own mount is said — the mount point
    itself, or a folder of a disk no line of /etc/fstab mounts. None for a
    folder of the system's own disk, of a disk a line of /etc/fstab mounts
    above it (there at every start), or under the folder disks are mounted in."""
    target = mount_point_of(real)
    if target is None or real == AUTOMOUNT_BASE or real.startswith(AUTOMOUNT_BASE + "/"):
        return None
    if target == real:
        return "a mount point"
    if someone_mounts(target):
        return None
    return f"on a disk mounted at {printable(target)}, which no line of /etc/fstab mounts"


def closed_to_the_node(folder: str) -> bool:
    """Whether a music folder's own permissions keep the node out. It reads as
    this checkout's owner with none of that person's other groups
    (backend/node_user.py), so a folder their shell opens by a shared group is
    closed to it. An access list is not read: a folder with one, as the step
    below gives it, is taken as open."""
    try:
        found, own = os.stat(folder), os.stat(ROOT)
    except OSError:
        return False
    try:
        if "system.posix_acl_access" in os.listxattr(folder):
            return False
    except OSError:
        pass                # a file system with no such lists
    bits = found.st_mode >> (6 if found.st_uid == own.st_uid else 3 if found.st_gid == own.st_gid else 0)
    return bits & 5 != 5


def closed_in(folder: str, inside: bool) -> Optional[str]:
    """The music folder itself where it is closed to the node (closed_to_the_node),
    or, `inside`, the first folder in it that is and that a scan would go into. That
    looks at every folder, on a disk that may sleep: only the run that was asked for
    the steps does."""
    if closed_to_the_node(folder):
        return folder
    for where, names, _files in os.walk(folder) if inside else ():
        names[:] = [name for name in names if not system_folders.is_system_folder(name)]
        for path in (os.path.join(where, name) for name in names):
            if not os.path.islink(path) and closed_to_the_node(path):
                return path
    return None


STEPS_COMMAND = "./sautium --steps"


def digest_of(files: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def root_steps(args, state: dict, automount: bool = True, disk: Optional[dict] = None,
               roots: Iterable[str] = ()) -> None:
    """The optional root steps: each printed once as a whole block, then —
    where a person is at the terminal — waited for and checked. Declined,
    each leaves a working node, and is named in one line at a later run in
    place of its block, until --steps asks for them all (`state` keeps
    which; one that changed since is offered as a new one). What the music
    itself needs — its disk's line, a folder that is closed — is said at
    every run while it is so. `--yes` never waits. No automount is offered
    to an install that reads its music by its .env line: plugged disks
    appear under a root, and it has none. An automount an earlier release
    installed is offered again as an update; `state` remembers that it was
    stale, for the run that finds it current (cmd_setup). `disk`: the line
    for the disk the --music folder is on (disk_of), printed here and checked
    by the caller. `roots`: the music folders named so far, whose permissions
    may keep the node out."""
    uid, gid = os.getuid(), os.getgid()
    user = os.environ.get("USER") or str(uid)
    shown = []
    declined = state.get("declined") or {}
    offered: Dict[str, str] = {}
    left: List[str] = []

    def offer(step: str, form: str = "") -> bool:
        """Whether `step` is shown: not where a person left it out, in the
        same `form`, at an earlier run."""
        if not args.steps and declined.get(step) == form:
            left.append(step)
            return False
        offered[step] = form
        return True

    if not lingering() and offer("linger"):
        block("Updates while you are signed out (recommended)",
              "Sautium's updates run from your own user's services. Without this they run only\n"
              "while you are signed in to this machine.",
              [f"sudo loginctl enable-linger {shlex.quote(user)}"],
              [f"sudo loginctl disable-linger {shlex.quote(user)}"])
        shown.append("linger")
    installed = automount_installed()
    desktop = automount and not installed and desktop_automounter()
    if desktop:
        say()
        say("Plugged disks: this machine's desktop mounts them itself, under /media/<your name>, while you")
        say("are signed in to it — so Sautium's own automount is not offered here. Name such a disk's music")
        say("folder with --music: the setup then prints the step that mounts that disk for Sautium whenever it")
        say("is plugged in.")
    files = automount_files(agent.host_dir(ROOT) / "automount", uid, gid) if automount and not desktop else None
    if files and not installed:
        if offer("automount"):
            automount_block(files)
            shown.append("automount")
    elif files and automount_stale(files):
        if offer("automount update", digest_of(files.values())):
            automount_block(files, update=True)
            shown.append("automount update")
        if not state.get("automount_stale"):
            state["automount_stale"] = True
            save_state(state)
    if files and not ntfs_3g() and offer("ntfs-3g"):
        why = ("Disks formatted by Windows (NTFS) are opened by the ntfs-3g driver where it is installed; this\n"
               "system's own NTFS driver refuses some of them, and such a disk then stays out of Sautium.")
        if shutil.which("apt-get"):
            block("Windows-formatted disks (optional)", why,
                  ["sudo apt-get install -y ntfs-3g"], ["sudo apt-get remove -y ntfs-3g"])
            shown.append("ntfs-3g")
        else:
            say()
            say(why)
            say("Install the package ntfs-3g with this system's package manager.")
    if disk is not None:
        boot_mount_block(disk, disk["why"], disk["mounted_at"], "the desktop's" if disk["desktop"] else "its present")
        if not disk["desktop"]:
            follows(disk["real"], disk)
        shown.append("music disk")
    closed = {folder: at for folder in roots if (at := closed_in(folder, args.steps))}
    for folder, at in closed.items():
        path = shlex.quote(folder)
        block("Let Sautium read your music",
              f"The permissions of {printable(at)} keep Sautium out: it reads as {user}, without\n"
              f"{user}'s other groups. This lets it read the music folder and what is made there later. Albums\n"
              "moved in from elsewhere on the same disk keep their own permissions: run it again for them.",
              ([] if shutil.which("setfacl") else ["sudo apt-get install -y acl"] if shutil.which("apt-get") else [])
              + [f"sudo setfacl -R -m u:{uid}:rX,d:u:{uid}:rX {path}"],
              [f"sudo setfacl -R -x u:{uid},d:u:{uid} {path}"])
    if closed:
        shown.append("music folder")
    if not power_allowed(power_read()) and offer("power"):
        power_block()
        shown.append("power")
    gen3 = pcie_gen3()
    if gen3 and offer("pcie"):
        pcie_block(gen3)
        shown.append("pcie")
    journal = journal_in_memory()
    disk_of_journal = journal_disk() if journal else "unknown"
    if journal and journal_belongs_on(disk_of_journal) and (not journal["step"] or offer("journal")):
        if journal_lines(journal, disk_of_journal, step=True):
            shown.append("journal")
    shared = shared_network()
    if shared and offer("arp", " ".join((shared[0], *shared[1]))):
        arp_block(*shared)
        shown.append("arp")
    steps = {
        "linger": ("Updates while signed out", lingering, "on.",
                   "not set — updates run only while you are signed in."),
        "automount": ("Plugged disks", automount_installed, "will appear in Sautium.",
                      "not set — Sautium shows the folders named with --music only."),
        "automount update": ("Plugged disks", lambda: not automount_stale(files), "the automount is this release's.",
                             "the automount is an earlier release's — plugged disks appear as before."),
        "ntfs-3g": ("Windows-formatted disks", ntfs_3g, "ntfs-3g is installed.",
                    "not set — this system's own NTFS driver opens what it can."),
        "power": ("Restart and Turn off from the Web UI", lambda: power_allowed(power_read()), "allowed.",
                  "not set — run ./sautium power to see the step again."),
        "pcie": ("PCIe", lambda: pcie_gen3() is None, "Gen 2 from the machine's next start.", "not changed — Gen 3."),
        "journal": ("Journal", lambda: journal_in_memory() is None, "kept on disk.", "not set — kept in memory only."),
        "arp": ("Two network links on one network", lambda: shared_network() is None,
                "each answers for its own address.", "not set — each still answers for the other's address.")}
    if left:
        say("Left out at an earlier run: " + "; ".join(steps[step][0] for step in left)
            + f". To see the steps again: {STEPS_COMMAND}")
    asked = not args.yes and sys.stdin.isatty()
    if shown and asked:
        try:
            input("The setup runs no sudo itself and waits here: paste each block you want into a second terminal, "
                  "let it finish there, then press Enter here (Enter alone goes on without them): ")
        except EOFError:
            asked = False
    for folder in closed:
        say(f"Music folder {printable(folder)}: " + ("not open to Sautium yet." if closed_in(folder, args.steps)
                                                     else "open to Sautium."))
    unset = {step: form for step, form in offered.items() if not steps[step][1]()}
    for step in offered:
        if step in shown:
            name, _, done, not_done = steps[step]
            say(f"{name}: " + (not_done if step in unset else done))
    kept = {**{step: declined[step] for step in left}, **(unset if asked else {})}
    if asked and unset:
        say(f"What is not set is not asked again: {STEPS_COMMAND} shows the steps.")
    if kept != declined:
        state["declined"] = kept
        save_state(state)


# -- Restart and Turn off from the Web UI (PI-POWER-1, B-361) -------------------------
# The host agent stops the node itself, within each container's grace, then asks logind
# to restart or turn the machine off. Logind asks polkit whether this user may: one rule,
# written here into ./host/power for the person to read and install as root. A rule and
# not a sudoers line: the agent's units run with NoNewPrivileges, under which sudo can
# raise nothing — and they keep it. Lingering beside it: the agent starts the node again
# after the machine's start only from the user's own manager, which runs at boot only so.

POLKIT_RULES = "/etc/polkit-1/rules.d"
POWER_RULE_NAME = "50-sautium-power.rules"
POWER_RULE = """\
// Sautium (written by ./sautium power; installed by the person, as root).
// The user {user} may turn this machine off and restart it with no password:
// the Web UI's More > This machine > Restart machine and Turn off machine, which
// Sautium's host agent asks once it has stopped Sautium itself. Nothing else:
// no suspend, and never past another user's program that holds the shutdown
// (a system upgrade) - the actions that ignore one are not granted.
polkit.addRule(function(action, subject) {{
    if (subject.user == "{user}" &&
        ({actions})) {{
        return polkit.Result.YES;
    }}
}});
"""


def power_rule_text(user: str) -> str:
    if not agent.POLKIT_USER.fullmatch(user):
        raise Stop(f"the user name {user!r} cannot be named in a polkit rule as it is")
    actions = " ||\n         ".join(f'action.id == "{a}"' for a in agent.POLKIT_ACTIONS)
    return POWER_RULE.format(user=user, actions=actions)


def power_rule_file(user: str) -> Path:
    """The rule, written into ./host/power for the person to read and install."""
    folder = agent.host_dir(ROOT) / "power"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / POWER_RULE_NAME
    agent._write_private(path, power_rule_text(user).encode(), 0o644)
    return path


POWER_UNDO = [f"sudo rm -f {POLKIT_RULES}/{POWER_RULE_NAME}"]


def power_read() -> Optional[dict]:
    """What logind lets this user do to the machine, asked where the agent
    asks it — a unit of this user's own manager, in no session: a terminal on
    the machine's own screen may be allowed what the agent is not. None where
    it could not be asked."""
    result = run(["systemd-run", "--user", "--wait", "--pipe", "--quiet", "--collect", "--",
                  sys.executable, "-I", str(ROOT / "scripts" / "host_agent.py"), "power-check"], timeout=90)
    try:
        read = json.loads(out(result)) if result.returncode == 0 else None
    except ValueError:
        return None
    return read if isinstance(read, dict) else None


def power_allowed(read: Optional[dict]) -> bool:
    return bool(read) and all(read.get(act) == "yes" for act in agent.POWER_VERBS)


def power_block() -> None:
    """The rule's root step, polkit's own package first where the system has
    none (logind then lets no user but root power the machine). The rule
    names this user as polkit knows it: by name, never a number."""
    user = pwd.getpwuid(os.getuid()).pw_name
    if not agent.POLKIT_USER.fullmatch(user):
        say()
        say(f"Restart and Turn off from the Web UI: the user name {printable(user)} cannot be named in a polkit")
        say("rule as it is, so this optional step is left out.")
        return
    rule = power_rule_file(user)
    commands = []
    if not os.path.isdir(POLKIT_RULES):
        if not shutil.which("apt-get"):
            say()
            say("Restart and Turn off from the Web UI need polkit: install it with this system's package")
            say("manager, then run ./sautium power again.")
            return
        commands.append("sudo apt-get install -y polkitd")
    commands += [f"A={shlex.quote(str(rule.parent))}",
                 f'sudo install -m 0644 "$A/{POWER_RULE_NAME}" {POLKIT_RULES}/']
    block("Restart and Turn off from the Web UI (optional)",
          "So that More › This machine can restart this machine or turn it off — Sautium stops itself\n"
          f"first, cleanly — one small rule lets {user} do that with no password, and nothing else.\n"
          f"Read it first: {rule}",
          commands, POWER_UNDO)


def cmd_power(args) -> int:
    """The steps that let the Web UI restart and turn off this machine, and
    stop Sautium — lingering alone for that, so the node starts with the
    machine: said where missing, checked after, and the node told (a power
    read)."""
    refuse_root()
    if not agent_installed():
        raise Stop("this node has no host agent: run ./sautium to install it first")
    user = os.environ.get("USER") or str(os.getuid())
    read = power_read()
    if power_allowed(read) and lingering():
        say("Restart, Turn off and Stop Sautium are allowed on this machine: nothing to install.")
        hqp_leave("power")
        return 0
    if not power_allowed(read):
        if read and read.get("held"):
            say("Another program holds this machine's shutdown now: "
                + "; ".join(printable(f"{h.get('who')} ({h.get('why')})") for h in read["held"]))
        power_block()
    if not lingering():
        block("Sautium back after the machine's start",
              "After a restart Sautium starts again from your own user's services. Without this they run\n"
              "only once you sign in to this machine.",
              [f"sudo loginctl enable-linger {shlex.quote(user)}"],
              [f"sudo loginctl disable-linger {shlex.quote(user)}"])
    if sys.stdin.isatty():
        try:
            input("Paste each block into a terminal that may use sudo, let it finish there, then press Enter here: ")
        except EOFError:
            pass
    read = power_read()
    said = {True: "allowed.", False: "not yet allowed — the Web UI says what is missing."}
    say("Restart and Turn off: " + said[power_allowed(read) and lingering()])
    say("Stop Sautium: " + said[lingering()])
    # The node's page reads it again from the agent's answer
    hqp_leave("power")
    return 0


def automount_renewed(state: dict) -> bool:
    """Whether the automount went from an earlier release's to this one's
    since a run that offered the update: the node then starts again, to
    watch the folder the new script writes to (a node holds its watch from
    its start)."""
    if not state.get("automount_stale") or not automount_installed():
        return False
    files = automount_files(agent.host_dir(ROOT) / "automount", os.getuid(), os.getgid())
    if automount_stale(files):
        return False
    state.pop("automount_stale")
    save_state(state)
    return True


def first_music(args, state: dict, by_line: bool, docker_root: Optional[str]) -> Optional[str]:
    """The music folder of a node that is being set up for the first time,
    asked at the terminal: named before the node starts, it needs no second
    run, whose restart may fall into the minutes in which a new account's key
    is made. None: none named now, or nobody there to ask."""
    if by_line or args.yes or state.get("done") or not sys.stdin.isatty() or \
            set(held_roots(ROOT / ROOTS_OVERRIDE)) - {AUTOMOUNT_BASE}:
        return None
    say()
    while True:
        try:
            typed = input("Where is your music on this machine? Type the whole path of its folder "
                          "(Enter alone: name it later): ").strip()
        except EOFError:
            return None
        if not typed:
            return None
        typed = os.path.expanduser(typed)
        why = root_refusal(typed, docker_root=docker_root)
        if why is None:
            return typed
        say(f"{printable(typed)}: {why}")


def cmd_setup(args) -> int:
    refuse_root()
    check_checkout()
    check_machine()
    kind, sentence = docker_state()
    if kind != "ok":
        # Before the person installs anything for a machine that could do
        # nothing with it
        nowhere = no_image_anywhere()
        if nowhere:
            raise Stop(nowhere)
    if kind == "denied":
        user = os.environ.get("USER") or str(os.getuid())
        block("Docker for this user", sentence + ". Membership of the docker group lets this user\n"
              "start containers — which on this machine is as much as root may do.",
              [f"sudo usermod -aG docker {shlex.quote(user)}"],
              [f"sudo gpasswd -d {shlex.quote(user)} docker"])
        raise Stop(group_takes_effect())
    if kind != "ok":
        raise Stop(sentence)
    if manager_lacks_docker():
        raise Stop("Docker answers this terminal but not this user's services, which started before the user "
                   "joined the docker group and keep the groups they started with — the host agent's updates "
                   "run there. Restart this machine (sudo reboot), or those services alone (sudo systemctl "
                   f"restart user@{os.getuid()}.service — it stops what they run, HQPlayer among them), then run "
                   "./sautium again")
    say(sentence)
    note = buildx_note()
    if note:
        say(note)
    release_step()

    m = machine()
    held = agent.read_env(ROOT / ".env")
    volume = database_volume_exists()
    preset = birth_of(held, args.preset, machine_tier.birth_preset(
        m["ram_gib"], m["docker_root_medium"], m["docker_root_free_gb"])[0], volume)
    by_line = keeps_music_line(held)
    if by_line and args.music:
        raise Stop("this install reads its music where MUSIC_LIBRARY_PATH in .env says, and --music is for an "
                   "install that picks its folder in Sautium. To change over, delete that line from .env and run "
                   "this again: Sautium then reads the whole library again from the folder you choose")
    state = load_state()
    assistant = args.assistant or ("claude" if held.get("SAUTIUM_IMAGE_ASSISTANT_CLI") == "1" else "none")
    chosen = {**held, **image_choice(held, preset=preset, asked_preset=args.preset, assistant=assistant)}
    # What the node is after this run, by what its image carries: one born
    # Nano is that no more once --preset full gave it the models
    becomes = "nano" if chosen["SAUTIUM_IMAGE_MODELS"] == "0" else None
    say(f"This machine: {machine_line(m, becomes)}. "
        + (f"To analyse your music on it instead, run {FULL_COMMAND}, now or later."
           if becomes == "nano" else "Change it later in Sautium: More › This machine."))
    need = NEED_GB[preset]
    if not volume and m["docker_root_free_gb"] is not None and m["docker_root_free_gb"] < need:
        raise Stop(f"{m['docker_root']} has {m['docker_root_free_gb']:.0f} GB free, and this node needs "
                   f"{need} GB there: free some space and run ./sautium again")
    if not node_running():
        taken = ports_taken()
        if taken:
            raise Stop("another program holds a port Sautium needs: " + ", ".join(taken)
                       + ". Stop it (sudo ss -ltnup shows which) and run ./sautium again")
    low = undervoltage_now()
    if low:
        say("Warning: this Pi's power supply is under its voltage right now. Under load it can switch")
        say("the Pi off. Use the official power supply.")

    refusal = build_refusal(state, chosen, image_plan(chosen))
    if refusal:
        raise Stop(refusal)
    music, disk = args.music or first_music(args, state, by_line, m.get("docker_root")), None
    if music and os.path.isdir(music):
        # A folder on a disk no line of /etc/fstab mounts (a desktop mounted
        # it, or a person by hand): the setup's own line for that disk, which
        # mounts it under the folder the node reads disks in
        real = os.path.realpath(music)
        desktop = desktop_mounted(real) and desktop_automounter() and mounted_outside_fstab(real) is not None
        disk = disk_of(real, systemd_version())
        if disk is None and desktop:
            raise Stop(f"--music {music}: it is on a disk this machine's desktop mounts only while you are "
                       "signed in, and Sautium starts with the machine. Mount the disk at every start (a line of "
                       "/etc/fstab: read-only, nofail) and name the folder where it then lies")
        if disk is not None:
            disk["desktop"], disk["real"] = desktop, real
            disk["why"] = (f"{music} is on a disk this machine's desktop mounts only while you are signed in to it.\n"
                           "Sautium starts with the machine, before that." if desktop
                           else f"{music} is {on_a_mount(real)}: {SEEN_AT_START}")
    if music and (disk is None or not disk["desktop"]):
        refuse_root_of(music, m.get("docker_root"))         # before any step is printed and waited for
    host = agent.host_dir(ROOT)
    host.mkdir(mode=0o700, exist_ok=True)
    folders = [os.path.realpath(music)] if music else []
    folders += [r for r in held_roots(ROOT / ROOTS_OVERRIDE) if r != AUTOMOUNT_BASE and r not in folders]
    root_steps(args, state, automount=not by_line, disk=disk, roots=folders)

    if not by_line:
        # A folder on a disk the desktop mounts is never a root: its bind
        # would be made by Docker whenever the disk is out — a folder of
        # root's in the desktop's own place for that disk. With the line
        # pasted its disk lies under the folder the node reads disks in, and
        # the folder named is added there, in the Web UI. (A disk someone
        # mounted by hand stays the root it was named as until it is
        # forgotten: `follows`.)
        moved = disk is not None and disk["desktop"] and fstab_line(disk["point"]) is not None
        if disk is not None and disk["desktop"] and not moved:
            raise Stop(f"the music disk is not set, so Sautium would not read {music}: paste the block above, "
                       f"then run ./sautium again and add {named(disk)} as a music folder in Sautium "
                       "(More › Library)")
        roots = chosen_roots(None if moved else music, held_roots(ROOT / ROOTS_OVERRIDE), m.get("docker_root"))
        write_roots(roots)
        boot_mount_steps(roots, held_labels(ROOT / ROOTS_OVERRIDE), shown=disk["point"] if disk else None)
        if moved:
            say(f"Then add {named(disk)} as a music folder in Sautium (More › Library).")
        elif disk is None and music and os.path.realpath(music) in roots:
            # A mount the setup has no line for (someone's own line of
            # /etc/fstab, a network share): taken as it is, and said. Never
            # its parent: that would be a root the person did not name.
            said = on_a_mount(os.path.realpath(music))
            if said:
                say(f"{music} is {said}: {SEEN_AT_START}")
                say(NOT_SEEN_LATER)
        (ROOT / "data" / "no-library").mkdir(parents=True, exist_ok=True)
    plan = env_plan(held, preset=preset, asked_preset=args.preset, ram_gib=m["ram_gib"],
                    assistant=assistant, volume_exists=volume, roots=not by_line, hqplayer=hqplayer_folder())
    changed = write_env(plan)
    if changed:
        say(".env: " + ", ".join(k for k in changed if k != "POSTGRES_PASSWORD")
            + (" (and the database's password)" if "POSTGRES_PASSWORD" in changed else ""))
    if "HQPLAYER_DATA_DIR" in changed:
        say(f"HQPlayer's folder {plan['HQPLAYER_DATA_DIR']}: Sautium reads its log and its settings there, "
            "read-only, to say why a track did not play, which DAC it plays to, and whether its filters run on "
            "the graphics card (HQPLAYER_DATA_DIR in .env; an empty value there turns it off).")

    env = agent.read_env(ROOT / ".env")
    build(state, env, image_plan(env))
    if agent.install(ROOT) != 0:
        raise Stop("the host agent could not be installed (its own lines above say why)")
    if not by_line and automount_renewed(state) and node_running():
        let_the_key_finish()
        say(node_stop.STOP_WAIT_WORDS)
        run(agent.compose_cmd(ROOT) + ["restart", "backend"], timeout=node_stop.COMPOSE_STOP_TIMEOUT_S)
    start()
    state["done"] = True
    save_state(state)
    last_screen(m, becomes, preset)
    return 0


def signed_open(path: str, timeout: float):
    """The answer to a GET of `path` on this node's own API on loopback,
    signed as the host with the node's API secret — a file the node writes,
    read as such; None where there is none."""
    raw = read_small(ROOT / "data" / "node_identity" / ".api_secret")
    if not raw:
        return None
    key = raw.strip()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    digest = hashlib.sha256(b"").hexdigest()
    sig = hmac.new(key, f"GET\n{path}\n{ts}\n{nonce}\n{digest}".encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(NODE_API + path, headers={
        "X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce, "X-Sautium-Sig": sig})
    opener = urllib.request.build_opener(agent._NoRedirect, urllib.request.ProxyHandler({}))
    try:
        return opener.open(request, timeout=timeout)
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return None


def signed_get(path: str) -> Optional[dict]:
    """The JSON of signed_open; None where there is none."""
    response = signed_open(path, timeout=10)
    if response is None:
        return None
    try:
        with response:
            return json.loads(response.read(65536))
    except (OSError, ValueError):
        return None


# The pairing code the node mints (backend/device_auth.PIN_GROUPS: 7 groups
# of 4, 140 bits — nobody types it, so it is long; held to it by a test)
PAIRING_CODE = re.compile(r"[A-HJ-NP-Z2-9]{4}(?:-[A-HJ-NP-Z2-9]{4}){6}")
# What pairing gives: backend/pairing.PAIRED_DEVICE's words (this file runs
# no backend code on the host; tests/test_pairing_words.py holds them equal)
PAIRED_DEVICE = ("A paired device can do everything you can here. Pair your own devices, "
                 "and those of people you trust as yourself.")
SCAN_THIS = "Scan this with the Camera app of the other device, or open the link under it, within a few minutes:"
OPEN_HERE = "To sign in a browser on this computer, open this within a few minutes:"
NO_HOME_NETWORK = "This computer is not connected to a home network, so no other device can open Sautium."


def cmd_pair(args) -> int:
    refuse_root()
    answer = signed_get("/api/auth/pin")
    code = str((answer or {}).get("code", ""))
    if not PAIRING_CODE.fullmatch(code):
        raise Stop("the node gave no pairing code: it must be running (docker compose up -d) and have "
                   "its account (open its address and create it first)")
    addresses = own_addresses()
    url = f"http://{addresses[0] if addresses else '127.0.0.1'}:{WEB_PORT}/#pair={code}"
    if addresses:
        picture = qr(url)
        say(SCAN_THIS if picture else "Open this on the other device within a few minutes:")
    else:
        picture = None
        say(NO_HOME_NETWORK)
        say()
        say(OPEN_HERE)
    say()
    say((picture or url).rstrip("\n"))
    say()
    say(PAIRED_DEVICE)
    return 0


def cmd_update(args) -> int:
    refuse_root()
    if not agent_installed():
        raise Stop("this node has no host agent: run ./sautium to install it")
    let_the_key_finish()
    requests = ROOT / "run" / "requests"
    try:
        fd = os.open(requests, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise Stop(f"the requests folder cannot be opened ({e.strerror}): run ./sautium")
    # A folder the node's container writes: the name is made, never opened.
    # One already there — whatever a container left under it, a FIFO or a
    # link — is the same request to the agent, which reads names alone.
    try:
        os.close(os.open("update", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_CLOEXEC, 0o600, dir_fd=fd))
    except FileExistsError:
        pass
    except OSError as e:
        raise Stop(f"the request could not be left ({e.strerror}): run ./sautium")
    finally:
        os.close(fd)
    say("Asked for the newest signed release; the host agent is working (an update takes minutes — longer when "
        "the release's image is downloaded, most of an hour where a small board has to build it) …")
    say("  " + node_stop.STOP_WAIT_WORDS)
    log = agent.host_dir(ROOT) / "agent.log"
    before = log.stat().st_size if log.exists() else 0
    # The agent's own unit, waited for: it takes the request just left
    run(["systemctl", "--user", "start", "--wait", "sautium-host-agent.service"], timeout=4 * 3600)
    with open(log, "rb") as f:
        f.seek(before)
        for line in f.read(65536).decode("utf-8", "replace").splitlines():
            say("  " + printable(line))
    return 0


def mount_target(line: str) -> str:
    """The mount point of one line of `findmnt -rn -o TARGET,…`, as its own
    letters: findmnt -r writes a space in a path as \\x20, and may write a
    letter outside ASCII a byte at a time."""
    return re.sub(rb"\\x([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]),
                  line.split(" ", 1)[0].encode("utf-8", "surrogateescape")).decode("utf-8", "replace")


def mounts_under(roots: List[str], findmnt_rn: str) -> List[str]:
    """The lines of `findmnt -rn -o TARGET,FSTYPE,OPTIONS` whose mount point
    is a root or lies under one: a plugged disk the automount mounted, a disk
    mounted at a root when the machine started. (`findmnt -R <folder>` says
    nothing of a folder that is not itself a mount point — which the
    automount's folder never is.)"""
    return [line for line in findmnt_rn.splitlines()
            if any(mount_target(line) == root or mount_target(line).startswith(root.rstrip("/") + "/")
                   for root in roots)]


def cmd_status(args) -> int:
    refuse_root()
    kind, sentence = docker_state()
    say(sentence)
    note = buildx_note() if kind == "ok" else None
    if note:
        say(note)
    say(f"Folder: {ROOT}  commit {agent.head(ROOT)[:12]}  image {agent.image_of(ROOT)}")
    digests = out(run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", agent.image_of(ROOT)]))
    if digests:
        # A digest of the release's own registry: a locally built image may
        # list a digest of its own name too
        named = image_plan(agent.read_env(ROOT / ".env")).references
        say("Image: the release's own, downloaded" if any(f'"{reference}"' in digests for reference in named)
            else "Image: built on this machine")
    cache = [line.split("\t") for line in out(run(["docker", "system", "df", "--format",
                                                    "{{.Type}}\t{{.Reclaimable}}"])).splitlines()]
    kept = next((row[1] for row in cache if len(row) == 2 and row[0] == "Build Cache"), "")
    if re.match(r"\d+(\.\d+)?GB", kept):
        say(f"Docker keeps {printable(kept.split()[0])} from earlier builds of the image; `docker builder prune` "
            "frees it (the next build on this machine then starts from nothing).")
    say("Containers:")
    for line in out(run(agent.compose_cmd(ROOT) + ["ps", "--format", "{{.Name}}\t{{.Status}}"])).splitlines():
        say("  " + line)
    if setup_code() and (ROOT / "data" / "node_identity" / "account.json").exists():
        say("Account: no key yet. Password lost? Start over on the sign-in page, and your library stays: it asks for "
            "the setup code in data/node_identity/setup_code.txt.")
    say(f"Host agent: {'installed' if (agent.host_dir(ROOT) / 'bin' / 'sautium-host-agent').exists() else 'not installed'}"
        f" · lingering {'on' if lingering() else 'off (updates run only while you are signed in)'}")
    hqp = hqp_held()
    if hqp is not None:
        say(f"HQPlayer: the unit {hqp['unit']} ({'made by ./sautium hqplayer' if hqp.get('made') else 'yours'}), "
            + out(run(["systemctl", "--user", "is-active", hqp["unit"]])))
    elif hqp_binary():
        say("HQPlayer: installed; ./sautium hqplayer lets the Web UI start and stop it")
    say_roots()
    swap_lines(swaps(read_line("/proc/swaps"), out(run(["lsblk", "-J", "-o", "NAME,RM,TRAN,ROTA"]))), step=False)
    gen3 = pcie_gen3()
    if gen3:
        say(pcie_line(gen3))
    journal = journal_in_memory()
    if journal:
        journal_lines(journal, journal_disk(), step=False)
    tailnet = tailnet_address()
    if tailnet:
        say(f"Tailscale: this machine is {tailnet} on a tailnet; Sautium answers there too.")
        if funnel_on(out(run(["tailscale", "funnel", "status", "--json"])),
                     out(run(["tailscale", "funnel", "status"]))):
            say("  WARNING: Tailscale Funnel is on. Sautium must never be reachable from the open "
                "internet: turn Funnel off (tailscale funnel reset).")
        expiry = key_expiry(out(run(["tailscale", "status", "--json"])))
        if expiry:
            say(f"  This machine's Tailscale key expires {expiry}: sign it in again before then, "
                "or the address stops answering.")
    low = undervoltage_now()
    if low:
        say("Power: the supply is under its voltage right now.")
    # The last update's answer, as the host agent wrote it to its own log
    log = (agent._read_bounded(agent.host_dir(ROOT) / "agent.log", 4 * 1024 * 1024) or b"").decode("utf-8", "replace")
    last = [line for line in log.splitlines() if re.match(r"\[host-agent\] \S+ \S+ update: ", line)][-1:]
    if last:
        say("Last update: " + printable(last[0].split("] ", 1)[1]))
    return 0


def say_roots() -> List[str]:
    """The roots as `status` and `roots` say them; the roots themselves."""
    override = ROOT / ROOTS_OVERRIDE
    roots = held_roots(override)
    systemd = systemd_version()
    stepped = [r for r in roots if r != AUTOMOUNT_BASE and (old_boot_mount(r) or disk_of(r, systemd))]
    targets = out(run(["findmnt", "--fstab", "-n", "-o", "TARGET"]))
    forgotten = [point for point, old in forgotten_old_lines(roots, targets)
                 if fstab_line(f"{AUTOMOUNT_BASE}/{old['uuid']}") is None]     # else its disk is seen there
    for line in root_lines(roots, out(run(["findmnt", "-rn", "-o", "TARGET,FSTYPE,OPTIONS"])), held_labels(override),
                           stepped, held_by_the_node(), forgotten):
        say(line)
    return roots


def disks_folder_ready() -> bool:
    """The automount's folder holds the labels' folder, which the
    automount's install and the setup's fstab block both make: the node
    reads it as the folder disks are mounted in (library_root._disks_folder)."""
    return os.path.isdir(os.path.join(AUTOMOUNT_BASE, NAMES_DIR))


def cmd_roots(args) -> int:
    """The folders this node may read music from; `--forget` takes one out of
    the override — the folder itself, and whatever mounts it, untouched."""
    refuse_root()
    if keeps_music_line(agent.read_env(ROOT / ".env")):
        raise Stop("this install reads its music where MUSIC_LIBRARY_PATH in .env says: it has no roots")
    if not args.forget:
        if not say_roots():
            say("This node has no music roots yet: run ./sautium (and name a folder with --music).")
        return 0
    roots = held_roots(ROOT / ROOTS_OVERRIDE)
    asked = os.path.normpath(args.forget)
    root = next((r for r in roots if r in (asked, os.path.realpath(asked))), None)
    if root == AUTOMOUNT_BASE:
        raise Stop(f"{AUTOMOUNT_BASE} is where plugged disks appear: it leaves with the automount itself "
                   "(./sautium remove prints how)")
    if root is None:
        raise Stop(f"{printable(args.forget)} is not one of this node's music roots (./sautium roots lists them)")
    old = OLD_BOOT_MOUNT_POINT.fullmatch(root)
    moved_to = f"{AUTOMOUNT_BASE}/{old.group(1)}" if old else None
    # The node takes the albums along at its start, by the disk's UUID,
    # wherever its disks' folder is one (library_root.apply's own condition):
    # the new line, or the automount, then mounts the disk at the new point
    moved = bool(moved_to and AUTOMOUNT_BASE in roots and disks_folder_ready())
    if moved:
        say(f"Sautium finds the albums under {root} at {moved_to} when it starts again; nothing is removed.")
    else:
        say(f"Albums under {root} will show as not connected in Sautium; nothing is removed. Forget them, "
            "or add another folder, in More › Library.")
    write_roots([r for r in roots if r != root])
    if node_running():
        start()
        say(f"Forgotten: Sautium no longer reads {root}. The folder itself is untouched.")
    else:
        say(f"Forgotten: Sautium will no longer read {root} from its next start. The folder itself is untouched.")
    if old and fstab_line(root):
        say()
        say("A line of /etc/fstab still mounts its disk there. To take that back too (paste into a terminal")
        say("that may use sudo):")
        say()
        for line in boot_mount_undo(root):
            say("    " + line)
        say()
    elif root_state(root, []) == "empty" and os.stat(root).st_uid == 0 and not os.path.ismount(root):
        say(f"The empty folder left in its place is root's: sudo rmdir {shlex.quote(root)}")
    if moved and fstab_line(moved_to) and not os.path.ismount(moved_to):
        # The node that held the old mount point held the disk with it: a
        # mount asked for while it ran may have found the disk busy
        say(f"Its disk is not mounted at {moved_to} now: plug it in again, and it appears in Sautium.")
    return 0


def way_back() -> Tuple[Optional[str], List[str]]:
    """The nickname of this node's account (None: none read) and what brings
    its identity back once its data is gone: its password, its identity file
    alone, or nothing said where there is no identity."""
    folder = ROOT / "data" / "node_identity"

    def read(name: str) -> Optional[dict]:
        """The folder's file: None with none there, {} for one that does not read."""
        try:
            os.lstat(folder / name)
        except FileNotFoundError:
            return None
        except OSError:
            return {}
        try:
            value = json.loads(read_small(folder / name) or b"")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    account, info = read("account.json"), read("node_info.json")
    if account is None and info is None and not os.path.lexists(folder / "node_ed25519.key"):
        return None, []
    named = (account or {}).get("username") or (info or {}).get("username")
    nickname = named if isinstance(named, str) else None
    way = console_command.way_back(account, info)
    if way == console_command.BY_PASSWORD:
        return nickname, ["A backup kept elsewhere is the way back. The identity comes back from its nickname and",
                          "password; what it earned by computing is earned again."]
    return nickname, [console_command.way_back_words(way, "./sautium identity export", str(folder), first=True)]


def postgres_image() -> Optional[str]:
    """The database's image, where it is on this machine: not Sautium's own,
    so `remove` leaves it and says so."""
    name = out(run(agent.compose_cmd(ROOT) + ["config", "--images", "postgres"])).strip()
    return name if name and run(["docker", "image", "inspect", name]).returncode == 0 else None


def cmd_remove(args) -> int:
    """Take Sautium off this machine: everything it runs and installed; the
    data only with --data, after the node's nickname is typed."""
    refuse_root()
    env = agent.read_env(ROOT / ".env")
    nickname = None
    if args.data:
        nickname, words = way_back()
        say("--data removes this node's database, its identity, its downloaded models and its backups.")
        for line in words:
            say(line)
        typed = input("Type the node's nickname to go on: " if nickname
                      else "Type REMOVE to go on: " if words
                      else "This node has no account. Type REMOVE to go on: ").strip()
        if typed != (nickname or "REMOVE"):
            raise Stop("nothing was removed: that is not the node's nickname")
    done = []

    def compose(what: str, *step: str, timeout: int) -> bool:
        result = run(agent.compose_cmd(ROOT) + list(step), timeout=timeout)
        if result.returncode:
            said = result.stderr.decode("utf-8", "replace").strip().splitlines()
            say(f"  could not {what}: {printable(said[-1]) if said else 'docker compose said nothing'}")
        return result.returncode == 0

    # The node stopped first: its own stop removes its port mapping at the router
    say(node_stop.STOP_WAIT_WORDS)
    if compose("stop the node", "stop", timeout=node_stop.COMPOSE_STOP_TIMEOUT_S):
        done.append("the node stopped")
    down = ["down", "--remove-orphans", "--rmi", "local"] + (["--volumes"] if args.data else [])
    if compose("remove the containers", *down, timeout=600):
        done.append("containers, networks and images removed" + (", and the database" if args.data else ""))
    elif args.data:
        # The database is the volume: its files are not deleted beside a volume that stayed
        raise Stop("the database's volume was not removed, so nothing of the node's data was deleted. "
                   "Mend what docker compose said above and run this again")
    postgres = postgres_image()          # asked while .env and the compose files are there
    # An image pulled by digest is not gone when its name is: its digest
    # still names it. What the node's images and the agent's state name is
    # removed by that too
    # And the image of the release before, which the agent keeps under its
    # own name until the next update
    installed = agent.load_state(ROOT).get("installed") or {}
    references = {installed.get("reference"), installed.get("previous_reference"),
                  *(agent.load_state(ROOT).get("pulled") or [])}
    named = {name for name in (installed.get("image"), installed.get("previous"))
             if isinstance(name, str) and re.fullmatch(r"sautium-backend:[A-Za-z0-9._-]{1,120}", name)}
    for image in ({env.get("SAUTIUM_BACKEND_IMAGE"), agent.DEFAULT_IMAGE} | named) - {None, ""}:
        digests = out(run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image]))
        if digests.startswith("["):
            references |= set(json.loads(digests))
        run(["docker", "image", "rm", image])
    for reference in references:
        if isinstance(reference, str) and re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", reference):
            run(["docker", "image", "rm", reference], timeout=300)
    hqp = hqp_held()
    if hqp is not None and hqp.get("made"):
        run(["systemctl", "--user", "disable", "--now", hqp["unit"]], timeout=120)
        (agent.unit_dir() / hqp["unit"]).unlink(missing_ok=True)
        run(["systemctl", "--user", "daemon-reload"])
        done.append(f"HQPlayer's unit {hqp['unit']} (made by ./sautium hqplayer) removed; HQPlayer itself stays")
    hqp_record_path().unlink(missing_ok=True)
    if (agent.host_dir(ROOT) / "agent.env").exists() or (agent.unit_dir() / "sautium-host-agent.path").exists():
        agent.uninstall(ROOT)
        done.append("the host agent's units and starter removed")
    power_rule_written = (agent.host_dir(ROOT) / "power").exists()
    for path in (agent.host_dir(ROOT) / "bin", agent.host_dir(ROOT) / "automount", agent.host_dir(ROOT) / "power"):
        shutil.rmtree(path, ignore_errors=True)
    for name in ("host/setup.state", "host/setup-build.log", "host/setup-build.exit"):
        (ROOT / name).unlink(missing_ok=True)
    if args.data:
        # .env names the roots override in COMPOSE_FILE: the two go together,
        # or every later compose command in this folder fails on a file gone
        (ROOT / ROOTS_OVERRIDE).unlink(missing_ok=True)
        # The node ran as this checkout's owner: its files are this user's
        left = []
        for folder in ("data", "backend/data", "run"):
            shutil.rmtree(ROOT / folder, onerror=lambda _f, path, _e: left.append(path))
        (ROOT / ".env").unlink(missing_ok=True)
        done.append("the node's data removed" + (
            f" — but for {len(left)} file(s) another user owns (the first: {left[0]})" if left else ""))
    for line in done or ["nothing of Sautium's was running or installed"]:
        say("  " + line)
    if postgres:
        say("  PostgreSQL's image stays in Docker, for another program here may use it. To remove it too:")
        say(f"  docker image rm {postgres}")
    user = os.environ.get("USER") or str(os.getuid())
    say()
    say("What only root can take back, if you ran it (paste into a terminal that may use sudo):")
    say()
    if lingering():
        say(f"    sudo loginctl disable-linger {shlex.quote(user)}")
    if automount_installed() or os.path.exists("/usr/local/lib/sautium/automount"):
        for line in AUTOMOUNT_UNDO:
            say("    " + line)
    if power_rule_written:
        # Its folder cannot be read by this user: the rule is taken back
        # wherever this setup wrote it for the person
        for line in POWER_UNDO:
            say("    " + line)
    for point in boot_mounts(out(run(["findmnt", "--fstab", "-n", "-o", "TARGET"]))):
        for line in boot_mount_undo(point):
            say("    " + line)
    if os.path.isdir(AUTOMOUNT_BASE):
        # The folder disks were mounted in, which the automount's block and
        # the fstab line's block both make: last, and only while it is empty
        # (rmdir removes nothing that holds anything — a disk still mounted
        # there keeps its folder)
        inside = [f"{AUTOMOUNT_BASE}/{name}" for name in (NAMES_DIR, ".unread")
                  if os.path.isdir(f"{AUTOMOUNT_BASE}/{name}")]
        say("    sudo rmdir " + " ".join(inside + [AUTOMOUNT_BASE]))
    say()
    if args.data and sys.stdin.isatty():
        # Last, and only after the data went by the nickname: the folder itself
        try:
            typed = input(f"Delete this folder too ({ROOT})? Type yes: ").strip().lower()
        except EOFError:
            typed = ""
        if typed == "yes":
            os.chdir("/")
            shutil.rmtree(ROOT, ignore_errors=True)
            say("Nothing of Sautium is left on this machine." if not ROOT.exists()
                else f"What could not be deleted is still in {ROOT} (another user's files): sudo rm -rf it.")
            return 0
    say(f"What is left: this folder ({ROOT})" + ("" if args.data else ", with the node's data in it (./data, "
        "backend/data, the database's volume): ./sautium remove --data takes those") + ".")
    say("Delete the folder itself when you no longer want it: rm -rf " + shlex.quote(str(ROOT)))
    return 0


# -- the identity file ------------------------------------------------------------------
# The node's key leaves and enters by the machine's own hands (SEC-S5 §16): here, and the
# launcher's window — never the Web UI. The host never opens the identity folder, which
# the node writes: desktop/identity_file runs in a container made for it from the
# backend's service, on the node's own files, and its stdin and stdout are all the host
# touches. The host keeps only its end: the person's file, the passphrase typed here.

# desktop/identity_file's own (held to them by a test)
IDENTITY_MAGIC = b"SAUTIUM-IDENTITY\0"
IDENTITY_SUFFIX = ".sautium-identity"
IDENTITY_FILE_MAX = 4 * 1024 * 1024
ANSWER_MAX = 65536
# The checkout's folders a container writes (the compose files' binds): no file of the
# host's goes there — a link the node left would take it anywhere
CONTAINER_WRITES = ("data", "backend/data", "run")


def identity_cmd(*args: str) -> List[str]:
    """`python -m desktop.identity_file` in a container of its own, made from the
    backend's service as compose defines it — its image, its mounts, its user (the
    entrypoint hands the folders over and drops root) — and gone after it: whether the
    backend runs or not (a refused start included)."""
    return agent.compose_cmd(ROOT) + ["run", "--rm", "--no-deps", "-T", "backend",
                                      "python", "-m", "desktop.identity_file", *args]


def node_said(result) -> str:
    """The last line the command said, as the terminal may show it."""
    lines = (result.stderr if isinstance(result.stderr, bytes) else b"").decode("utf-8", "replace").strip().splitlines()
    return printable(lines[-1]) if lines else "it said nothing"


def answer(result: subprocess.CompletedProcess) -> dict:
    """The command's one JSON line, read as a stranger's: bounded, an object."""
    if result.returncode != 0:
        raise Stop(node_said(result))
    try:
        reply = json.loads(result.stdout[:ANSWER_MAX])
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise Stop("the node's identity command gave no answer: " + node_said(result))
    return reply


def out_path(given: Optional[str]) -> Path:
    """Where the export is written: the file named, else one in the home folder —
    new, and never inside the checkout: a private key one `git add` from the
    public tree (its containers' folders are inside it too)."""
    path = Path(given or Path.home() / f"sautium-identity-{time.strftime('%Y%m%d')}{IDENTITY_SUFFIX}").absolute()
    parent = path.parent.resolve()
    checkout = ROOT.resolve()
    if parent == checkout or checkout in parent.parents:
        raise Stop(f"{path.parent} is inside Sautium's own folder: name a file of your own elsewhere "
                   "(the identity file holds this node's key)")
    if os.path.lexists(path):
        raise Stop(f"{path} is there already: name another file")
    return path


def write_private(path: Path, data: bytes) -> None:
    """A new file readable by its owner alone, never through a link."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def identity_export(args) -> int:
    path = out_path(args.out)
    line, keep, timeout = b"", False, 600
    offer = answer(run(identity_cmd("phrase")))
    if not args.no_passphrase:
        say("The file is locked with a passphrase: the phrase drawn for you, or one of your own.")
        say()
        say(f"    {printable(str(offer.get('phrase')))}      ({printable(str(offer.get('count')))})")
        say()
        say(printable(str(offer.get("words"))))
        say()
        first = getpass.getpass("Passphrase — the phrase above, or your own: ")
        if getpass.getpass("The passphrase again: ") != first:
            raise Stop("the two passphrases are not the same: nothing was written")
        line = first.encode("utf-8") + b"\n"
        verdict = answer(run(identity_cmd("check"), stdin=line))
        if verdict.get("zone") == "refused":
            raise Stop(printable(str(verdict.get("door"))))
        if verdict.get("zone") == "word":
            say(printable(str(verdict.get("door"))))
            if input("Type keep to keep it, anything else to choose another: ").strip().lower() != "keep":
                raise Stop("nothing was written")
            keep = True
        # What the meter says of it, as the Web UI's — the drawn phrase's own count while
        # it is the phrase drawn (desktop/identity_file.strength_line); a kept one's time
        # the door said above — then how it is read
        if verdict.get("zone") != "word":
            said = offer.get("meter") if first == offer.get("phrase") else verdict.get("meter")
            say(printable(str(said)))
        say(printable(str(verdict.get("note"))))
        expected = int(verdict.get("expected_s") or 0)
        timeout = max(600, 3 * expected + 300)
        say(f"Locking the file: {printable(str(verdict.get('expected_words')))} on this machine.")
    result = run(identity_cmd("export", *(["--no-passphrase"] if args.no_passphrase else []),
                              *(["--keep"] if keep else [])), stdin=line, timeout=timeout)
    if result.returncode != 0:
        raise Stop(node_said(result))
    data = result.stdout
    if not data.startswith(IDENTITY_MAGIC) or len(data) > IDENTITY_FILE_MAX:
        raise Stop("the node's identity command gave no identity file: " + node_said(result))
    write_private(path, data)
    say(f"Written to {path}, readable by you alone.")
    say()
    say(printable(str(offer.get("plain" if args.no_passphrase else "words"))))
    return 0


def identity_import(args) -> int:
    import threading
    try:
        data = agent._read_bounded(Path(args.file), IDENTITY_FILE_MAX)
    except OSError as e:
        raise Stop(f"{args.file} cannot be read: {e.strerror or e}")
    if not data or not data.startswith(IDENTITY_MAGIC):
        raise Stop(f"{args.file} is not a Sautium identity file")
    facts = answer(run(identity_cmd("peek"), stdin=data))
    if facts.get("refusal"):
        raise Stop(printable(str(facts["refusal"])))
    named = printable(str(facts.get("invite_code") or str(facts.get("public_key_hex"))[:16]))
    say(f"The identity file of {named}, made {printable(str(facts.get('created_at')))[:10]}.")
    flags = []
    if facts.get("another_identity"):
        say()
        say(printable(str(facts.get("another_words"))))
        if input("Type yes to bring it here all the same: ").strip().lower() != "yes":
            raise Stop("nothing was changed")
        flags = ["--another-identity"]
    passphrase = ""
    if facts.get("locked"):
        passphrase = getpass.getpass("The file's passphrase: ")
        say(f"Opening it: {printable(str(facts.get('expected_words')))} on this machine"
            + ("; the node keeps running meanwhile." if node_running() else "."))
    else:
        say(printable(str(facts.get("plain"))))
    child = subprocess.Popen(identity_cmd("import", *flags), cwd=str(ROOT), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    said: List[bytes] = []
    # stderr apart, so a child that says much never blocks on a pipe the host is not reading
    reader = threading.Thread(target=lambda: said.append(child.stderr.read(ANSWER_MAX)), daemon=True)
    reader.start()

    def finish(words: str) -> Stop:
        child.stdin.close()
        child.wait()
        reader.join()
        lines = b"".join(said).decode("utf-8", "replace").strip().splitlines()
        return Stop(printable(lines[-1]) if lines else words)

    child.stdin.write(passphrase.encode("utf-8") + b"\n" + str(len(data)).encode() + b"\n" + data)
    child.stdin.flush()
    # The opening's end is the child's own line: the host waits on it, it does not ask
    opened = child.stdout.readline(ANSWER_MAX)
    if not opened.startswith(b'{"opened"'):
        raise finish("the file was not opened: nothing was changed")
    # The node is left as it was found: a node that ran starts again on the
    # identity, one that did not stays down (the move's form: nothing may
    # run between the import and the restore)
    # A backend docker restarts by itself (restart: unless-stopped) runs for this: it would come up
    # on the identity, before a restore
    try:
        ran = bool(backend_ids("--status", "running", "--status", "restarting"))
    except Stop as e:
        finish("")              # the child leaves with nothing placed
        raise Stop(f"{e}: nothing was changed")
    say("Opened. The node stops while the identity is placed, and starts again on it." if ran
        else "Opened. The node is not running, and stays so.")
    if ran:
        say(node_stop.STOP_WAIT_WORDS)
        stopped = run(agent.compose_cmd(ROOT) + ["stop", "backend"], timeout=node_stop.COMPOSE_STOP_TIMEOUT_S)
        if stopped.returncode != 0:
            raise finish("the node could not be stopped: nothing was changed")
    child.stdin.write(b"place\n")
    child.stdin.flush()
    placed = child.stdout.readline(ANSWER_MAX)
    child.stdin.close()
    child.wait()
    reader.join()
    if ran:
        say("The node starts again …")
        # `up --wait`, as the setup's own start: the backend's healthcheck says it serves —
        # a container that runs for a moment is no answer (a key refused at its start ends it)
        started = run(agent.compose_cmd(ROOT) + ["up", "-d", "--no-build", "--wait", "--wait-timeout", "600",
                                                 "backend"], timeout=700)
    if not placed.startswith(b'{"placed"'):
        lines = b"".join(said).decode("utf-8", "replace").strip().splitlines()
        raise Stop((printable(lines[-1]) if lines else "the identity was not placed")
                   + ("; the node was started again as it was" if ran else "; nothing was changed"))
    if not ran:
        say(f"This node's identity is {named} now. The node was not running and is not started: docker compose "
            "up -d starts it — after the restore, where one is to come.")
        return 0
    if started.returncode != 0:
        raise Stop("the identity is placed, but the node did not start: " + node_said(started)
                   + ". Its log: docker compose logs backend")
    say(f"This node is {named} now. A browser signs in with its password, or by ./sautium pair.")
    return 0


def cmd_identity(args) -> int:
    refuse_root()
    return identity_export(args) if args.action == "export" else identity_import(args)


# -- HQPlayer on this machine (./sautium hqplayer; HQP-SERVICE-1) ----------------------
#
# The node starts, stops and restarts HQPlayer Desktop here through the host
# agent, on the one unit this command records in ./host/hqplayer.json — the
# person's own unit, adopted by its name and never written, or one this
# command makes (sautium-hqplayer.service). Either order of installing works:
# run it after HQPlayer is installed, again after any change. It writes the
# record, HQPlayer's line of .env and the unit it made; nothing else.

HQP_UNIT_MADE = "sautium-hqplayer.service"
HQP_BINARIES = ("/usr/bin/hqplayer6desktop", "/usr/bin/hqplayer5desktop")
HQP_PACKAGES = ("hqplayer6desktop", "hqplayer5desktop")
# A unit runs HQPlayer when its program or one of its words is HQPlayer's
# binary: a unit that wraps it (xvfb-run, env, a script naming it) too
HQP_RUNS = re.compile(r"(?:\bpath=|\bargv\[\]=[^;]*?\s|\bargv\[\]=)(/\S*/hqplayer[56]desktop)(?=\s|;|$)")


def hqp_binary() -> Optional[str]:
    return next((path for path in HQP_BINARIES if os.path.isfile(path)), None)


def hqp_package() -> Optional[str]:
    """The HQPlayer Desktop package installed, with its version."""
    for name in HQP_PACKAGES:
        version = out(run(["dpkg-query", "-W", "-f=${Version}", name]))
        if version and "no packages found" not in version:
            return f"{name} {version}"
    return None


def hqp_conf() -> Path:
    """HQPlayer Desktop's Qt settings — the "Allow control from network"
    switch among them — under HQPlayer 5's name on 6 too (read on the Pi,
    2026-12-01, as on Windows' HKCU)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "Signalyst" / "HQPlayer 5 Desktop.conf"


def parse_show(text: str) -> List[Dict[str, str]]:
    """`systemctl show` of several units: one dict a unit."""
    units, current = [], {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                units.append(current)
            current = {}
            continue
        key, _, value = line.partition("=")
        current[key] = value
    if current:
        units.append(current)
    return units


def hqp_user_units() -> List[Dict[str, str]]:
    """This user's service units that run HQPlayer Desktop: Id, the binary,
    whether enabled."""
    names = [line.split()[0] for line in out(run(["systemctl", "--user", "list-unit-files", "--type=service",
                                                   "--no-legend", "--plain"])).splitlines() if line.split()]
    names = [n for n in names if n.endswith(".service") and "@" not in n]
    if not names:
        return []
    shown = parse_show(out(run(["systemctl", "--user", "show", "--property=Id,ExecStart,UnitFileState,ActiveState",
                                *names], timeout=60)))
    found = []
    for unit in shown:
        m = HQP_RUNS.search(unit.get("ExecStart", ""))
        # A transient unit (systemd-run) is gone at its first stop: not one to record
        if m and unit.get("UnitFileState") != "transient":
            found.append({"unit": unit.get("Id", ""), "binary": m.group(1),
                          "enabled": unit.get("UnitFileState", ""), "active": unit.get("ActiveState", "")})
    return found


def hqp_foreign() -> List[str]:
    """An HQPlayer this user's manager does not run: a system service, or
    one of another user's — said, never controlled."""
    said = []
    for line in out(run(["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain",
                         "*hqplayer*", "*hqp*"])).splitlines():
        if line.split():
            said.append(f"the system service {line.split()[0]}")
    # By uid: ps cuts a long user name short, and the person's own HQPlayer
    # would read as another's
    for line in out(run(["ps", "-eo", "uid=,args="])).splitlines():
        uid, _, cmd = line.strip().partition(" ")
        if re.search(r"(^|/)hqplayer[56]desktop(\s|$)", cmd.strip()) and uid.isdigit() and int(uid) != os.getuid():
            name = out(run(["id", "-nu", uid])) or uid
            said.append(f"an HQPlayer of the user {name}")
    return said


def hqp_running_by_hand(units: List[Dict[str, str]]) -> bool:
    """An HQPlayer of this user's runs that no unit of its started (a
    terminal, a desktop session)."""
    pids = out(run(["pgrep", "-u", str(os.getuid()), "-x", "hqplayer6deskto"])).split() + \
        out(run(["pgrep", "-u", str(os.getuid()), "-x", "hqplayer5deskto"])).split()
    if not pids:
        return False
    return not any(u["active"] == "active" for u in units)


def hqp_unit_text(binary: str, cap: Optional[str]) -> str:
    """The unit this command makes: HQPlayer with no display (Qt's offscreen
    platform), its files private to the person, ended alone when it outgrows
    the machine's cap, started again after a failure — a build at Play, not
    at its start, so no loop."""
    memory = f"MemoryMax={cap}\nMemorySwapMax=0\n" if cap else ""
    return ("[Unit]\nDescription=HQPlayer Desktop with no display (made by ./sautium hqplayer)\n\n"
            "[Service]\nEnvironment=QT_QPA_PLATFORM=offscreen\nUMask=0077\n"
            f"ExecStart={binary}\nRestart=on-failure\nTimeoutStopSec=30\n{memory}\n"
            "[Install]\nWantedBy=default.target\n")


def cgroup_memory() -> bool:
    """The kernel's memory controller is on (Raspberry Pi OS starts with it
    off: a MemoryMax= is then without effect)."""
    return "memory" in read_line("/sys/fs/cgroup/cgroup.controllers").split()


def hqp_record_path() -> Path:
    return agent.host_dir(ROOT) / agent.HQP_RECORD


def hqp_held() -> Optional[dict]:
    """The record this command wrote, or None — none, or one not of its
    form (written again by the next run)."""
    if not hqp_record_path().exists():
        return None
    try:
        return agent.hqp_record(ROOT)
    except agent.Refusal:
        return None


def hqp_ask(question: str, args, default: bool = True) -> bool:
    if args.yes or not sys.stdin.isatty():
        return default
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ("y", "yes")


def hqp_leave(*names: str) -> None:
    """Requests for the host agent, left as cmd_update leaves its own: the
    names of empty files in ./run/requests — a folder the node's container
    writes, so each name is made, never opened: one already there, whatever
    a container left under it (a link, a FIFO), is the same request."""
    try:
        fd = os.open(ROOT / "run" / "requests", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        say(f"  The host agent was not asked (its requests folder: {e.strerror}).")
        return
    try:
        for name in names:
            try:
                os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK
                                 | os.O_CLOEXEC, 0o600, dir_fd=fd))
            except FileExistsError:
                pass
    finally:
        os.close(fd)


def cmd_hqplayer(args) -> int:
    refuse_root()
    record_path = hqp_record_path()
    record = hqp_held()
    if args.forget:
        if record is None:
            say("HQPlayer: Sautium knows no unit of it here. Nothing to forget.")
            return 0
        if record.get("made"):
            run(["systemctl", "--user", "disable", "--now", record["unit"]], timeout=120)
            (agent.unit_dir() / record["unit"]).unlink(missing_ok=True)
            run(["systemctl", "--user", "daemon-reload"])
            say(f"HQPlayer: the unit {record['unit']} this command made is stopped and removed.")
        else:
            say(f"HQPlayer: your unit {record['unit']} is yours, untouched; Sautium no longer starts or stops it.")
        record_path.unlink(missing_ok=True)
        state = load_state()
        if state.pop("hqplayer_at_boot", None) is not None:    # asked again by the next run that makes one
            save_state(state)
        hqp_leave("hqplayer")
        return 0
    binary = hqp_binary()
    package = hqp_package()
    if binary is None:
        say("HQPlayer Desktop is not installed on this machine. Install its package (Signalyst's .deb for this")
        say("system, as root), then run ./sautium hqplayer again: Sautium then starts and stops it from the Web UI.")
        return 1
    say(f"HQPlayer: {package or binary}")
    foreign = hqp_foreign()
    for who in foreign:
        say(f"  {who} runs HQPlayer: Sautium does not start or stop it.")
    units = hqp_user_units()
    if args.unit:
        units = [u for u in units if u["unit"] == args.unit]
        if not units:
            raise Stop(f"no unit {args.unit} of yours runs HQPlayer")
    own = [u for u in units if u["unit"] != HQP_UNIT_MADE]
    made = [u for u in units if u["unit"] == HQP_UNIT_MADE]
    ram = (machine_tier.machine_memory_kib() or 0) / 1024 ** 2
    cap = machine_tier.hqplayer_memory(ram)
    if len(own) > 1:
        raise Stop("more than one of your units runs HQPlayer (" + ", ".join(u["unit"] for u in own)
                   + "): name the one Sautium starts and stops with --unit <name>")
    if own:
        chosen = {"unit": own[0]["unit"], "made": False, "binary": own[0]["binary"]}
        say(f"  your unit {chosen['unit']} runs it: Sautium starts and stops that one, and never changes it.")
        if made:
            # Two units of one HQPlayer would start two copies at boot: the
            # one this command made goes, the person's stays
            run(["systemctl", "--user", "disable", "--now", HQP_UNIT_MADE], timeout=120)
            (agent.unit_dir() / HQP_UNIT_MADE).unlink(missing_ok=True)
            run(["systemctl", "--user", "daemon-reload"])
            say(f"  {HQP_UNIT_MADE}, made by an earlier run, is stopped and removed: your unit runs HQPlayer now.")
    elif foreign and not made:
        say("  No unit of yours runs HQPlayer: one of another user's or the system's controls is not Sautium's.")
        return 1
    else:
        if cap is None:
            raise Stop(f"this machine has {ram:.1f} GiB of memory: HQPlayer Desktop beside a node needs 8 GB at "
                       "least, and no unit is made for it here")
        if not made and hqp_running_by_hand(units):
            raise Stop("HQPlayer runs here started by hand: close it first (its licence lets one copy run at a "
                       "time), then run ./sautium hqplayer again")
        wanted = hqp_unit_text(binary, cap)
        path = agent.unit_dir() / HQP_UNIT_MADE
        if (agent._read_bounded(path, 64 * 1024) if path.exists() else None) != wanted.encode():
            path.parent.mkdir(parents=True, exist_ok=True)
            agent._write_private(path, wanted.encode(), 0o644)
            run(["systemctl", "--user", "daemon-reload"])
            say(f"  the unit {HQP_UNIT_MADE} made: HQPlayer with no display, at most {cap} of memory.")
        chosen = {"unit": HQP_UNIT_MADE, "made": True, "binary": binary}
        state = load_state()
        if args.at_boot is not None or "hqplayer_at_boot" not in state:
            at_boot = args.at_boot if args.at_boot is not None else hqp_ask(
                "Start HQPlayer when this computer starts?", args, default=True)
            state["hqplayer_at_boot"] = at_boot
            save_state(state)
            run(["systemctl", "--user", "enable" if at_boot else "disable", HQP_UNIT_MADE])
        run(["systemctl", "--user", "start", HQP_UNIT_MADE], timeout=120)
        if cap and not cgroup_memory() and os.path.isfile("/boot/firmware/cmdline.txt"):
            # Raspberry Pi OS starts with the kernel's memory controller off;
            # elsewhere its absence is the system's own choice, not ours to undo
            block("HQPlayer's memory cap (recommended)",
                  "This kernel starts with its memory controller off, which leaves HQPlayer's cap without\n"
                  "effect: a filter too heavy for the machine could then take the node's memory too.",
                  ["grep -q cgroup_enable=memory /boot/firmware/cmdline.txt || "
                   "sudo sed -i '1 s/$/ cgroup_enable=memory/' /boot/firmware/cmdline.txt", "sudo reboot"],
                  ["sudo sed -i '1 s/ cgroup_enable=memory//' /boot/firmware/cmdline.txt", "sudo reboot"])
    folder = hqplayer_folder() or str(Path.home() / ".hqplayer")
    record_new = {**chosen, "folder": folder, "conf": str(hqp_conf())}
    if record != record_new:
        agent._write_private(record_path, json.dumps(record_new, indent=1).encode())
    env = agent.read_env(ROOT / ".env")
    changed = []
    if hqplayer_folder() and "HQPLAYER_DATA_DIR" not in env:
        changed = write_env({"HQPLAYER_DATA_DIR": folder})
    if changed and node_running():
        say("  HQPlayer's folder named for the node (HQPLAYER_DATA_DIR): the node starts again to read it.")
        start()
    if not lingering():
        say(f"  Without lingering ({STEPS_COMMAND} prints its root line) HQPlayer stops when you sign out.")
    if not agent_installed():
        say("  The host agent is not installed: run ./sautium first, then the Web UI starts and stops HQPlayer.")
        return 0
    names = ["hqplayer"]
    settings = agent.hqp_settings(record_new) if (Path(folder) / "settings.xml").exists() else {}
    if settings.get("log") == "off" and hqp_ask(
            "Turn HQPlayer's log on? Sautium reads it to say why a track did not play "
            "(HQPlayer restarts to take it)", args, default=True):
        names.append("hqplayer-set.log.on")
    hqp_leave(*names)
    say("  Done: the Web UI's HQPlayer screen starts, stops and restarts it, and sets its output device.")
    say("  HQPlayer's licence is registered in its own window (docs/HQPLAYER_INTEGRATION.md).")
    return 0


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="./sautium", description="Sautium on this machine.")
    sub = parser.add_subparsers(dest="command")

    def setup_flags(p):
        p.add_argument("--music", metavar="FOLDER", help="a folder of music this node may read")
        p.add_argument("--preset", choices=("nano", "full"), help="how much this machine does (default: read off the machine)")
        p.add_argument("--assistant", choices=("none", "claude", "codex"),
                       help="what the image carries for the assistant: claude or codex carries both agents' "
                            "CLIs (the Web UI picks which answers), none neither")
        p.add_argument("--yes", action="store_true", help="never stop at a root step: print it and go on")
        p.add_argument("--steps", action="store_true", help="print the root steps left out at an earlier run too")
    setup_flags(parser)
    setup_flags(sub.add_parser("setup", help="set the node up (the default); the host agent, once installed, updates it"))
    sub.add_parser("status", help="what is installed, what runs")
    roots = sub.add_parser("roots", help="the folders this node may read music from")
    roots.add_argument("--forget", metavar="FOLDER", help="stop reading a folder: the folder itself is untouched")
    sub.add_parser("pair", help="a code and its QR for another device")
    identity = sub.add_parser("identity", help="this node's identity as a file, to bring it to another machine")
    action = identity.add_subparsers(dest="action", required=True)
    export = action.add_parser("export", help="write this node's identity to a file")
    export.add_argument("--no-passphrase", action="store_true", help="the file unlocked: whoever holds it is this node")
    export.add_argument("--out", metavar="FILE", help="the file to write (default: one in your home folder)")
    action.add_parser("import", help="make this node the identity a file holds").add_argument("file", metavar="FILE")
    hqp = sub.add_parser("hqplayer", help="let the Web UI start and stop HQPlayer Desktop on this machine")
    hqp.add_argument("--unit", metavar="NAME", help="the unit of yours that runs HQPlayer, where you have several")
    boot = hqp.add_mutually_exclusive_group()
    boot.add_argument("--at-boot", dest="at_boot", action="store_true", default=None,
                      help="start HQPlayer when this computer starts (asked once otherwise)")
    boot.add_argument("--no-at-boot", dest="at_boot", action="store_false")
    hqp.add_argument("--forget", action="store_true",
                     help="Sautium no longer starts or stops HQPlayer (a unit it made is removed; yours is untouched)")
    hqp.add_argument("--yes", action="store_true", help="take every question's default")
    sub.add_parser("power", help="let the Web UI restart and turn off this machine, and stop Sautium "
                                 "(prints the root steps)")
    sub.add_parser("update", help="move to the newest signed release")
    remove = sub.add_parser("remove", help="take Sautium off this machine")
    remove.add_argument("--data", action="store_true", help="the database, the identity and the backups too")
    args = parser.parse_args(argv)
    if sys.stdin is None:                      # closed by the caller (`<&-`): nobody at the terminal
        sys.stdin = open(os.devnull)
    command = {None: cmd_setup, "setup": cmd_setup, "status": cmd_status, "roots": cmd_roots,
               "pair": cmd_pair, "identity": cmd_identity, "update": cmd_update,
               "remove": cmd_remove, "hqplayer": cmd_hqplayer, "power": cmd_power}[args.command]
    try:
        return command(args)
    except Stop as e:
        say()
        say(f"./sautium: {e}")
        return 1
    except KeyboardInterrupt:
        say()
        say("./sautium: stopped. Run it again to go on where it left off.")
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
