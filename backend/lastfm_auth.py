"""Last.fm account authorization — the flow behind Profile › Last.fm in the
Web UI, its one way in (the launcher's setup opened one of its own until
2026-12-22).

Last.fm's web flow ends in a redirect. The authorization page is opened with
the API key and a callback (`cb`) naming this node, and when the user grants
access Last.fm mints a token and sends the browser to the callback with it.
The key is the network's Worker's (worker/lastfm.js, LASTFM-WORKER-1), and so
is the page: the Worker hands it to a born node for its callback, and turns
the token into the session (auth.getSession, which the secret signs) and a
ticket that binds the session to this node's key — every later request of
the account carries both, and the Worker signs only for the session its
ticket names.
That redirect IS the completion event: /lastfm/auth/callback/<nonce>
exchanges the token for the session key, persists it and wakes every client
on /lastfm/auth/stream — nobody has to guess when the browser step is over.
The first version asked the user to (a "Complete" button), and a click a
moment early failed with "Unauthorized Token" (launcher first run,
2026-09-22).

The page carries no token of the node's own. A `token` parameter makes it
Last.fm's desktop flow, whose browser step ends on Last.fm's own page —
the user is told to go back to the application — and which ignores `cb`:
the version of 2026-09-22 minted one (auth.getToken) as a manual fallback
and put `cb` beside it, and on a real account the browser never came back
(2026-10-07).

The callback is unsigned by necessity (a browser redirect from last.fm
cannot carry HMAC headers) and is admitted by the whitelist on the nonce
alone: 128 bits, minted only for a signed caller, good for one connection,
gone with the flow — which ends on the exchange's outcome or at the page's
deadline, and stays open only while Last.fm does not answer. The page it
renders never echoes the token or the session key, and the Host guard still
applies to it.

The flow keeps the token that started it (since 2026-12-14, AUTH-LOWS-3,
B-444), as a sign-in link keeps its grant: it ends when that token is no
longer the token of now (Sign out › "All other devices", a new password, a
new account — on that word, _flow_follows_grant), and the session is kept
only under it (device_auth.act_under, at the callback's write). Before, a
device about to be signed out could start the flow, be signed out, and
within the half hour link the node to a Last.fm account of its choosing.
One the host's own key started is ended by no change of the grant.
"""

import asyncio
import html
import json
import logging
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import auth_hmac
import device_auth
from serving import EventStream

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/lastfm/auth", tags=["lastfm"])

CALLBACK_PREFIX = "/lastfm/auth/callback/"

# How long an open authorization page stays good: a slow login on the
# Last.fm side and not much more, so a Last.fm tab found later in the
# browser's history connects nothing. The deadline is an event — it ends the
# flow and wakes the window waiting on it, which otherwise would wait on a
# page that can no longer finish.
FLOW_TTL_SECONDS = 30 * 60
_EXPIRED = "The Last.fm page expired."
_LINK_EXPIRED = "This authorisation link has expired. Return to Sautium and start again."

_SESSION_KEY_KEY = "lastfm.session_key"
_USERNAME_KEY = "lastfm.username"
_TICKET_KEY = "lastfm.ticket"


class FlowError(Exception):
    """A sentence for the user; the flow's state is described by status()."""


@dataclass
class Flow:
    nonce: str
    callback_base: str                          # where Last.fm sends the browser back
    auth_url: str
    # The SHA-256 of the device token that started it (routers/auth.signed_by),
    # None for the host's own key: the flow lives while that token does
    signed_by: Optional[bytes]
    deadline: threading.Timer = field(init=False)
    exchanging: bool = False                    # a callback is turning the token into a session
    expired: bool = False                       # the deadline passed while it was exchanging


_flow: Optional[Flow] = None
_last_error: Optional[str] = None               # how the last flow failed, until the next start
_lock = threading.Lock()
# One start at a time: the page is the Worker's answer, asked outside _lock,
# and a double tap must still produce one page
_starting = threading.Lock()
# The account as user_settings holds it (load_from_db, persist): the
# session is held when its key and the Worker's ticket for it both are
_account: Dict[str, Optional[str]] = {"username": None, "sk": None, "ticket": None}
_sse_clients: list = []
_sse_lock = threading.Lock()


# -- Persistence --------------------------------------------------------------
#
# What the flow earns goes to user_settings and into this module at runtime;
# the lifespan hook reads the rows again on the next start (load_from_db).
# The flow is the one road: no environment variable names a session.

def _upsert(key: str, value: str) -> None:
    from db_pool import db_execute
    db_execute(
        """
        INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,
                                        updated_at = CURRENT_TIMESTAMP
        """,
        (key, json.dumps(value)),
    )


