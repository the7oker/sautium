"""Folders a disk, a system or a NAS keeps for itself, met wherever a disk's
root is a music folder: its bin, its repair's finds, its snapshots, its index.
What lies in one is no music of the library: the walk does not go in, a page
says nothing of it, and nothing is said of one the system closes to the node.

Told by the whole name of a folder, in any case: a person's own `[[trash]]`,
`Recycle` or `Recycler` (an album) is his. Windows XP's bin bears that last
name, so there the accounts' folders inside it are told, by their SID.

No import beyond the standard library: the setup reads it on the host
(scripts/setup.py)."""

import re

_NAMES = frozenset(name.casefold() for name in (
    "lost+found",                                                   # ext, HFS+: fsck's finds
    "System Volume Information", "$RECYCLE.BIN",                    # Windows
    ".Trash", ".Trashes", ".Spotlight-V100", ".fseventsd",
    ".DocumentRevisions-V100", ".TemporaryItems",                   # macOS; .Trash a Linux desktop's too
    ".snapshots",                                                   # snapper's, on btrfs
    "@eaDir", "#recycle", "#snapshot",                              # Synology
    "@Recycle", ".@__thumb"))                                       # QNAP
_NUMBERED = re.compile(r"found\.\d{3}"                              # chkdsk's finds
                       r"|\.trash-\d+"                              # a Linux desktop's bin, by the user's number
                       r"|s-1-5-21(?:-\d+){4}", re.IGNORECASE)      # a Windows account's own


def is_system_folder(name: str) -> bool:
    return name.casefold() in _NAMES or _NUMBERED.fullmatch(name) is not None


def lies_in_one(path: str, folder: str) -> bool:
    """Whether `path`, in `folder` or `folder` itself, is one or lies in one
    below it. The folder's own name is never asked: a person gave it."""
    return any(map(is_system_folder, path[len(folder.rstrip("/")):].split("/")))
