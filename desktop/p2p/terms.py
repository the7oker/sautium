"""The network's terms of use as the code holds them, and the statement a
node's key signs of the version its owner accepted (LEGAL-TERMS-1 § 4).

The terms gate lyric vectors (LYRICS-VEC-1): a node signs and serves them
only once its owner accepted a version (`terms_accepted`), its sealed
records name that version, its import gate takes none newer than it, and
its pull carries the owner's statements in one header beside wire format
v1's signature — the holder checks them against the request's own key and
the texts' hashes this code holds, and keeps no state ("requester pays").

    sautium-terms:v1:<version>:<sha256 of the text>:<unix time of acceptance>

The header names every version the owner accepted, newest first, so a
holder whose release knows only an older text still finds one it can check.

Shared by the launcher and the Docker backend; no backend import.
"""

import re
from typing import Callable, Optional

import psycopg2.extensions

HEADER = "X-Sautium-Terms"

# version -> sha256 (hex) of that version's text. Empty until the terms
# slice (LEGAL-TERMS-1) ships the first text: until then no owner can have
# accepted one, so no node signs, serves or pulls a lyric vector. Tests put
# a version of their own here.
TEXTS: dict = {}

# The most statements a header is read for: one per version ever accepted
MAX_STATEMENTS = 8

_STATEMENT_RE = re.compile(r"([1-9][0-9]{0,4}):([0-9a-f]{64}):([0-9]{1,12}):([0-9a-f]{128})")


def statement(version: int, text_sha256: str, accepted_at: int) -> bytes:
    """The bytes a node's key signs for its owner's acceptance."""
    return f"sautium-terms:v1:{int(version)}:{text_sha256}:{int(accepted_at)}".encode("ascii")


def accepted(conn) -> list:
    """The versions this node's owner accepted, newest first, as
    (version, text sha256, unix time)."""
    with conn.cursor(cursor_factory=psycopg2.extensions.cursor) as cur:
        cur.execute("""SELECT version, text_sha256, extract(epoch FROM accepted_at)::bigint
                         FROM terms_accepted ORDER BY version DESC""")
        return [tuple(r) for r in cur.fetchall()]


def accepted_version(conn) -> Optional[int]:
    """The newest version this node's owner accepted; None before any."""
    rows = accepted(conn)
    return rows[0][0] if rows else None


def header_value(sign: Callable[[bytes], bytes], rows: list) -> Optional[str]:
    """The header a lyric pull carries: each accepted version's statement
    and the node key's signature over it, newest first; None with none."""
    parts = [f"{v}:{sha}:{at}:{sign(statement(v, sha, at)).hex()}"
             for v, sha, at in rows[:MAX_STATEMENTS]]
    return ",".join(parts) or None


def verified_version(value: Optional[str], pubkey: Optional[str]) -> Optional[int]:
    """The newest version `pubkey` accepted, by the statements of a header:
    signed by that key, of a version this code holds the text of, over that
    text's hash. None when no statement checks out — an unsigned request
    (no key) included."""
    if not value or not pubkey or len(value) > MAX_STATEMENTS * 220:
        return None
    from desktop.node_identity import verify_signature
    best = None
    for part in value.split(",")[:MAX_STATEMENTS]:
        m = _STATEMENT_RE.fullmatch(part.strip())
        if m is None:
            continue
        version, sha, at, sig = int(m[1]), m[2], int(m[3]), bytes.fromhex(m[4])
        if (TEXTS.get(version) == sha and (best is None or version > best)
                and verify_signature(statement(version, sha, at), sig, pubkey)):
            best = version
    return best
