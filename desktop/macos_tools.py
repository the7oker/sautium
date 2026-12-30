"""Sautium's own ffmpeg, ffprobe and git on a Mac, so that no Mac needs
Homebrew (B-510): one archive per architecture, built from upstream's
sources by scripts/macos-tools/build.sh, published as the GitHub release
`macos-tools-<N>` and pinned in desktop/downloads.ARTIFACTS.

It goes into the data root's `tools` folder, beside the tree and not in it:
the bootstrap needs git before there is a tree (its first clone runs it),
and a reinstall replaces the tree. The folder is put in place whole, by a
rename, and holds the digest of the archive it came from (`.pinned`): a
release that moves the pin brings the new tools at the launcher's next
start.

fpcalc is not in it — the content address takes Chromaprint's own build, as
Windows does (desktop/db_init._MEDIA_TOOLS).

The bootstrap, which is stdlib-only, runs `python -m desktop.macos_tools
<data root>` from the bundle's payload before its first clone.
"""

import logging
import os
import platform
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

from desktop.config_manager import flush_tree
from desktop.downloads import ARTIFACTS, fetch

logger = logging.getLogger(__name__)

FOLDER = "tools"
STAMP = ".pinned"


def artifact() -> str:
    """The interpreter's architecture: under Rosetta it is x86_64, and so
    are the programs it starts."""
    return "macos-tools-" + ("arm64" if platform.machine() == "arm64" else "x86_64")


def folder(root: Path) -> Path:
    return Path(root) / FOLDER


def path_dirs(root: Path) -> List[str]:
    """What goes ahead of everything else on PATH, whether installed yet or
    not: a folder that appears later is found from then on."""
    tools = folder(root)
    return [str(tools / "bin"), str(tools / "git" / "bin")]


def git(root: Path) -> Path:
    return folder(root) / "git" / "bin" / "git"


def current(root: Path) -> bool:
    stamp = folder(root) / STAMP
    return stamp.is_file() and stamp.read_text(encoding="ascii").strip() == ARTIFACTS[artifact()].sha256


def install(root: Path, progress: Optional[Callable[[int, int], None]] = None) -> None:
    """The pinned archive, checked before it is opened (downloads.fetch),
    unpacked beside the folder and renamed into its place. Raises on any
    failure, leaving the folder that was there."""
    root = Path(root)
    name = artifact()
    # What an install killed half-way left: an unpacked archive, or the
    # folder it was replacing (the stamp names what a folder in place is)
    for left in root.glob(".tools-*"):
        shutil.rmtree(left, ignore_errors=True)
    archive = root / f"_{name}.tar.xz"
    unpacked = Path(tempfile.mkdtemp(prefix=".tools-new-", dir=root))
    old = Path(tempfile.mkdtemp(prefix=".tools-old-", dir=root))
    try:
        fetch(name, archive, progress)
        with tarfile.open(archive) as tar:
            # Nothing outside the folder, no device, no absolute link
            tar.extractall(unpacked, filter="data")
        flush_tree(unpacked)
        (unpacked / STAMP).write_text(ARTIFACTS[name].sha256, encoding="ascii")
        target = folder(root)
        if target.exists():
            os.replace(target, old / FOLDER)
        try:
            os.replace(unpacked, target)
        except OSError:
            if (old / FOLDER).exists():
                os.replace(old / FOLDER, target)
            raise
        logger.info("Sautium's macOS tools installed (%s)", ARTIFACTS[name].url)
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(unpacked, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)


def ensure(root: Path, progress_cb: Optional[Callable[[str], None]] = None) -> bool:
    """Whether ffmpeg is there: the pinned tools, installed if they are not.
    A failure is said and logged, the tools already there (an earlier pin's)
    stay and run, and the next start tries again."""
    if current(root):
        return True
    if progress_cb:
        progress_cb("Downloading ffmpeg and git…")
    try:
        install(root)
    except Exception as e:
        logger.error("Sautium's macOS tools could not be installed: %s", e)
        if progress_cb:
            progress_cb(f"ffmpeg and git download failed: {e}")
        return (folder(root) / "bin" / "ffmpeg").is_file()
    return True


if __name__ == "__main__":
    install(Path(sys.argv[1]))
