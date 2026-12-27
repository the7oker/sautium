"""How much machine this is, read from the machine alone — the one rule the
backend's hardware profile, the launcher's wizard and the console setup all
apply (standard library only: the setup runs before anything is installed).

Two readings. `auto_tier`: the tier a running node gives itself from its
accelerator and memory (full / standard / lite; docs/design/HARDWARE-TIERS.md).
`birth_preset`: what a node should be BORN with on a machine too small to
carry the full one — the console setup's choice, written once
(SAUTIUM_BIRTH_PRESET, backend/db_migrate.py); every switch it presets is the
owner's to change afterwards. `launcher_preset`: the same for a launcher.

And what of the machine this PROCESS may use — `usable_cores`,
`memory_limit_kib`: a container's quota, a slice's limit or a narrowed
affinity (a core kept for an audio daemon beside the node) is the size
every pool and every tier is cut to; `os.cpu_count()` is the machine's and
is read only through `machine_cores`, by the lines that describe the machine.

Every tier figure is in GiB, the unit the box and the spec sheet use.
"""

import ipaddress
import math
import os
import re
from typing import Dict, List, Optional, Tuple

TIERS = ("full", "standard", "lite")

# Under this much memory a machine is born Nano: lite's models resident, the
# database and the identity's 2 GiB proof do not fit beside one another. Nor
# is it offered an offline database of tens of GB (dump_common.obstacle, with
# CARD_MEDIA), whatever it was born and whatever models it runs. The line of
# an 8 GB machine: Linux reads what its firmware and graphics left of the
# memory fitted (installed_memory_gib), and no machine has 7 GB. 7.5 until
# 2026-12-27; at 7.42 the full node analysed 114 tracks beside a playing
# Jellyfin with 2.8 GB never used (LINUX-FIRST-RUN), under that none was tried
NANO_BELOW_RAM_GIB = 7.0
# Docker's data root must hold the full image (5.5 GB), the models (4 GB) and
# a database that grows: less free than this, and the node is born small
NANO_BELOW_FREE_GB = 25
# Where a release names no image a machine can pull, the node's image is
# built on the machine that runs it (the console setup, the host agent's
# update), and its Python is compiled there. The floor was set when that
# took 1.6 GB in one process at its link (2026-11-26); since 2026-11-30 the build takes
# about 1 GB at its peak, and the floor waits for a small board's own
# measurement. Under this much memory (MemTotal, below a
# board's nominal size: a 2 GB board reads ~1.8, a 3 GB machine ~2.8) the
# build is refused before it starts
IMAGE_BUILD_RAM_GIB = 2.5


def image_build_refusal(ram_kib: Optional[int]) -> Optional[str]:
    """Why a machine of `ram_kib` cannot build the node's image; None where
    it can, or where its memory could not be read (the build then answers
    for itself)."""
    if ram_kib is None or ram_kib >= IMAGE_BUILD_RAM_GIB * 1024 ** 2:
        return None
    return (f"this machine has {ram_kib / 1024 ** 2:.1f} GB of memory, and building Sautium's image needs "
            f"{IMAGE_BUILD_RAM_GIB} GB (compiling its Python takes about 1 GB at once, beside everything "
            "else the machine runs)")


def auto_tier(device: str, accel_gb: float, ram_gb: float) -> str:
    """Total accelerator memory, not free: a tier describes the machine, not
    the moment. A machine with under 12 GiB of system RAM is demoted one
    tier: on CUDA the whole-track audio buffers live in system RAM."""
    if device == "cuda":
        tier = "full" if accel_gb >= 7.5 else "standard" if accel_gb >= 5.5 else "lite"
    elif device == "mps":
        tier = "full" if accel_gb >= 23 else "standard" if accel_gb >= 15 else "lite"
    else:
        tier = "lite"
    if ram_gb < 12 and tier != "lite":
        tier = TIERS[TIERS.index(tier) + 1]
    return tier


# What Docker's data root, or a swap, sits on — and how a person would name it
MEDIA = {"sd_card": "a microSD card", "emmc": "eMMC", "nvme": "an NVMe SSD", "ssd": "an SSD",
         "hard_disk": "a hard disk", "usb_stick": "a USB stick", "usb_disk": "a USB disk",
         "unknown": "a disk"}
# Media a database wears out and waits on: a node whose data lives there is born Nano
CARD_MEDIA = ("sd_card", "usb_stick")


