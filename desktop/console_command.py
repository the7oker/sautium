"""How a sentence says a step of the node's console (`./sautium …`, B-303),
by what the node is (B-318).

The checkout is the folder `sautium` and its script has the same name, so
`./sautium pair` typed in the home folder answers "Is a directory": a bare
command is no instruction. Every sentence that tells a person to run one is
said here, whole. Whether the command exists at all depends on the node:
- a Docker node with the host agent (Linux): `cd <folder> && ./sautium …`
  with the checkout the agent reports with every answer
  (routers/host.host_folder; the agent itself knows its own), or with the
  words that say where before its first answer;
- the Linux file's node without the agent: `./sautium` is in its clone, said
  with where to run it;
- a Docker node set up by hand anywhere else (Docker Desktop on Windows or
  macOS, the Linux GPU file): no `./sautium` serves it (the console is
  Linux's and the pi file's), so only the step its container has is said —
  pairing, by the container's fixed name, from any shell on that machine.
  The steps only the pi file's image can need (the models, the agent CLIs,
  the demo runtime, NTFS, HQPlayer here) never show there: the GPU and Mac
  images carry all of them;
- a launcher's node: no console at all; its window pairs and updates.
Before pairing nothing of the node is said (the gate, the setup page): the
words say where. routers/host.console_place decides the kind, once; the
Web UI's twin is `Sautium.consoleCommand` in backend/static/auth.js.

The folder is said only to the paired browser, the owner (CLAUDE.md,
security rule 8): in a page's words and in the host agent's answers it
shows. Never in a log line, on the peer surface or in a support bundle — a
caller there passes None.

Where a node's identity file is saved is a step of the same kind, said here
too (`identity_export`), with the sentence that needs it: what a person whose
node has no password is told wherever he makes a backup or removes the node
(`way_back_words`).

Standard library alone: scripts/host_agent.py and scripts/setup.py load this
file by path.
"""

import re
import shlex
from typing import NamedTuple, Optional

# Where the command runs, said where the node does not know its folder
INSTALLED_FOLDER = "in the folder Sautium was installed in"
# Pairing from inside a Docker node's container: every compose file names
# the backend's container so, and `docker exec` needs neither the clone's
# folder nor its compose file
PAIR_IN_CONTAINER = "docker exec sautium-backend python -m pairing"
# The identity file's export where there is no `./sautium`
IDENTITY_IN_WINDOW = "Settings & Tools › Backup & Restore"
IDENTITY_IN_CONTAINER = 'see "Save the identity file" in docs/DOCKER.md'
# The folder it is made of, on a Docker node: the checkout's
IDENTITY_FOLDER = "data/node_identity"

# What the node is, as its console steps are said
LAUNCHER = "launcher"              # a launcher's clone: its own Check for Updates
LAUNCHER_COPY = "launcher_copy"    # a launcher's packaged copy (updater.installed_build), a clone once origin answers
AGENT = "agent"                    # a Docker node with the host agent: ./sautium in its checkout
LINUX = "linux"                    # the Linux file's node without the agent: ./sautium, which installs it
BY_HAND = "by_hand"                # a Docker node set up by hand elsewhere: no ./sautium
KINDS = (LAUNCHER, LAUNCHER_COPY, AGENT, LINUX, BY_HAND)


class Place(NamedTuple):
    """What the node is (`kind`, one of KINDS) and, on a host agent's node,
    the checkout it reported (None before its first answer)."""
    kind: str
    folder: Optional[str] = None


def console_command(args: str, place: Optional[Place]) -> Optional[str]:
    """The step `./sautium <args>` as a sentence says it on this node:
    `cd <folder> && ./sautium <args>` where the agent said its folder; the
    command and where to run it where the node has `./sautium` and no known
    folder, or is not known (`place` None: before pairing); the container's
    form of pairing on a node set up by hand. None where the node has no
    such step: a launcher's node, and every step but pairing on a node set
    up by hand."""
    kind = place.kind if place else None
    if kind in (LAUNCHER, LAUNCHER_COPY):
        return None
    if kind == BY_HAND:
        return PAIR_IN_CONTAINER if args == "pair" else None
    line = f"./sautium {args}" if args else "./sautium"
    folder = place.folder if kind == AGENT else None
    if folder:
        return f"cd {shlex.quote(folder)} && {line}"
    return f"{line} {INSTALLED_FOLDER}"