def persist(username: str, session_key: str, ticket: str) -> None:
    _upsert(_USERNAME_KEY, username)
    _upsert(_SESSION_KEY_KEY, session_key)
    _upsert(_TICKET_KEY, ticket)
    _account.update(username=username, sk=session_key, ticket=ticket)


def username() -> Optional[str]:
    """The Last.fm account this node connected, held or not: one Last.fm or
    the Worker stopped taking, or one made before the Worker, waits for the
    person to connect it again — its listens are queued meanwhile
    (lastfm_scrobbles), and go once it is."""
    return _account["username"]


def held() -> Optional[Dict[str, str]]:
    """The session as the Worker takes it ({username, sk, ticket}), or None
    while there is none to send — never connected, Last.fm or the Worker no
    longer taking it, or one made before the Worker (no ticket)."""
    if _account["username"] and _account["sk"] and _account["ticket"]:
        return {"username": _account["username"], "sk": _account["sk"],
                "ticket": _account["ticket"]}
    return None


# Last.fm's error 9, "Invalid session key - Please re-authenticate": the owner
# revoked the access, or the session was issued to a key the Worker no longer
# holds. The Worker's refusal of the ticket: the node's key is not the one the
# session was bound to (an identity rotation since).
_INVALID_SESSION = 9


def rejects_session(exc: BaseException) -> bool:
    from lastfm import LastFmError, TicketRefused
    return isinstance(exc, TicketRefused) or (isinstance(exc, LastFmError)
                                              and exc.code == _INVALID_SESSION)


_RECONNECT = "Last.fm no longer accepts this node's connection — connect it again."
# A session made before the Worker (LASTFM-WORKER-1) belongs to the API key
# the releases shipped; the Worker's key cannot use it. Draft words
# (WORDS-SITTING).
_BEFORE_THE_WORKER = ("Sautium now reaches Last.fm through its own server, "
                      "and your connection was made before it — connect Last.fm again.")


def session_rejected() -> None:
    """Last.fm or the Worker no longer honours the session: forget it — its
    key and ticket, here and in the rows — so Profile › Last.fm offers to
    connect again instead of reading "connected" over scrobbles that go
    nowhere. The account's name stays: its history and its waiting
    scrobbles are its own, and connecting it again takes them up."""
    global _last_error
    from db_pool import db_execute
    db_execute("DELETE FROM user_settings WHERE key = ANY(%s)", ([_SESSION_KEY_KEY, _TICKET_KEY],))
    _account.update(sk=None, ticket=None)
    with _lock:
        _last_error = _RECONNECT
    logger.warning("Last.fm rejected the session — the connection is dropped")
    _notify()


def load_from_db() -> None:
    """The account from user_settings, at startup. A session without the
    Worker's ticket is one made before the Worker: not held, and said."""
    global _last_error
    from db_pool import db_query
    rows = {r["key"]: r["value"] for r in db_query(
        "SELECT key, value FROM user_settings WHERE key = ANY(%s)",
        ([_USERNAME_KEY, _SESSION_KEY_KEY, _TICKET_KEY],))}
    _account.update(username=rows.get(_USERNAME_KEY) or None, sk=rows.get(_SESSION_KEY_KEY) or None,
                    ticket=rows.get(_TICKET_KEY) or None)
    if _account["sk"] and not _account["ticket"]:
        with _lock:
            _last_error = _BEFORE_THE_WORKER


# -- The flow -----------------------------------------------------------------