def _flag(value) -> bool:
    """lsblk's boolean, as its JSON gives it across versions (true, "1", 1)."""
    return value in (True, "1", 1)


def storage_medium(chain: List[dict], sysfs: str = "/sys/block") -> str:
    """The medium under a block device, one of MEDIA's keys. `chain` is
    lsblk's own tree walked from the whole disk down to the device (its
    NAME, RM, TRAN, ROTA columns): the disk says what it is, whatever sits
    on it. A card and eMMC are both `mmcblk*`; the kernel says which in
    <sysfs>/<disk>/device/type. Hot-pluggable decides nothing — an NVMe in a
    USB case is, and is no card. A bridge that reports a stick as fixed, or
    an SSD as removable, is read wrong: the caller says what was read."""
    if not chain:
        return "unknown"
    disk = chain[0]
    name, tran = str(disk.get("name") or ""), disk.get("tran")
    if name.startswith("mmcblk"):
        # Unreadable, it is taken for the card it most often is
        return "emmc" if _read(os.path.join(sysfs, name, "device", "type")) == "MMC" else "sd_card"
    if name.startswith("nvme") or tran == "nvme":
        return "nvme"
    if tran == "usb":
        return "usb_stick" if _flag(disk.get("rm")) else "usb_disk"
    if tran in ("sata", "ata"):
        return "hard_disk" if _flag(disk.get("rota")) else "ssd"
    return "unknown"


def medium_of(path: str, sysfs: str = "/sys") -> str:
    """The medium the file system holding `path` lies on (storage_medium),
    read from the kernel's own tree alone: what a node reads in its container,
    where lsblk and the devices' nodes are not. A partition names its disk, a
    mapped device (LVM, LUKS) the one under it. "unknown" where the kernel
    names no block device: another system, a virtual file system, btrfs."""
    if not hasattr(os, "major"):        # Windows
        return "unknown"
    try:
        device = os.stat(path).st_dev
        node = os.path.realpath(os.path.join(sysfs, "dev", "block", f"{os.major(device)}:{os.minor(device)}"))
        while os.path.isdir(slaves := os.path.join(node, "slaves")) and (under := sorted(os.listdir(slaves))):
            node = os.path.realpath(os.path.join(slaves, under[0]))
    except OSError:
        return "unknown"
    if os.path.exists(os.path.join(node, "partition")):
        node = os.path.dirname(node)
    if not os.path.isdir(os.path.join(node, "queue")):
        return "unknown"
    tran = next((t for t, mark in (("usb", "/usb"), ("sata", "/ata")) if mark in node), None)
    disk = {"name": os.path.basename(node), "tran": tran, "rm": _read(os.path.join(node, "removable")),
            "rota": _read(os.path.join(node, "queue", "rotational"))}
    return storage_medium([disk], os.path.join(sysfs, "block"))


def birth_preset(ram_gib: float, data_root_medium: str,
                 data_root_free_gb: Optional[float]) -> Tuple[Optional[str], str]:
    """(the preset — "nano" or None for the full node —, why in a few words)
    for a machine with `ram_gib` of memory whose Docker data root is on that
    medium (storage_medium), with that much free on it."""
    if ram_gib < NANO_BELOW_RAM_GIB:
        return "nano", "under 8 GB of memory"
    if data_root_medium in CARD_MEDIA:
        return "nano", f"Docker's data is on {MEDIA[data_root_medium]}"
    if data_root_free_gb is not None and data_root_free_gb < NANO_BELOW_FREE_GB:
        return "nano", f"under {NANO_BELOW_FREE_GB} GB free for Docker's data"
    return None, "enough memory and disk for the full node"


def launcher_preset(installed_gib: Optional[float]) -> Optional[str]:
    """The preset a launcher's node is born with on a machine with that much
    memory fitted (installed_memory_gib; the wizard asks once; CRASH-BGE-1,
    the owner's word of 2026-12-22): its AI models off where they do not fit
    — the memory's floor above, and nothing else of Nano, whose streaming
    library is what a new launcher opens on. None for enough, or unread."""
    return "models_off" if installed_gib is not None and installed_gib < NANO_BELOW_RAM_GIB else None


CGROUP_ROOT = "/sys/fs/cgroup"
CGROUP_MEMBERSHIP = "/proc/self/cgroup"
# cgroup v1 writes "no limit" as the largest page-aligned 64-bit figure
_NO_LIMIT = 1 << 60


