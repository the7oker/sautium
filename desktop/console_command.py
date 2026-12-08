"""How a sentence says a command of the console setup (`./sautium …`, B-303).

The checkout is the folder `sautium` and its script has the same name, so
`./sautium pair` typed in the home folder answers "Is a directory": a bare
command is no instruction. Every sentence that tells a person to run one is
said here, whole: with the node's folder where it is known — the host agent
reports its checkout with every answer (routers/host.host_folder), and the
agent itself knows its own — or, where it is not (a node set up by hand,
Docker Desktop, a page shown before pairing), with the words that say where.
The Web UI's twin is `Sautium.consoleCommand` in backend/static/auth.js.

The folder is said only to the paired browser, the owner (CLAUDE.md,
security rule 8): in a page's words and in the host agent's answers it
shows. Never in a log line, on the peer surface or in a support bundle — a
caller there passes None.

Standard library alone: scripts/host_agent.py loads this file by path.
"""

import shlex
from typing import Optional

# Where the command runs, said where the node does not know its folder
INSTALLED_FOLDER = "in the folder Sautium was installed in"


def console_command(args: str, folder: Optional[str]) -> str:
    """`./sautium <args>` as a sentence says it: `cd <folder> && ./sautium
    <args>` where the folder is known, else the command and where to run it."""
    line = f"./sautium {args}" if args else "./sautium"
    if folder:
        return f"cd {shlex.quote(folder)} && {line}"
    return f"{line} {INSTALLED_FOLDER}"
