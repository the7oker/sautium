"""Safe execute_query tool for arbitrary SELECT queries.

Allows LLM to run read-only SQL against the music database. What bounds it
is the login: the assistant role (desktop/db_init.ASSISTANT_ROLE) reads the
tables of ASSISTANT_READS there (the catalogue, and the owner's listening,
gear and HQPlayer measurements), and writes and creates nothing. The query runs
inside the schema's sautium_query, as the MCP servers' SQL tool runs it
(mcp/postgres_server.py): PostgreSQL opens it as a cursor, which it does for
ONE statement that returns rows, so no query ends the read-only transaction
it runs in and goes on past it — to the login's own password, which any role
may change. A statement past the deadline is cancelled from here: the
session may change its own timeout. No list of forbidden words: until
2026-12-23 one refused every song with "do", "call" or "drop" in its title.
"""

import json
import logging
import re
import threading
from typing import Optional

import psycopg2

from config import settings

logger = logging.getLogger(__name__)

# Only allow statements starting with SELECT or WITH
_ALLOWED_START = re.compile(r'^\s*(SELECT|WITH)\b', re.IGNORECASE)

# A LIMIT of the query's own, not a word of a title it looks for
_QUOTED = re.compile(r"'(?:[^']|'')*'")
_LIMIT = re.compile(r'\bLIMIT\b', re.IGNORECASE)

# The most rows an answer carries: of a query that names no LIMIT, and of
# one that does; and the most characters of them
_ROWS, _ROWS_ASKED = 100, 500
_CHARS = 80_000

# Past this a statement is cancelled by the client; the server-side
# statement_timeout below is the session's to change.
_DEADLINE_SECONDS = 15

# One connection, kept (the persistent-connection rule), used by one query
# at a time: the API providers' turns share it.
_conn = None
_pid: Optional[int] = None
_lock = threading.Lock()


def connection_pid() -> Optional[int]:
    """The server process of the tool's connection while it has one — the
    session claude_code_runner leaves open when it ends the assistant's."""
    return _pid


def _get_conn():
    global _conn, _pid
    if _conn is None or _conn.closed:
        _conn = psycopg2.connect(settings.assistant_database_url)
        _conn.autocommit = False  # We'll use transaction for READ ONLY
        _pid = _conn.get_backend_pid()
    return _conn


def _reset(conn) -> None:
    """End the query's transaction and clear what it left on the session —
    advisory locks, settings, temporary tables, LISTENs: the connection
    outlives the query, and the next one must not inherit it."""
    conn.rollback()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("DISCARD ALL")
    finally:
        conn.autocommit = False


def execute_query(sql: str) -> str:
    """Execute a read-only SQL query and return formatted results.

    Args:
        sql: SQL SELECT query to execute

    Returns:
        Formatted text table with results
    """
    sql = sql.strip().rstrip(";")

    # Validate: must start with SELECT or WITH
    if not _ALLOWED_START.match(sql):
        return "Error: Only SELECT and WITH queries are allowed."

    most = _ROWS_ASKED if _LIMIT.search(_QUOTED.sub("''", sql)) else _ROWS

    try:
        with _lock:
            conn = _get_conn()
            deadline = threading.Timer(_DEADLINE_SECONDS, conn.cancel)
            deadline.start()
            try:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute("SET LOCAL statement_timeout = '10s'")
                    cur.execute("SELECT answer_row, cut FROM public.sautium_query(%s, %s, %s)", (sql, most, _CHARS))
                    answer = cur.fetchall()
            finally:
                deadline.cancel()
                _reset(conn)
    except psycopg2.Error as e:
        error_msg = str(e).strip().split("\n")[0]
        return f"SQL Error: {error_msg}"

    # a number as PostgreSQL wrote it, never rounded on the way
    rows = [json.loads(row, parse_float=str) for row, cut in answer if cut is None]
    cut = answer[-1][1] if answer else None
    if not rows:
        return ("The first row alone is longer than an answer may be: select fewer or narrower columns."
                if cut else "Query returned 0 rows.")

    # Format as text table
    table = _format_table(rows)
    return table + (f" — the first ones; narrow the query, or name a LIMIT up to {_ROWS_ASKED}" if cut == "rows"
                    else " — all an answer may carry; select fewer or narrower columns" if cut else "")


def _format_table(rows: list[dict]) -> str:
    """Format query results as a readable text table."""
    if not rows:
        return "No results."

    columns = list(rows[0].keys())

    # Calculate column widths
    widths = {col: len(col) for col in columns}
    for row in rows:
        for col in columns:
            val = str(row.get(col, ""))
            if len(val) > 80:
                val = val[:77] + "..."
            widths[col] = max(widths[col], len(val))

    # Cap total width
    total = sum(widths.values()) + (len(columns) - 1) * 3
    if total > 200:
        # Shrink widest columns
        max_col_width = 40
        widths = {col: min(w, max_col_width) for col, w in widths.items()}

    # Header
    header = " | ".join(col.ljust(widths[col])[:widths[col]] for col in columns)
    sep = "-+-".join("-" * widths[col] for col in columns)

    lines = [header, sep]

    for row in rows:
        vals = []
        for col in columns:
            val = str(row.get(col, ""))
            if len(val) > widths[col]:
                val = val[:widths[col] - 3] + "..."
            vals.append(val.ljust(widths[col])[:widths[col]])
        lines.append(" | ".join(vals))

    lines.append(f"\n({len(rows)} rows)")
    return "\n".join(lines)