def _cgroup_dirs(controller: str, root: Optional[str], membership: Optional[str]) -> List[Tuple[str, int]]:
    """The process's control group for `controller` and every group above it,
    nearest first, each as (directory, hierarchy version). The group is the
    process's own, not the mount's top: a launcher under a systemd slice is
    read as rightly as a container, whose own group IS the top of what it
    sees (a private cgroup namespace, or v1's bind of the group over the
    mount) — there the named path does not exist and the top alone is read."""
    root = root or CGROUP_ROOT
    try:
        with open(membership or CGROUP_MEMBERSHIP) as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    unified = legacy = None
    for line in lines:
        hierarchy, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        if hierarchy == "0" and not controllers:
            unified = path
        elif controller in controllers.split(","):
            legacy = path
    if legacy is not None:
        top, path, version = os.path.join(root, controller), legacy, 1
    elif unified is not None:
        top, path, version = root, unified, 2
    else:
        return []
    parts = [part for part in path.split("/") if part]
    if ".." in parts:           # a group outside this namespace's root
        parts = []
    dirs = [os.path.join(top, *parts[:depth]) for depth in range(len(parts), 0, -1)] + [top]
    return [(d, version) for d in dirs if os.path.isdir(d)]


def _read(path: str) -> Optional[str]:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _cpu_quota(directory: str, version: int) -> Optional[float]:
    """The CPUs' worth of time a group's CFS quota allows, None where it sets none."""
    try:
        if version == 2:
            quota, period = (_read(os.path.join(directory, "cpu.max")) or "max").split()
            if quota == "max":
                return None
        else:
            quota = _read(os.path.join(directory, "cpu.cfs_quota_us")) or "-1"
            period = _read(os.path.join(directory, "cpu.cfs_period_us")) or "0"
        quota, period = int(quota), int(period)
    except ValueError:
        return None
    return quota / period if quota > 0 and period > 0 else None


def machine_cores() -> int:
    """The machine's logical CPUs — for a line that describes the machine.
    What a process may run on is `usable_cores`."""
    return os.cpu_count() or 1


# The process's CPUs as they were before any of its threads entered the
# background's share (remember_process_cpus): a CLI's analysis puts its main
# thread there, and the process's affinity reads as the main thread's
_process_cpus: Optional[List[int]] = None


def remember_process_cpus() -> None:
    """Called before a thread enters the share (hardware_profile.into_the_share):
    the process's CPUs, read while no thread of it is narrowed."""
    global _process_cpus
    if _process_cpus is None:
        _process_cpus = sorted(os.sched_getaffinity(os.getpid()))


def process_cpus() -> List[int]:
    """The CPUs this process may use by its affinity (Linux): as remembered
    before its first thread entered the share, else read now."""
    return _process_cpus if _process_cpus is not None else sorted(os.sched_getaffinity(os.getpid()))


def usable_cores(root: Optional[str] = None, membership: Optional[str] = None) -> int:
    """The CPUs this process may use: its affinity where the platform has
    one, cut to the CFS quota of its control group or of any group above it;
    never under 1. Read when asked — a caller sizes a pool once at its start.
    The affinity is the process's (process_cpus), never a thread's own share
    (background_cpus)."""
    try:
        cores = len(process_cpus())
    except AttributeError:      # macOS, Windows: no affinity to read
        cores = machine_cores()
    for directory, version in _cgroup_dirs("cpu", root, membership):
        quota = _cpu_quota(directory, version)
        if quota is not None:
            cores = min(cores, math.ceil(quota))
    return max(1, cores)


