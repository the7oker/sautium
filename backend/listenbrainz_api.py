"""ListenBrainz's API, as the person's own account uses it: their listens read,
Sautium's listens submitted, their token checked.

One pace per process for every call (ListenBrainz asks each client
application for "never more than ONE call per second"), and its own word on
the rest: every answer carries `X-RateLimit-Remaining` and
`X-RateLimit-Reset-In`, and a window spent — or a 429 — pauses every call
until the window's end. The User-Agent is the project's (ListenBrainz
requires one naming the application and a contact).

The token rides only in the `Authorization` header and appears in no
exception, log line or answer of this module.

Nothing here is the dump family's (lb_dump_load, the LB slices): that is
ListenBrainz's statistics, CC0, for every node; this is one person's account.
"""

import logging
import threading
import time
from typing import Any, BinaryIO, Dict, List, Optional
from urllib.parse import quote

import httpx

from desktop import tls_trust
from musicbrainz import USER_AGENT

logger = logging.getLogger(__name__)

API_ROOT = "https://api.listenbrainz.org"
MIN_INTERVAL = 1.05
TIMEOUT = 30.0
# GET /1/user/{name}/listens answers at most this many a call (MAX_ITEMS_PER_GET)
PAGE_SIZE = 1000
# POST /1/submit-listens takes at most this many in one `import`
SUBMIT_BATCH = 1000
# listened_at before 2002-10-01 is refused (LISTEN_MINIMUM_TS)
LISTEN_MINIMUM_TS = 1033430400
# A window's end said in seconds is honoured up to this; past it the server's
# word is taken for a fault, not a schedule
RESET_CAP = 3600.0

_UNREACHABLE = (httpx.TransportError, httpx.TooManyRedirects, httpx.DecodingError)

_lock = threading.Lock()
_last_call = 0.0
_paused_until = 0.0     # time.monotonic() before which nothing is asked


class Unavailable(Exception):
    """No answer about the request: ListenBrainz cannot be reached, or
    answered with something that is not its JSON, or a 5xx."""


class RateLimited(Unavailable):
    """The window is spent (a 429, or Remaining 0): nothing is asked for
    `retry_after` seconds — ListenBrainz's own Reset-In."""

    def __init__(self, retry_after: float):
        super().__init__(f"rate limited for {retry_after:.0f} s")
        self.retry_after = retry_after


class Unauthorized(Exception):
    """A 401: the token is not (or no longer) good."""


class NotFound(Exception):
    """A 404: no such user (or export)."""


class Refused(Exception):
    """A 400: ListenBrainz refused what was sent; its own words."""


def paused_for() -> float:
    """Seconds left of a pause ListenBrainz asked for, 0 when none."""
    return max(0.0, _paused_until - time.monotonic())


def _reset_in(resp: httpx.Response) -> Optional[float]:
    value = resp.headers.get("X-RateLimit-Reset-In")
    try:
        return min(RESET_CAP, max(0.0, float(value))) if value is not None else None
    except ValueError:
        return None


def _call(method: str, path: str, *, token: Optional[str] = None,
          params: Optional[Dict[str, Any]] = None, json: Any = None,
          stream_to: Optional[BinaryIO] = None) -> Any:
    """One paced call. The pace is a slot taken under the lock — at most one
    call begins a MIN_INTERVAL — and the request runs outside it, so a long
    download holds no other call longer than its own start. Returns the JSON
    body (or, with `stream_to`, writes the body there and returns None)."""
    global _last_call, _paused_until
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Token {token}"
    with _lock:
        left = _paused_until - time.monotonic()
        if left > 0:
            raise RateLimited(left)
        gap = time.monotonic() - _last_call
        if gap < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - gap)
        _last_call = time.monotonic()
    try:
        with httpx.Client(timeout=TIMEOUT, follow_redirects=True,
                          verify=tls_trust.context()) as client:
            with client.stream(method, API_ROOT + path, params=params, json=json,
                               headers=headers) as resp:
                if resp.status_code == 200 and stream_to is not None:
                    for chunk in resp.iter_bytes():
                        stream_to.write(chunk)
                else:
                    resp.read()
    except _UNREACHABLE as e:
        raise Unavailable(f"ListenBrainz unreachable: {type(e).__name__}") from e
    reset = _reset_in(resp)
    if resp.status_code == 429 or (resp.headers.get("X-RateLimit-Remaining") == "0"
                                   and reset is not None):
        with _lock:
            _paused_until = max(_paused_until,
                                time.monotonic() + (reset if reset is not None else 60.0))
    if resp.status_code == 429:
        raise RateLimited(reset if reset is not None else 60.0)
    if resp.status_code == 401:
        raise Unauthorized()
    if resp.status_code == 404:
        raise NotFound(path)
    if resp.status_code == 400:
        raise Refused(_error_words(resp))
    if resp.status_code != 200:
        raise Unavailable(f"ListenBrainz answered HTTP {resp.status_code}")
    if stream_to is not None:
        return None
    try:
        return resp.json()
    except ValueError as e:
        raise Unavailable("an answer that is not ListenBrainz's JSON") from e


