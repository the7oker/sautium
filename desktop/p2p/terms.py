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

The text is one file, TERMS.md beside this module (since 2026-12-13,
TERMS-1): the newest version, in English and then in Ukrainian, each a
section under a `# ` heading, its paragraphs one line each. It is here, not
at the checkout's root, because every runtime already holds this folder —
the launcher's checkout and payload, and a Docker node through its
read-only `./desktop` mount — while a file mount of its own would let
Docker Desktop make an empty folder in its place. TEXTS holds the sha256 of
each version's bytes; `.gitattributes` keeps them unconverted on every
checkout (`desktop/p2p/TERMS.md -text`), a Windows one included. The Web UI shows
the file and nothing else (routers/settings.py, GET /api/settings/terms),
the site renders the same bytes (sautium-site `npm run terms`), and a file
whose bytes are not the newest version's is no text at all: no sheet, no
acceptance — the node stays as before, without lyric vectors.

Shared by the launcher and the Docker backend; no backend import.
"""

import hashlib
import logging
import re
from pathlib import Path
from typing import Callable, Optional

import psycopg2.extensions

logger = logging.getLogger(__name__)

HEADER = "X-Sautium-Terms"

# version -> sha256 (hex) of that version's text, TERMS.md's bytes. A new
# version adds its line and replaces the file; the older lines stay, so a
# statement of an older version still checks out (they are cumulative: an
# owner who accepted a newer one keeps every older). A wording change before
# a version ships changes only its hash here (tests/p2p/test_terms_text.py
# says the file's). Tests put a version of their own here.
TEXTS: dict = {
    1: "37761922073cd696e39c32ec89daa0f746416a0028b0e62cf34e0f9d7841b1b3",
}

FILE_NAME = "TERMS.md"

# The file's sections in their order: the language each is written in, and
# its name as the language switch says it (clause 13: the English prevails)
LANGUAGES = (("en", "English"), ("uk", "Українська"))

# The most statements a header is read for: one per version ever accepted
MAX_STATEMENTS = 8

_STATEMENT_RE = re.compile(r"([1-9][0-9]{0,4}):([0-9a-f]{64}):([0-9]{1,12}):([0-9a-f]{128})")


def current_version() -> Optional[int]:
    """The newest version this code holds the text of: the one TERMS.md is."""
    return max(TEXTS) if TEXTS else None


def path() -> Path:
    """TERMS.md, beside this module."""
    return Path(__file__).with_name(FILE_NAME)


def sections(text: str) -> list:
    """The file's language sections, in LANGUAGES' order, as
    {code, name, title, body}: the title is the section's `# ` heading, the
    body every line after it up to the next one. None when the file does
    not have one section a language."""
    parts: list = []
    for line in text.split("\n"):
        if line.startswith("# "):
            parts.append([line[2:].strip(), []])
        elif parts:
            parts[-1][1].append(line)
    if len(parts) != len(LANGUAGES):
        return None
    return [{"code": code, "name": name, "title": title, "body": "\n".join(body).strip("\n")}
            for (code, name), (title, body) in zip(LANGUAGES, parts)]


# What current_text last found wrong: every page's connect reads the text,
# and the log says a fault once, until the file reads right again
_wrong: Optional[str] = None


def _said_wrong(what: Optional[str]) -> None:
    global _wrong
    if what is not None and what != _wrong:
        logger.error(what)
    _wrong = what


def current_text() -> Optional[dict]:
    """The newest version's text as the file holds it — {version, sha256,
    languages: sections()} — or None where the file is missing or its bytes
    are not that version's (said at error: a node that cannot show the text
    its owner would accept accepts nothing)."""
    version = current_version()
    if version is None:
        return None
    try:
        raw = path().read_bytes()
    except OSError as e:
        _said_wrong(f"The network's terms are not readable at {path()} ({e}): no acceptance is offered")
        return None
    sha = hashlib.sha256(raw).hexdigest()
    languages = sections(raw.decode("utf-8")) if sha == TEXTS[version] else None
    if languages is None:
        _said_wrong(f"{path()} is not version {version} of the network's terms (sha256 {sha}, "
                    f"not {TEXTS[version]}): no acceptance is offered")
        return None
    _said_wrong(None)
    return {"version": version, "sha256": sha, "languages": languages}


def accept(conn, version: int, text_sha256: str) -> bool:
    """The owner's acceptance of `version`, whose text's hash this code
    holds: one row, kept as first written (accepting again changes nothing).
    True when this call wrote it."""
    if TEXTS.get(version) != text_sha256:
        raise ValueError(f"version {version} is not the text {text_sha256}")
    with conn.cursor(cursor_factory=psycopg2.extensions.cursor) as cur:
        cur.execute("""INSERT INTO terms_accepted (version, text_sha256) VALUES (%s, %s)
                       ON CONFLICT (version) DO NOTHING""", (version, text_sha256))
        return cur.rowcount == 1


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