def background_cpus(root: Optional[str] = None, membership: Optional[str] = None,
                    weak_supply: bool = False) -> Optional[List[int]]:
    """The CPUs a node's background model work may run on (QUIET-PI-1): half
    of what the process may use (`usable_cores`: the affinity cut to the CFS
    quota — `docker update --cpus 2` on four CPUs leaves one), at least one,
    the last of its affinity's; on a weak power supply the last one alone
    (B-302 (a): a board that dips under load draws less with one core
    busy). None where the platform has no thread affinity (macOS, Windows:
    B-294)."""
    if not hasattr(os, "sched_setaffinity"):
        return None
    cpus = process_cpus()
    return cpus[-1:] if weak_supply else cpus[-max(1, usable_cores(root, membership) // 2):]


def cgroup_memory_limit(root: Optional[str] = None,
                        membership: Optional[str] = None) -> Optional[Tuple[int, str, int]]:
    """(bytes, the directory of the group that sets it, the hierarchy's
    version) for the smallest memory limit on the process's control group or
    one above it; None where none is set."""
    found = None
    for directory, version in _cgroup_dirs("memory", root, membership):
        text = _read(os.path.join(directory, "memory.max" if version == 2 else "memory.limit_in_bytes"))
        if text is None or text == "max":
            continue
        try:
            limit = int(text)
        except ValueError:
            continue
        if limit < _NO_LIMIT and (found is None or limit < found[0]):
            found = (limit, directory, version)
    return found


def machine_memory_kib() -> Optional[int]:
    """The machine's total memory, None where no reading works."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    try:                        # macOS
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 1024
    except (ValueError, OSError, AttributeError):
        pass
    try:                        # Windows
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = _MemStatus()
        status.dwLength = ctypes.sizeof(_MemStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullTotalPhys // 1024
    except (AttributeError, OSError):
        pass
    return None


def installed_memory_gib() -> Optional[float]:
    """The memory fitted in this machine — what a question of its size asks,
    never whether something fits now. Windows' total is what it may use: an
    8 GB laptop whose firmware and graphics keep a part reads 7.4 there, some
    5.9. Where Windows cannot tell (some virtual machines), and elsewhere, it
    is the machine's total, which on a Mac is the fitted memory; None where
    neither can be read."""
    import ctypes
    if hasattr(ctypes, "windll"):
        fitted = ctypes.c_ulonglong()
        if ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(fitted)):
            return fitted.value / 1024 ** 2
    kib = machine_memory_kib()
    return kib / 1024 ** 2 if kib is not None else None


def take_commit(size: int) -> None:
    """`size` bytes of Windows' commit limit had and given back at once, not
    one of them touched; OSError (1455) where they are not to be had. The
    limit is the memory and the page file together, less what every program
    was promised, used or not: it can be gone with memory free. Asked, not
    read (GlobalMemoryStatusEx has a figure): a page file Windows manages may
    grow for an asking, and a job's own limit is not in the figure. Nothing
    elsewhere: Linux and macOS promise more than they have."""
    import ctypes
    if not hasattr(ctypes, "windll"):
        return
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    kernel32.VirtualAlloc.restype = ctypes.c_void_p
    kernel32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    # MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE; MEM_RELEASE
    taken = kernel32.VirtualAlloc(None, size, 0x3000, 0x04)
    if not taken:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32.VirtualFree(taken, 0, 0x8000)


def memory_limit_kib(root: Optional[str] = None, membership: Optional[str] = None) -> Optional[int]:
    """The most memory this process may ever have: the smallest limit of its
    control groups where one is set (a capped container is a machine of that
    size), else the machine's total; None where neither can be read. What a
    tier and "this node can never run that" are decided from — the memory
    available is one moment's reading."""
    total = machine_memory_kib()
    limit = cgroup_memory_limit(root, membership)
    if limit is None:
        return total
    return limit[0] // 1024 if total is None else min(total, limit[0] // 1024)


_CONTAINER_BRIDGE = re.compile(
    r"(docker\d*|docker_gwbridge|br-[0-9a-f]{12}|veth\w*|virbr\d+|lxcbr\d+|lxdbr\d+|incusbr\d+"
    r"|cni[\w-]*|podman\d*|vethernet \((wsl.*|default switch)\))$", re.I)


def container_bridge(interface: str) -> bool:
    """Whether a network interface is a container or VM runtime's own
    (Docker's bridge, a compose network's, a pair's end, LXD's, WSL's and
    Hyper-V's default switch on Windows — never a switch a person bridged to
    their network): its address is this machine's and no
    door from another device."""
    return _CONTAINER_BRIDGE.match(interface) is not None


_HOME_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def home_address(address: str) -> bool:
    """Whether an IPv4 address is one a home network gives out (RFC 1918).
    Not `is_private`: that also says yes to documentation and benchmark
    ranges, and to the shared space a carrier or a tailnet uses."""
    try:
        addr = ipaddress.ip_address(address)
    except ValueError:
        return False
    return isinstance(addr, ipaddress.IPv4Address) and any(addr in net for net in _HOME_NETWORKS)


# PostgreSQL's memory lines in a Docker node's .env, the keys every compose
# file reads with a default beside each. The console setup and the host
# agent's update own them at every size: written where the board differs
# from what the defaults were sized for, removed where the defaults fit — a
# board that grows must not keep a small board's lines.
#
# PG_SHM_SIZE is the database container's /dev/shm, where PostgreSQL keeps
# dynamic shared memory: a parallel index build of pgvector's takes its whole
# graph there at the build's start, maintenance_work_mem of it, and is
# refused at once where it does not fit (a 2 GB build in a 1 GB /dev/shm,
# MASTER-PI E0). A row's size holds its `restore` beside what queries take:
# the settings a restore gives pg_restore's own session for the dump's index
# builds (node_backup.restore_database; maintenance_work_mem, parallel
# maintenance workers) — the restore's longest step, 26 min at the server's
# 512 MB and 11 min at 2 GB with three workers on a 16 GB Pi 5 for 512 000
# segments. The session's, never the server's: every autovacuum worker may
# take the server's maintenance_work_mem, at any hour.
#
# A row's last value is how long a restore may take on it, in minutes per GB
# of the backup file: the bound a person reads before its first byte. Set from
# the one whole restore measured, the master's 3.56 GB backup in 12 minutes on
# a 16 GB Pi 5 at the ≥ 12 row's settings (MASTER-PI §23.6: 3.4 a GB), with
# half again for the margin; a smaller row builds its indexes at less memory
# (2.4 times slower at 512 MB on that Pi, E0) and on a smaller board.
PG_KEYS = ("PG_SHARED_BUFFERS", "PG_EFFECTIVE_CACHE_SIZE", "PG_MAINTENANCE_WORK_MEM",
           "PG_MAX_WAL_SIZE", "PG_WORK_MEM", "PG_SHM_SIZE")
_PG_BY_RAM = (   # (at least this many GiB, a value per key of PG_KEYS — None: the file's default —, restore, its minutes a GB)
    (12, (None, None, None, None, None, "3gb"), ("2GB", 3), 5),
    (6, ("512MB", "3GB", "256MB", "2GB", None, None), ("768MB", 2), 12),
    (3, ("256MB", "1GB", "128MB", "1GB", None, None), ("384MB", 2), 16),
    (0, ("128MB", "512MB", "64MB", "512MB", "4MB", None), None, 25),
)


# HQPlayer Desktop beside a node, as a user unit `./sautium hqplayer` makes:
# its memory cap, so that a filter too heavy for the machine ends HQPlayer
# alone and never the node (a fixed rate across rate families built past
# 15 GiB on a 16 GB Pi, PI-HQP-1 E1). 10G on 16 GB is MASTER-PI's interim
# value (its E1 sets the lasting one); 4G on 8 GB is not measured; under that
# HQPlayer Desktop beside a node is not offered a unit (HQP-SERVICE-1 Q5).
_HQP_BY_RAM = ((12, "10G"), (6, "4G"))


def hqplayer_memory(ram_gib: float) -> Optional[str]:
    """HQPlayer's MemoryMax= on a board of `ram_gib`, or None where the
    setup offers it no unit."""
    return next((cap for floor, cap in _HQP_BY_RAM if ram_gib >= floor), None)


def _pg_row(ram_gib: float) -> tuple:
    return next(row for row in _PG_BY_RAM if ram_gib >= row[0])


def pg_settings(ram_gib: float) -> Dict[str, Optional[str]]:
    """Every key of PG_KEYS for a board of `ram_gib`: its value, or None
    where the compose file's own default fits and the key has no line in
    .env."""
    return dict(zip(PG_KEYS, _pg_row(ram_gib)[1]))


def restore_build(ram_gib: float) -> Optional[Tuple[str, int]]:
    """(maintenance_work_mem, parallel maintenance workers) for the session
    that builds a restored dump's indexes on a machine of `ram_gib`; None
    where the server's own settings are the most the machine carries."""
    return _pg_row(ram_gib)[2]


def restore_minutes(ram_gib: float, file_bytes: int, refused: bool = False) -> int:
    """Up to how many minutes a restore of a backup file of `file_bytes` may
    take on a machine of `ram_gib`, rounded up to five. `refused`: the
    server took no index build of the row's size (node_backup._server_takes:
    a /dev/shm smaller than it) — the builds run at the server's own
    settings, and the row below's minutes are said."""
    row = _PG_BY_RAM.index(_pg_row(ram_gib))
    if refused:
        row = min(row + 1, len(_PG_BY_RAM) - 1)
    minutes = _PG_BY_RAM[row][3] * file_bytes / 1e9
    return max(5, 5 * math.ceil(minutes / 5))
