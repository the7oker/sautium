"""Bounded decoding of what a peer sends — request bodies and replies alike
— and the encoding of what a node answers.

A peer chooses the bytes; what they cost to decode is ours. Everything here
refuses with `WireError` (a ValueError, so a caller's existing "malformed"
branch takes it) instead of growing without bound: gzip is inflated in
steps against a ceiling, and the JSON parser's recursion limit — reached by
a body only a few KB long — is a refusal, not an uncaught RecursionError.

Shared by both peer surfaces and every peer client (desktop/api_client.py,
the slice verifiers, the Docker peer app); depends on the stdlib only.
"""

import gzip
import json
import math
import re
import zlib
from datetime import datetime, timedelta, timezone
from typing import Optional

KiB = 1024
MiB = 1024 * KiB

_STEP = 256 * KiB


class WireError(ValueError):
    """What a peer sent is over its bound or not well-formed."""


# What a time a peer names may be. A computer's clock starts in 1970 (a board
# with no battery says so until it hears the time); one ahead of ours by more
# than a day is no time zone's doing.
PEER_TIME_FROM = datetime(1970, 1, 1, tzinfo=timezone.utc)
PEER_TIME_AHEAD = timedelta(days=1)
# `fromisoformat` takes any character between a date and its hour and a NUL
# after the offset; a time kept as the text it came in is read by PostgreSQL.
_TIME_TEXT = re.compile(r"[0-9T:.+ -]+Z?")


def peer_time(value, until: Optional[datetime] = None) -> datetime:
    """A time a peer names, in UTC: text with an offset, from PEER_TIME_FROM
    to tomorrow — or to `until`, for the one reader that cuts the future to
    now itself (chat_wire.sent_time). Every time a peer names goes through
    here before it is kept (tests/test_peer_input.py holds the modules to
    it): PostgreSQL takes years 4713 BC to 294276, `datetime` 1 to 9999, and
    a row between the two is one that every later read raises on."""
    if not isinstance(value, str) or not _TIME_TEXT.fullmatch(value):
        raise WireError("a time not written as one")
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise WireError("a time with no offset")
        at = at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise WireError("not a time") from None
    if not PEER_TIME_FROM <= at <= (until or datetime.now(timezone.utc) + PEER_TIME_AHEAD):
        raise WireError("a time out of its range")
    return at


def readable_sql(column: str) -> str:
    """`column`, a time a peer named, as every reader can take it: a row an
    earlier release stored outside peer_time's rule reads as the nearest end
    of what `datetime` holds with any offset, and closes no list it is in."""
    low, high = "'1970-01-01Z'::timestamptz", "'9998-12-31Z'::timestamptz"
    return f"(CASE WHEN {column} < {low} THEN {low} WHEN {column} > {high} THEN {high} ELSE {column} END)"


def storable(value) -> bool:
    """Whether PostgreSQL keeps what a peer sent — a text, or a JSON value
    whole: no NUL and no lone surrogate (a JSON escape that stands for no
    character) in any text of it, no number that is not one."""
    left = [value]
    while left:
        one = left.pop()
        if isinstance(one, str):
            if "\x00" in one:
                return False
            try:
                one.encode("utf-8")
            except UnicodeEncodeError:
                return False
        elif isinstance(one, float):
            if not math.isfinite(one):
                return False
        elif isinstance(one, dict):
            left.extend(one)
            left.extend(one.values())
        elif isinstance(one, list):
            left.extend(one)
    return True


# An answer is mostly base64 and hex, which gzip shrinks by the encoding's
# overhead at any level: on a segments answer level 1 came within 2 % of
# level 9's size in under three quarters of its time.
ANSWER_GZIP_LEVEL = 1
ANSWER_GZIP_MIN = 1024


# How long a surface waits for a request's body: whole within BODY_DEADLINE_S
# and a second for every BODY_RATE bytes of its length, or the request ends
# (408).
BODY_DEADLINE_S = 30
BODY_RATE = 32 * KiB