def identity_export(place: Optional[Place]) -> str:
    """Where this node's identity file is saved: every kind of node has a
    way to it."""
    kind = place.kind if place else None
    if kind in (LAUNCHER, LAUNCHER_COPY):
        return IDENTITY_IN_WINDOW
    if kind == BY_HAND:
        return IDENTITY_IN_CONTAINER
    return console_command("identity export", place)


def identity_folder(place: Optional[Place], folder: str) -> str:
    """Where this node's identity folder is, said to a person: a launcher's
    is `folder` itself, a Docker node knows it by its container's path."""
    if place and place.kind in (LAUNCHER, LAUNCHER_COPY):
        return folder
    return f"{IDENTITY_FOLDER} {INSTALLED_FOLDER}"


# What brings a node's key back: its nickname and password, its identity file
# alone, its identity folder alone (of an account with a password, or with
# none), or not known
BY_PASSWORD, BY_FILE, NOT_KNOWN = "password", "file", "not known"
BY_FOLDER, BY_FOLDER_ALONE = "folder", "folder, no password"


def nobody_knows_the_password(info: dict) -> bool:
    """An identity with no account file whose password nobody was shown: the
    flag of its node_info.json, or the name given it before the flag was
    written."""
    if "anonymous" in info:
        return bool(info["anonymous"])
    return bool(re.fullmatch(r"anonymous-[0-9a-f]{4}", str(info.get("username") or "")))


def way_back(account: Optional[dict], info: Optional[dict]) -> str:
    """What brings the key of an identity folder back once the folder is
    gone, by its account.json and node_info.json: None for a file that is not
    there, {} for one that does not read. By its identity file alone: an
    account with no password, whose key is random. An account that is not
    anonymous and holds no sign-in hash (an identity file with no passphrase
    brought it) has its password, which makes its key again. With no account
    file the key is of a Sautium before 2026-11-26: nothing makes it again —
    today's derivation is another — and one with a nickname no identity file
    is made of (identity_file.export), so its folder is all there is."""
    if account is None:
        if info == {}:
            return NOT_KNOWN
        if not info or not info.get("username"):
            return BY_FILE
        return BY_FOLDER_ALONE if nobody_knows_the_password(info) else BY_FOLDER
    if not isinstance(account.get("anonymous"), bool):
        return NOT_KNOWN
    return BY_FILE if account["anonymous"] else BY_PASSWORD


def way_back_words(way: Optional[str], where: str, folder: str, *, first: bool = False) -> Optional[str]:
    """What a person is told beside a backup, and before his node is removed
    (`first`), where a backup alone may be no way back: it opens with the
    node's key. None on a node with a password, or with no identity. `where`
    the identity file is saved (identity_export), `folder` the identity's
    (identity_folder)."""
    if way in (BY_FOLDER, BY_FOLDER_ALONE):
        return ("This node's identity was made by an older Sautium: "
                f"{'its password no longer opens its backups' if way == BY_FOLDER else 'it has no password'}, "
                "and it cannot be saved as an identity file. "
                f"{'Copy its identity folder first' if first else 'Keep a copy of its identity folder'} "
                f"({folder}): without it nothing brings this node's backups back.")
    if way == BY_FILE:
        return ("This node has no password, so its backups open only with its identity file. Save that file "
                f"{'first' if first else 'as well'} ({where}): without it nothing brings them back.")
    if way == NOT_KNOWN:
        return ("This node's identity file could not be read, so whether it has a password is not known. If it "
                "has none, its backups open only with its exported identity file.")
    return None