def _callback_base(origin: str) -> str:
    """Where Last.fm sends the browser back: the origin the CLIENT reached
    this node at (127.0.0.1 on the node's own machine, the LAN or tunnel
    address for a phone, the front's name behind TLS), which only the client
    knows. The Host guard decides whether that is one of this node's own
    addresses."""
    parts = urlsplit(origin or "")
    if (parts.scheme not in ("http", "https") or not parts.netloc
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise FlowError("origin must be the scheme and host this node was reached at")
    if not auth_hmac.host_allowed(parts.netloc):
        raise FlowError(f"{parts.netloc} is not one of this node's addresses")
    return f"{parts.scheme}://{parts.netloc}{CALLBACK_PREFIX}"


def _secret() -> bytes:
    # The file the signing middleware signs with (routers/auth._secret)
    return auth_hmac.ensure_secret(auth_hmac.secret_path())


def _under(signed_by: Optional[bytes], act, *args):
    """`act(*args)` while the token a flow keeps is the token of now
    (device_auth.act_under: SignedOut once it ended); the host's own key
    (None) is ended by no change, and reads no secret."""
    if signed_by is None:
        return act(*args)
    return device_auth.act_under(_secret(), signed_by, act, *args)


def start(origin: str, signed_by: Optional[bytes] = None) -> str:
    """The URL to open in the browser, for a caller the token whose SHA-256
    is `signed_by` signed (routers/auth.signed_by; None: the host's own
    key). A live flow is handed back as-is to the address and the token
    that started it: a double tap on the button must produce one page, not
    two, and a second page would replace the nonce the open tab comes back
    with. Another address gets a flow of its own, because the callback IS
    the address — a phone handed the page the node's own machine started
    would be sent back to 127.0.0.1 — and so does another token: a flow
    lives with the token that started it, and one a sign-out ended is never
    handed on. The newest flow wins; a page still open on the other address lands on
    "expired". Both hold mid-exchange too: the exchange still reports its
    outcome, which leaves a newer flow's status alone (`_end`). The page is
    the Worker's answer for this callback, asked first; the flow is made
    after it under the token (device_auth.SignedOut once that token ended:
    nothing made). The starts take turns, so the second of a double tap
    finds the first's flow."""
    from lastfm import CONNECT, LastFmService, SourceUnavailable, Unborn, WorkerBusy, held_back
    callback_base = _callback_base(origin)
    with _starting:
        with _lock:
            if (_flow is not None and _flow.callback_base == callback_base
                    and _flow.signed_by == signed_by):
                return _flow.auth_url
        # The Worker's last word holds the connections back: said now, before
        # the person goes through Last.fm's page for a refusal at its end
        spent = held_back(CONNECT)
        if spent is not None:
            raise FlowError(_spent_words(spent))
        nonce = secrets.token_urlsafe(16)
        try:
            auth_url = LastFmService(CONNECT).auth_url(callback_base + nonce)
        except Unborn as e:
            # Draft words (WORDS-SITTING): no account yet, or one whose key
            # or birth certificate has not arrived (its key still being made,
            # the network's authority not reached yet)
            import p2p_identity
            from config import settings
            if p2p_identity.resolve_identity(settings) is None:
                raise FlowError("Connecting Last.fm needs this node's Sautium account — "
                                "create it first.") from e
            raise FlowError("This node's Sautium account is still on its way to the network — "
                            "connect Last.fm once it has arrived.") from e
        except WorkerBusy as e:
            raise FlowError(_busy_words(e)) from e
        except SourceUnavailable as e:
            raise FlowError(f"Last.fm cannot be reached now ({e}) — try again later.") from e
        return _under(signed_by, _open, Flow(nonce, callback_base, auth_url, signed_by))


def _open(flow: Flow) -> str:
    """`flow` is the flow from now, its deadline armed: under the token that
    started it (_under), so a change of the grant that ends that token is
    either before this (nothing made) or after (it finds the flow,
    _flow_follows_grant)."""
    global _flow, _last_error
    with _lock:
        if _flow is not None:
            _flow.deadline.cancel()
        _flow = flow
        flow.deadline = threading.Timer(FLOW_TTL_SECONDS, _expire, (flow,))
        flow.deadline.daemon = True
        flow.deadline.start()
        _last_error = None
        return flow.auth_url


def _expire(flow: Flow) -> None:
    """The page's deadline. A flow whose callback is exchanging is left to
    that exchange, which reports its own outcome — and ends the flow as
    expired should Last.fm not answer, instead of offering a reload."""
    global _flow, _last_error
    with _lock:
        if _flow is not flow:
            return
        flow.expired = True
        if flow.exchanging:
            return
        _flow = None
        _last_error = _EXPIRED
    _notify()


def _flow_follows_grant() -> None:
    """The token of now changed (device_auth.on_grant_change, in the thread
    that changed it): a flow that a token no longer of now started ends as
    its page's deadline ends it — said "expired" to the sheet that waits —
    and its callback finds no flow. One mid-exchange is left to the
    exchange, whose write meets the new token (callback)."""
    global _flow, _last_error
    flow = _flow
    if flow is None or flow.signed_by is None or device_auth.token_lives(_secret(), flow.signed_by):
        return
    with _lock:
        if _flow is not flow:
            return
        flow.expired = True
        if flow.exchanging:
            return
        _flow = None
        _last_error = _EXPIRED
    flow.deadline.cancel()
    logger.info("The Last.fm authorisation under way ended: the token that started it was signed out")
    _notify()


device_auth.on_grant_change(_flow_follows_grant)


def _end(flow: Flow, error: Optional[str]) -> None:
    """The callback's outcome — connected (no error) or not: the flow is
    over, status() says how it went, and every waiting client is woken. A
    flow another address started meanwhile keeps its own status."""
    global _flow, _last_error
    flow.deadline.cancel()
    with _lock:
        if _flow is flow:
            _flow = None
        if _flow is None:
            _last_error = error
    _notify()


def _spent_words(e) -> str:
    """A connection the Worker's connect lane holds back (lastfm.BudgetSpent):
    this node's share of it, or the network's lane. Draft words
    (WORDS-SITTING)."""
    when = f"after {e.frees_at.day} {e.frees_at:%B}" if e.frees_at else "later"
    if e.own:
        return f"This node has connected Last.fm too often for now — connect it again {when}."
    return f"Sautium's connections to Last.fm are used up across the network for now — connect it again {when}."


def _busy_words(e) -> str:
    """A connection the Worker put off (lastfm.WorkerBusy): as many from this
    network today as it takes from one, or a wait of any other cause (its
    lane is full, Last.fm slowed it down or answered oddly). Said as a time
    from now, never a clock's: the Worker's day is UTC's. Draft words."""
    left = (e.day_ends - datetime.now(timezone.utc)).total_seconds() if e.day_ends else e.retry_after
    if left <= 90:
        when = "in a minute"
    elif left < 50 * 60:
        when = f"in about {round(left / 60)} minutes"
    elif left < 90 * 60:
        when = "in about an hour"
    else:
        when = f"in about {round(left / 3600)} hours"
    if e.day_ends:
        return f"Too many Last.fm connections came from your network today — connect it again {when}."
    return f"Last.fm cannot be connected right now — connect it again {when}."


def callback(nonce: str, token: str) -> str:
    """The browser is back from last.fm with the token Last.fm minted at the
    grant. Returns the username; raises FlowError with the sentence for the
    page when nothing was earned. A stale or foreign nonce changes nothing
    and wakes nobody, and neither does a second callback while the first is
    still exchanging."""
    from lastfm import CONNECT, BudgetSpent, LastFmError, LastFmService, SourceUnavailable, WorkerBusy
    with _lock:
        flow = _flow
        if flow is None or not secrets.compare_digest(flow.nonce.encode(), nonce.encode()):
            raise FlowError(_LINK_EXPIRED)
        if not token:
            raise FlowError("Last.fm sent the browser back without a token. "
                            "Return to Sautium and start again.")
        if flow.exchanging:
            raise FlowError("Sautium is already finishing this authorisation. "
                            "Return to Sautium.")
        flow.exchanging = True
    try:
        session = LastFmService(CONNECT).auth_session(token)
        # Kept only while the token that started the flow is the token of
        # now: a sign-out during the exchange, or before a callback the
        # grant's word missed, ends it here
        _under(flow.signed_by, persist, session["username"], session["sk"], session["ticket"])
    except device_auth.SignedOut as e:
        logger.warning("A Last.fm authorisation came back after the token that started it was "
                       "signed out: nothing kept")
        _end(flow, _EXPIRED)
        raise FlowError(_LINK_EXPIRED) from e
    except BudgetSpent as e:
        # The Worker's connect lane: nothing was asked of Last.fm, and the
        # token's hour ends long before the lane frees
        _end(flow, _spent_words(e))
        raise FlowError(f"{_spent_words(e)} Return to Sautium.") from e
    except WorkerBusy as e:
        # A wait longer than this page is worth: nothing was asked of
        # Last.fm, a reload would hear the same, and the token's hour may end
        # first. A new start, once the time named has passed, is the way.
        logger.info("The Last.fm connection was put off by the proxy: %s", e)
        _end(flow, _busy_words(e))
        raise FlowError(f"{_busy_words(e)} Return to Sautium.") from e
    except SourceUnavailable as e:
        # No answer about the token, which Last.fm keeps good for an hour:
        # the flow stays, and reloading this page asks again — while it is
        # still the flow and inside its deadline.
        logger.warning("Last.fm did not answer the session exchange: %s", e)
        with _lock:
            flow.exchanging = False
            reloadable = _flow is flow and not flow.expired
        if not reloadable:
            _end(flow, _EXPIRED)
            raise FlowError(_LINK_EXPIRED) from e
        raise FlowError(f"Last.fm did not answer ({e}). "
                        "Reload this page to finish connecting.") from e
    except LastFmError as e:
        # Last.fm's verdict about the token it sent itself: not worth a
        # second try — the next start mints a fresh flow.
        logger.warning("Last.fm refused the authorisation token: %s", e)
        _end(flow, f"Last.fm refused the authorisation: {e}")
        raise FlowError(f"Last.fm refused the authorisation: {e}. "
                        "Return to Sautium and start again.") from e
    except Exception as e:
        logger.error("Finishing the Last.fm connection failed", exc_info=True)
        _end(flow, f"Sautium could not finish the connection: {e}")
        raise FlowError(f"Sautium could not finish the connection: {e}. "
                        "Return to Sautium and start again.") from e
    _end(flow, None)
    logger.info("Last.fm authorized")
    # The connection is the import's first trigger: the owner's history is
    # what makes a new node's Home theirs (backend/lastfm_history.py); and
    # the scrobbles that waited for it go (lastfm_scrobbles).
    import lastfm_history
    import lastfm_scrobbles
    lastfm_history.start("connected")
    lastfm_scrobbles.connected()
    # The guidance trail that led to the block reads the account
    # (routers.settings._guidance_state)
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()
    return session["username"]


def status() -> Dict[str, Any]:
    """How the flow stands, for every signed reader. Never its page: the
    page carries the callback's nonce, which is the starter's alone (the
    start's answer) — handed to every reader, a device that read it while
    paired could finish a flow it did not start after a sign-out, the
    host's own (which no change of the grant ends) among them."""
    with _lock:
        flow = _flow
        error = _last_error
    return {
        "authorized": held() is not None,
        "username": _account["username"] or "",
        "pending": flow is not None,
        "error": error,
    }


# -- Wake channel -------------------------------------------------------------

def subscribe() -> tuple:
    evt = asyncio.Event()
    entry = (evt, asyncio.get_event_loop())
    with _sse_lock:
        _sse_clients.append(entry)
    return entry


def unsubscribe(entry: tuple) -> None:
    with _sse_lock:
        _sse_clients[:] = [e for e in _sse_clients if e[0] is not entry[0]]


def _notify() -> None:
    with _sse_lock:
        for evt, loop in list(_sse_clients):
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                continue          # loop closed; the generator cleans itself up


# -- Routes -------------------------------------------------------------------

class StartRequest(BaseModel):
    origin: str


@router.post("/start")
async def auth_start(req: StartRequest, request: Request) -> Dict[str, str]:
    """Mint the flow and hand back the page to open in the browser — a flow
    of the token that signed this request, refused as that token's death is
    at the door once it ended."""
    from routers.auth import signed_by, signed_out
    try:
        url = await asyncio.to_thread(start, req.origin, signed_by(request))
    except FlowError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except device_auth.SignedOut:
        raise signed_out() from None
    return {"auth_url": url}


@router.get("/callback/{nonce}", response_class=HTMLResponse)
async def auth_callback(nonce: str, token: str = "") -> HTMLResponse:
    """Where Last.fm sends the browser once the user has granted access."""
    try:
        username = await asyncio.to_thread(callback, nonce, token)
    except FlowError as e:
        return HTMLResponse(_page("Last.fm authorisation failed", html.escape(str(e))),
                            status_code=400)
    return HTMLResponse(_page(
        "Connected to Last.fm",
        f"Sautium is connected as <b>{html.escape(username)}</b>. "
        "You can close this tab and return to Sautium."))


@router.get("/status")
async def auth_status() -> Dict[str, Any]:
    return status()


@router.get("/stream")
async def auth_stream() -> EventStream:
    """SSE wake channel for the sheet that opened the browser: a
    frame whenever the callback landed, either way — the state itself is
    read back over /status, the pattern of every wake channel here."""
    entry = subscribe()
    evt = entry[0]

    async def event_generator():
        try:
            yield "data: {}\n\n"
            while True:
                try:
                    await asyncio.wait_for(evt.wait(), timeout=20.0)
                    evt.clear()
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield "data: {}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe(entry)

    return EventStream(event_generator())


def _page(title: str, body_html: str) -> str:
    """The one page the callback renders — a bare document in the app's
    palette, since nothing of the Web UI is loaded on it."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sautium · Last.fm</title>
<style>
  html, body {{ margin: 0; min-height: 100%; background: #1B1714; color: #EDE2D4;
               font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
  main {{ max-width: 28rem; margin: 18vh auto 0; padding: 0 1.5rem; text-align: center; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 .75rem; }}
  p {{ margin: 0; color: #A69B8E; }}  b {{ color: #EDE2D4; }}
</style></head>
<body><main><h1>{html.escape(title)}</h1><p>{body_html}</p></main></body></html>
"""