_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def uuids(body: dict, key: str, most: int) -> list[str]:
    """The uuids a request lists under `key`, `most` at most — WireError for
    anything else: the queries cast them, and one that is none would end the
    request as an error of ours."""
    asked = body.get(key, [])
    if not isinstance(asked, list) or len(asked) > most:
        raise WireError(f"{key} must be a list of at most {most} items")
    if not all(isinstance(one, str) and _UUID.fullmatch(one) for one in asked):
        raise WireError(f"{key} must be UUIDs")
    return asked


def loads(data):
    """json.loads that refuses a document nested past the parser's limit."""
    try:
        return json.loads(data)
    except RecursionError:
        raise WireError("JSON nested too deeply") from None


def json_object(data: bytes) -> dict:
    """The object a request's body holds — WireError for anything else, and
    for one with a text or a number in it that the database does not keep
    (storable): what a handler reads out of it can be looked up and stored."""
    try:
        body = loads(data)
    except WireError:
        raise
    except ValueError:
        raise WireError("not JSON") from None
    if not isinstance(body, dict):
        raise WireError("not a JSON object")
    if not storable(body):
        raise WireError("a value that cannot be kept")
    return body


def render(answer: dict, gzip_ok: bool) -> tuple[bytes, Optional[str]]:
    """An answer's bytes and their Content-Encoding (None: identity). Both
    peer surfaces make a bulk answer with the work that produced it, off the
    loop: tens of MB of JSON and its gzip, on the loop, held every other
    request meanwhile."""
    # A lone surrogate — a JSON escape a peer sent, echoed — has no UTF-8:
    # it goes back out as that same escape.
    body = json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8", "backslashreplace")
    if gzip_ok and len(body) > ANSWER_GZIP_MIN:
        return gzip.compress(body, compresslevel=ANSWER_GZIP_LEVEL, mtime=0), "gzip"
    return body, None


async def read_json(resp, limit: int) -> dict:
    """An aiohttp response's JSON object, its body read to `limit` bytes.
    aiohttp inflates a compressed body in bounded steps as it is read, so
    the cap holds for what it yields; its own .json() reads, and inflates,
    whatever arrives inside the session's timeout."""
    raw = bytearray()
    while chunk := await resp.content.read(min(_STEP, limit + 1 - len(raw))):
        raw += chunk
        if len(raw) > limit:
            raise WireError("answer over its bound")
    data = loads(bytes(raw))
    if not isinstance(data, dict):
        raise WireError("answer is not an object")
    return data


def gunzip(data: bytes, limit: int) -> bytes:
    """The gzip stream `data`, inflated to at most `limit` bytes — refused
    past that, truncated or corrupt, or followed by anything else."""
    inflater = Inflater(limit)
    out = inflater.feed(data)
    inflater.finish()
    return out


class Inflater:
    """Incremental gzip inflation against a ceiling on the OUTPUT: a reply
    read in chunks is inflated as it arrives, and a stream that would
    inflate past `limit` is refused at that step, never held."""

    def __init__(self, limit: int):
        self._d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self._left = limit

    def feed(self, chunk: bytes) -> bytes:
        out = []
        data = chunk
        try:
            while data:
                if self._d.eof:
                    raise WireError("data after the end of the gzip stream")
                piece = self._d.decompress(data, min(_STEP, self._left + 1))
                self._take(piece)
                out.append(piece)
                data = self._d.unconsumed_tail
        except zlib.error as e:
            raise WireError(f"gzip stream corrupt: {e}") from None
        return b"".join(out)

    def finish(self) -> None:
        if not self._d.eof or self._d.unused_data:
            raise WireError("gzip stream truncated or followed by other data")

    def _take(self, piece: bytes) -> None:
        self._left -= len(piece)
        if self._left < 0:
            raise WireError("inflates past its bound")
