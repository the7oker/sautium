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

Standard library alone: scripts/host_agent.py loads this file by path.
"""

import shlex
from typing import NamedTuple, Optional

# Where the command runs, said where the node does not know its folder
INSTALLED_FOLDER = "in the folder Sautium was installed in"
# Pairing from inside a Docker node's container: every compose file names
# the backend's container so, and `docker exec` needs neither the clone's
# folder nor its compose file
PAIR_IN_CONTAINER = "docker exec sautium-backend python -m pairing"

# What the node is, as its console steps are said
LAUNCHER = "launcher"              # a launcher's clone: its own Check for Updates
LAUNCHER_COPY = "launcher_copy"    # a launcher's packaged copy (updater.installed_build): the next installer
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
