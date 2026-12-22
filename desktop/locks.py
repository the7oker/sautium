"""What a launcher's backend runtime installs, read from the lock this release
carries for the platform (backend/locks/<variant>.json, made at release time
by desktop/lock_split.py): every package at one version, its wheel's address,
SHA-256 and sizes, and its partition — `core`, what the node runs on (laid
in by the launcher before the backend's first start), or `ml`, the model
stack (laid in by the backend in the background, backend/ml_stack.py). No
resolver runs on a user's machine: what was resolved and checked at release
time is what installs.

Standard library only: the launcher reads it before the backend's runtime
has a package, and the backend reads it too.
"""

import hashlib
import json
import platform
import re
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional

LOCKS_DIR = Path(__file__).resolve().parent.parent / "backend" / "locks"

# The two Windows variants share their core byte for byte and differ in the
# model stack's PyTorch build alone (CUDA 12.6, or the processor's). An Intel
# Mac's model stack is empty: PyTorch publishes no macOS x86_64 wheel past
# 2.2.2 (backend/requirements-ml.txt).
VARIANTS = ("win-amd64-cu126", "win-amd64-cpu", "macos-arm64", "macos-x86_64")


# What the models a tier pre-warms download once the stack runs: the pinned
# files' sizes on the Hub (model_cache.HUB_FILES, translation.CT2_FILES; read
# 2026-12-18, FIRST-RUN-1 § 1.1), by model — the tier's set is
# hardware_profile's pre-warm list (tests/test_locks.py holds the two alike).
MODEL_BYTES = {"clap": 620_000_000, "text": 2_290_000_000, "translate": 3_000_000_000}
PREWARM_MODELS = {"full": ("clap", "text", "translate"), "standard": ("clap", "text"), "lite": ()}


def prewarm_bytes(tier: str) -> int:
    return sum(MODEL_BYTES[m] for m in PREWARM_MODELS[tier])


def stage2_bytes(variant: Optional[str], tier: str) -> int:
    """What the model stack downloads on a machine of `variant` and `tier`:
    its wheels and the tier's pre-warm set (0 where no stack exists)."""
    if variant is None:
        return 0
    return sum(e.size for e in entries(load(variant), "ml")) + prewarm_bytes(tier)


def stage2_disk_bytes(variant: Optional[str], tier: str) -> int:
    """What stage 2 writes on a fresh machine's disk: what it downloads, and
    the wheels unpacked beside it."""
    if variant is None:
        return 0
    return stage2_bytes(variant, tier) + sum(e.unpacked for e in entries(load(variant), "ml"))


class Entry(NamedTuple):
    name: str
    version: str
    partition: str          # core | ml
    filename: str
    url: str
    sha256: str
    size: int               # the wheel's bytes
    unpacked: int           # its files' bytes once laid in
    top_level: tuple        # what it puts at the top of a site-packages (*.dist-info aside)
    pth: tuple              # the .pth files among them


def canon(name: str) -> str:
    """A package's name as pip compares it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def load(variant: str) -> dict:
    return json.loads((LOCKS_DIR / f"{variant}.json").read_text(encoding="utf-8"))


def entries(lock: dict, partition: str) -> List[Entry]:
    return [Entry(p["name"], p["version"], p["partition"], p["filename"], p["url"], p["sha256"],
                  p["size"], p["unpacked"], tuple(p["top_level"]), tuple(p["pth"]))
            for p in lock["packages"] if p["partition"] == partition]


def partition_hash(items: List[Entry]) -> str:
    """What a partition is, as one value: its wheels by name, version and
    digest — the install record of the core, the folder name of a model stack."""
    lines = sorted(f"{e.name}=={e.version} {e.sha256}" for e in items)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def stack_name(items: List[Entry]) -> str:
    """The folder a model stack of these entries is laid into (ml/<name>/)."""
    return partition_hash(items)[:12]


def core_variant() -> Optional[str]:
    """The lock whose core this machine's backend runtime takes; None where a
    launcher has none (Linux runs the node's image)."""
    if sys.platform == "win32":
        return "win-amd64-cpu"
    if sys.platform == "darwin":
        return "macos-arm64" if platform.machine() == "arm64" else "macos-x86_64"
    return None


def ml_variant(cuda: bool) -> Optional[str]:
    """The lock whose model stack this machine takes: on Windows the CUDA
    build where `cuda` (an NVIDIA GPU seen, its driver not refused by the
    ready check), else the processor's; None where no stack exists for it."""
    if sys.platform == "win32":
        return "win-amd64-cu126" if cuda else "win-amd64-cpu"
    variant = core_variant()
    if variant is None or not entries(load(variant), "ml"):
        return None
    return variant


def stack_partitions() -> dict:
    """The model stacks this release resolved for this machine, by folder
    name: {name: {package: version}} — on Windows the CUDA build's and the
    processor's, which share all but PyTorch's three. A stack runs only on
    the core it was resolved with (FIRST-RUN-1 P5): a folder or a copy in
    site-packages that is none of these is not run."""
    out = {}
    for variant in {ml_variant(cuda=True), ml_variant(cuda=False)} - {None}:
        items = entries(load(variant), "ml")
        out[stack_name(items)] = {canon(e.name): e.version for e in items}
    return out