def _error_words(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return "HTTP 400"
    return str(body.get("error") or body.get("message") or "HTTP 400")[:300] \
        if isinstance(body, dict) else "HTTP 400"


def validate_token(token: str) -> Optional[str]:
    """The user name the token belongs to, or None when ListenBrainz says it
    is not valid."""
    body = _call("GET", "/1/validate-token", token=token)
    if not isinstance(body, dict):
        raise Unavailable("an answer that is not ListenBrainz's JSON")
    return str(body["user_name"]) if body.get("valid") and body.get("user_name") else None


def listens(user: str, *, min_ts: Optional[int] = None, max_ts: Optional[int] = None,
            token: Optional[str] = None) -> List[Dict[str, Any]]:
    """One page of the user's listens, newest first: after `min_ts` or
    before `max_ts` (both exclusive, never both)."""
    params: Dict[str, Any] = {"count": PAGE_SIZE}
    if min_ts is not None:
        params["min_ts"] = int(min_ts)
    if max_ts is not None:
        params["max_ts"] = int(max_ts)
    body = _call("GET", f"/1/user/{quote(user, safe='')}/listens", token=token, params=params)
    payload = body.get("payload") if isinstance(body, dict) else None
    if not isinstance(payload, dict) or not isinstance(payload.get("listens"), list):
        raise Unavailable("an answer that is not ListenBrainz's listens")
    return payload["listens"]


def submit(token: str, listen_type: str, payload: List[Dict[str, Any]]) -> None:
    """POST /1/submit-listens: `single` (one listen at its scrobble point),
    `playing_now` (one, no listened_at) or `import` (a backlog, at most
    SUBMIT_BATCH)."""
    _call("POST", "/1/submit-listens", token=token,
          json={"listen_type": listen_type, "payload": payload})


# --------------------------------------------------------------------------
# The export: the whole history, as ListenBrainz asks clients to read it
# --------------------------------------------------------------------------

def _export(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict) or not isinstance(body.get("export_id"), int) \
            or body.get("status") not in ("waiting", "in_progress", "completed", "failed"):
        raise Unavailable("an answer that is not ListenBrainz's export")
    return body


def create_export(token: str, end_time: int) -> Dict[str, Any]:
    """Ask for an export of every listen up to `end_time` (inclusive). A 400
    means one is pending already (ListenBrainz keeps one at a time)."""
    return _export(_call("POST", "/1/export/", token=token, json={"end_time": int(end_time)}))


def exports(token: str) -> List[Dict[str, Any]]:
    """The account's exports, newest first."""
    body = _call("GET", "/1/export/list", token=token)
    if not isinstance(body, list):
        raise Unavailable("an answer that is not ListenBrainz's export list")
    return [_export(e) for e in body]


def export_status(token: str, export_id: int) -> Dict[str, Any]:
    return _export(_call("GET", f"/1/export/{int(export_id)}", token=token))


def download_export(token: str, export_id: int, out: BinaryIO) -> None:
    """The completed export's ZIP, written to `out` as it arrives."""
    _call("GET", f"/1/export/{int(export_id)}/download", token=token, stream_to=out)


def delete_export(token: str, export_id: int) -> None:
    _call("POST", f"/1/export/{int(export_id)}/delete", token=token)
