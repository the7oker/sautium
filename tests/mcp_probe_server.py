"""A one-tool stdio MCP server for the agent-tool tests: `ping` appends its
note to the file PROBE_LOG names and answers "pong", so a test sees which
calls an agent CLI actually let through. With PROBE_SEES set it also writes,
at start, the value of the variable PROBE_SEES names to the file PROBE_SEEN
names — what the CLI started it with. PROBE_START_DELAY (seconds) holds its
first answer back, as the assistant's own server's imports do. With
PROBE_METHODS set, the method of every message the CLI sends it is appended
to the file PROBE_METHODS names, in order (a response's as an empty line):
how the CLI spoke to it. With PROBE_STAYS (seconds) it stays that long after
the end of its input, as a server at work does."""

import json
import os
import threading
import time

# Before the MCP library's imports (~0.25 s here, seconds on a loaded
# machine): the file says the CLI started this process, whether or not the
# CLI waited for its handshake — an optional server's own startup timeout
# (one second in the hostile home) ends it before a slow import does (B-282)
if os.environ.get("PROBE_SEES"):
    with open(os.environ["PROBE_SEEN"], "w", encoding="utf-8") as f:
        f.write(os.environ.get(os.environ["PROBE_SEES"], ""))

from mcp.server.fastmcp import FastMCP  # noqa: E402

server = FastMCP("probe")


@server.tool()
def ping(note: str = "") -> str:
    """Answer pong."""
    with open(os.environ["PROBE_LOG"], "a", encoding="utf-8") as f:
        f.write(note + "\n")
    return "pong"


def _log_methods(path: str) -> None:
    """The CLI's messages relayed to the server through a pipe put in place of
    stdin, each one's method logged on its way."""
    cli = os.fdopen(os.dup(0), "rb")
    read_end, write_end = os.pipe()
    os.dup2(read_end, 0)
    os.close(read_end)

    def relay():
        with open(path, "a", encoding="utf-8") as log, os.fdopen(write_end, "wb") as server_in:
            for line in iter(cli.readline, b""):
                log.write(json.loads(line).get("method", "") + "\n")
                log.flush()
                server_in.write(line)
                server_in.flush()

    threading.Thread(target=relay, daemon=True).start()


if __name__ == "__main__":
    if os.environ.get("PROBE_METHODS"):
        _log_methods(os.environ["PROBE_METHODS"])
    time.sleep(float(os.environ.get("PROBE_START_DELAY") or 0))
    server.run()
    time.sleep(float(os.environ.get("PROBE_STAYS") or 0))
