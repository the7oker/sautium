"""A one-tool stdio MCP server for the agent-tool tests: `ping` appends its
note to the file PROBE_LOG names and answers "pong", so a test sees which
calls an agent CLI actually let through. With PROBE_SEES set it also writes,
at start, the value of the variable PROBE_SEES names to the file PROBE_SEEN
names — what the CLI started it with. PROBE_START_DELAY (seconds) holds its
first answer back, as the assistant's own server's imports do."""

import os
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


if __name__ == "__main__":
    time.sleep(float(os.environ.get("PROBE_START_DELAY") or 0))
    server.run()
