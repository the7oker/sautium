"""
Last.fm for Sautium: artist bios, tags and similar artists, genre texts —
the Last.fm layer, local to this node — asked of the network's one road to
Last.fm, the `sautium-lastfm` Worker (worker/lastfm.js, LASTFM-WORKER-1). It
holds the API key and secret, the network's budget, the pace and a cache of
what any node asked; this node holds none of them. The account's connection
(lastfm_auth), the history import (lastfm_history) and the scrobbles
(lastfm_scrobbles) take the same road, through _ask_worker.
"""

import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import httpx

import api_cooldown
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from decimal import Decimal

from config import settings
from desktop import tls_trust
from sql_queries import ARTIST_BIO_DUE, ARTIST_LASTFM_LACKS, GENRE_TEXT_DUE, LASTFM_TOP_SET, VERDICT_KEPT
from models import (
    ExternalMetadata, Artist, SimilarArtist, Genre, GenreDescription,
    ArtistBio, Tag, ArtistTag, Album, TrackArtist
)
from lastfm_layer import pin_bio_digests, pin_genre_digests
from outside_text import web_address
from uuid_utils import tag_uuid

logger = logging.getLogger(__name__)

# The Worker (worker/lastfm.toml): the owner's deploy, under his Cloudflare
# account's workers.dev name, as the notary's (sautium-verify).
WORKER_URL = "https://sautium-lastfm.sautium.workers.dev"
# The Worker may hold a request for its turn in the network's pace (its
# lanes wait at most 20 s) and then wait on Last.fm's answer (20 s).
_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
_USER_AGENT = "Sautium"

# One pace for every request this process makes to the Worker — pages, the
# background, the history, the scrobbles: the network's own pace is the
# Worker's (0.6 s between Last.fm calls, LASTFM-PROXY-LEGAL-1 § 10), and a
# node asking faster than it only queues there. The lock is held through
# the sleep, which is what queues the callers onto the pace; it spaces the
# STARTS.
_PACE_S = 0.6
_pace_lock = threading.Lock()
_last_call = 0.0

# What the background may spend of the node's share of the network's
# lookups (the Worker's answer): it stops there, so a page opened late in
# the window is still answered.
BACKGROUND_SHARE = 0.7


class Lane(NamedTuple):
    """Who a request is for. `ledger`: its row in `lastfm_calls`, the node's
    statistics; `rank`: its place in the pace — a caller goes to the next
    slot only while no caller of a lower rank waits; `worker`: the Worker's
    lane, which counts it against the node's share there (lookup, history,
    scrobble, connect, nowplaying); `part`: the part of that share this lane may
    spend; `patience`: the longest, in seconds, the Worker's word to come
    back later may hold it before it gives up (SourceUnavailable)."""
    ledger: str
    rank: int
    worker: str
    part: float
    patience: float
    # A person waits for the answer: said to the Worker, which serves it
    # first and from its person reserve (X-Sautium-Ask, _send)
    waited: bool = False


# A person is looking: Now Playing, the queue's next item — and an opened
# artist or genre page (PAGE), the one ask a person waits for, which says so
# to the Worker. A show does not: it would spend the key's person claims on
# what no one asked for (the Worker holds them to 30 at once, 120 a day).
PERSON = Lane("person", 0, "lookup", 1.0, 20.0)
PAGE = PERSON._replace(waited=True)
# The person connecting their account (auth.getSession): their own act,
# in a lane of its own at the Worker — a spent scrobble share never keeps
# the account from connecting, the connection that sends what waits.
CONNECT = Lane("scrobble", 0, "connect", 1.0, 20.0)
# The person's history import: asked for by them, so ahead of the top set's
# fill, but a long walk.
HISTORY = Lane("history", 1, "history", 1.0, 120.0)
# The background loop's steps: the top set, ahead of anyone asking.
BACKGROUND = Lane("background", 2, "lookup", BACKGROUND_SHARE, 120.0)
# The person's own listening, reported: the scrobble batches (the outbox's
# consumer waits out the Worker's word itself) and the now-playing, which
# is stale a moment later and never waits.
SCROBBLE = Lane("scrobble", 0, "scrobble", 1.0, 0.0)
NOW_PLAYING = Lane("nowplaying", 0, "nowplaying", 1.0, 0.0)


_turn = threading.Condition()
_waiting = [0, 0, 0]          # callers waiting for a slot, by Lane.rank
# The Worker's word to come back later (its 429), by this node's lane: when
# it may ask again, on the monotonic clock. By the node's lane, not the
# Worker's: a background lookup's wait above the Worker's person reserve
# (up to an hour) never holds a page, which the reserve serves
# (LASTFM-WORKER-2)
_busy_until: Dict[Lane, float] = {}
# When the network's day ends, where that wait was its bound on session
# exchanges (WorkerBusy.day_ends); None or absent for any other
_day_ends: Dict[Lane, Optional[datetime]] = {}
_said_spent: set = set()
# The Worker's clock less this machine's, in whole seconds, as its last answer
# said it (`now`, in every one): every request is signed by it, and every
# instant the Worker names is kept on this machine's clock by it (_when) — a
# clock ahead of the Worker's would otherwise ask before the time it named,
# and read the time again as one passed. To the second: the answer's way back
# blurs anything finer, and a request is signed in seconds; so a Worker's
# midnight stays one here while the clocks agree. A time is taken only as a
# clock reads one, before 2100 (the Worker's own bound on a play's): an
# infinity, or a number no float holds, would end every signing after it
_skew = 0.0
_CLOCK_END = 4_102_444_800


def _stamp() -> None:
    """The slot itself, under the pace lock, held through the sleep: that is
    what queues the callers onto the pace."""
    global _last_call
    wait = _last_call + _PACE_S - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def _take_slot(lane: Lane) -> None:
    """The next slot goes to the lowest rank waiting: a caller goes to the
    pace lock only while no caller of a lower rank waits, and steps back if
    one came meanwhile — so a person waits at most for the slot already
    given (one pace), never behind the history's walk or the background's
    drain. A lane the Worker told to come back later waits for that time
    outside every lock and out of the queue — holding no other lane — or
    gives up past its patience (WorkerBusy)."""
    while True:
        busy = _busy_until.get(lane, 0.0) - time.monotonic()
        if busy > lane.patience:
            raise WorkerBusy(busy, _day_ends.get(lane))
        if busy > 0:
            time.sleep(busy)
            continue
        with _turn:
            _waiting[lane.rank] += 1
        try:
            with _turn:
                while any(_waiting[:lane.rank]):
                    _turn.wait()
            with _pace_lock:
                if not any(_waiting[:lane.rank]) and _busy_until.get(lane, 0.0) <= time.monotonic():
                    _stamp()
                    return
        finally:
            with _turn:
                _waiting[lane.rank] -= 1
                _turn.notify_all()


# What an answer means, and each its own handling — reading them as one
# "error" is how a ban once marked thirty innocent artists per pass, and how
# one bug of ours held a queue for weeks.
#
#   1. LAST.FM'S VERDICT about what was asked: the Worker's 200 with `ok:
#      false` (LastFmError) — status 6 (not found) or another per-entity
#      refusal. Cached in external_metadata so the planner backs off for the
#      window (not_found and "no bio" a year, error 7 days).
#   2. THE ROAD IS CLOSED to us, for now: Last.fm failed (the Worker's 502,
#      retried once), the Worker cannot be reached, or it says to come back
#      later (its 429, waited out within the lane's patience) — SourceUnavailable;
#      the node's share or the network's is spent until a time the Worker
#      names — BudgetSpent; the Worker stopped for Last.fm's word (error 33,
#      26, 10) or the owner's, or refuses this node — SourceRefused, which
#      also arms the persistent cooldown. Says nothing about the entity: the
#      batch ends, the entity stays unmarked, the next pass retries. A Worker
#      that cannot be reached arms the cooldown for its first window, never
#      escalated (B-341): an outage costs nothing, and pages, passes and the
#      history import stop asking until that window ends.
#   3. OUR OWN FAILURE: a request the Worker refuses as malformed, anything
#      else raised here — a UniqueViolation, a value too long, a TypeError.
#      Nothing here is a statement about the artist, and recording it as a
#      verdict turned a transient bug into permanent data loss: measured on
#      the master before this existed, 26 of 49 cached "errors" were our own
#      database errors. Never cached. But the same code fed the same row
#      fails the same way, and an unmarked row is re-selected at the head of
#      every pass — so it is registered here (internal_failures) and skipped
#      until this process is replaced, because a fix is a restart.

class LastFmError(Exception):
    """Last.fm's verdict on what was asked: its error code and its words."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class SourceUnavailable(Exception):
    """Last.fm gave no answer about what was asked. Callers end the batch and
    leave the entity unmarked; the loop's interval is the backoff — the
    cooldown's window when the Worker could not be reached."""


class WorkerBusy(SourceUnavailable):
    """The Worker said to come back later than the lane would wait: in
    `retry_after` seconds. `day_ends`: for a session exchange, when this
    network's own day ends — it made as many today as the Worker takes from
    one; None for every other wait."""

    def __init__(self, retry_after: float, day_ends: Optional[datetime] = None):
        super().__init__(f"the Last.fm proxy is busy for {retry_after:.0f} s")
        self.retry_after = retry_after
        self.day_ends = day_ends


class Unreachable(SourceUnavailable):
    """The Worker could not be reached: no connection opened, so nothing was
    asked of Last.fm."""


class Unborn(SourceUnavailable):
    """This node has no birth certificate (no Sautium account yet, or its
    birth not confirmed): the Worker answers only born keys."""


class BudgetSpent(SourceUnavailable):
    """The Worker's word: this node's share of the lane is spent (`own`: its
    own share, or a young key's half of the lookups), or the network's —
    until `frees_at`. No call was made. Every caller's "unavailable" path
    holds — the batch ends, nothing is marked, no cooldown."""

    def __init__(self, message: str, frees_at: Optional[datetime], *, own: bool):
        super().__init__(message)
        self.frees_at = frees_at
        self.own = own


class SourceRefused(SourceUnavailable):
    """The Worker stopped asking Last.fm — Last.fm's error 33, 26 or 10, or
    the owner's word — or refuses this node, and the persistent 'lastfm'
    cooldown has been armed (api_cooldown)."""


class TicketRefused(Exception):
    """The Worker did not take the session's ticket: the session is not this
    node's key's (an identity rotation since the connection) — the account
    connects again (lastfm_auth.rejects_session)."""


# The Worker's refusals of a request it holds malformed — a bug of ours.
_OURS = {400, 404, 405, 409, 413, 415}
# The lanes the 'lastfm' cooldown pauses: the reads — the lookups and the
# history. Last.fm's error 33 (Pro) stops the reads alone while the scrobbles
# go on, so a scrobble's answer says nothing of the reads and never clears
# it; a refusal the Worker gives any lane (stopped for all, this node
# refused, unreachable) arms it.
_READS = ("lookup", "history")


def _identity() -> Optional[Tuple[dict, Callable[[bytes], bytes]]]:
    """This node's birth certificate and its signer, or None without one."""
    import p2p_identity
    cert = p2p_identity.served_certificate(settings)
    key = p2p_identity.load_signing_key(settings)
    if cert is None or key is None:
        return None
    return cert, key.sign


def available() -> bool:
    """Whether this node can ask the Worker at all: it holds its birth
    certificate."""
    return _identity() is not None


def _envelope(path: str, req: Dict[str, Any]) -> Dict[str, Any]:
    """The request as the Worker takes it: the request's JSON text, signed by
    the node's key with its path, its second and a nonce (worker/lastfm.js
    readEnvelope)."""
    held = _identity()
    if held is None:
        raise Unborn("this node has no birth certificate yet")
    cert, sign = held
    body = json.dumps(req, ensure_ascii=False, separators=(",", ":"))
    ts = int(time.time() + _skew)
    nonce = secrets.token_hex(16)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    sig = sign(f"sautium-lastfm:v1:{path}:{ts}:{nonce}:{digest}".encode("utf-8")).hex()
    return {"cert": cert, "ts": ts, "nonce": nonce, "req": body, "sig": sig}


class _NotSent(Exception):
    """No connection to the Worker opened: the request never left."""


def _body(envelope: Dict[str, Any]) -> bytes:
    """The request's bytes as they go, the node's own encoding — what a
    batch is measured by against the Worker's 64 KB (lastfm_scrobbles._fit),
    whatever an HTTP client's own JSON would escape."""
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _send(path: str, envelope: Dict[str, Any], person: bool) -> Tuple[int, Any]:
    """One POST to the Worker: its status and its JSON body (None when it is
    not JSON — a page of Cloudflare's own). A connection that never opened
    raises _NotSent; one lost after the request left raises httpx's own.

    `person`: a lookup a person waits for (Lane.waited: PAGE), said in a header
    the Worker serves first and from its person reserve (LASTFM-WORKER-2).
    Unsigned, as nothing in it needs a signature: it is this node's own claim,
    which the Worker bounds per key and serves as background past that bound,
    and a Worker before it reads no header — so this end works with the
    Worker before and after it."""
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json",
               "Content-Type": "application/json"}
    if person:
        headers["X-Sautium-Ask"] = "person"
    try:
        with httpx.Client(timeout=_TIMEOUT, verify=tls_trust.context()) as client:
            resp = client.post(WORKER_URL + path, content=_body(envelope), headers=headers)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as e:
        # Not chained: a transport's own words may quote the request
        raise _NotSent(type(e).__name__) from None
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


def _when(value: Any) -> Optional[datetime]:
    """An instant the Worker named, on this machine's clock: its own, less
    the Worker's clock's lead on this one's (_skew)."""
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError:
        return None
    return at - timedelta(seconds=_skew) if at else None


# The least a node keeps an answer before it asks again: an answer the Worker
# kept under a day (Last.fm's own Cache-Control said so) or did not date would
# otherwise be due at the next pass, and at every pass after it
_KEEP_MIN = timedelta(days=1)


def kept_until(answer: Dict[str, Any]) -> datetime:
    """How long this node keeps a Worker's answer (LASTFM-WORKER-2): its
    `expires_at`, the cache's own clock — at most 30 days from its fetch day,
    the same day on every node that asked within them — and never under a
    day."""
    floor = datetime.now(timezone.utc) + _KEEP_MIN
    at = _when(answer.get("expires_at"))
    return max(at, floor) if at else floor


def node_pubkey() -> Optional[str]:
    """The key this node's birth certificate names — the one the Worker
    counts its shares by, and the one its kept words are about — or None
    without one."""
    held = _identity()
    return held[0]["pubkey"] if held else None


def _heard(lane: Lane, body: Dict[str, Any], key: str) -> None:
    """The Worker's word on the share of `key` (the certificate that signed
    the request), as each answer carries it, kept for the next ask and the
    settings' row (lastfm_shares) until it renews — its count's end, or for a
    word at the share the first instant the others' 32 days ending would
    carry it further (`moves_at`) — and, for a call the Worker made and
    counted (`charged`), when it was made; that call into the node's
    statistics (lastfm_calls)."""
    from db_pool import db_execute
    share = body.get("share")
    charged = body.get("charged") is True
    if isinstance(share, dict) and isinstance(share.get("spent"), int) and isinstance(share.get("share"), int):
        db_execute("""
            INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at, moves_at, frees_at, refused_own,
                                       called_at)
            VALUES (%(lane)s::lastfm_share_lane, %(key)s, %(spent)s, %(share)s, %(renews)s, %(moves)s, NULL, NULL,
                    CASE WHEN %(charged)s THEN now() END)
            ON CONFLICT (lane, node_pubkey) DO UPDATE SET
                spent = EXCLUDED.spent, share = EXCLUDED.share, renews_at = EXCLUDED.renews_at,
                moves_at = EXCLUDED.moves_at, frees_at = NULL, refused_own = NULL,
                called_at = COALESCE(EXCLUDED.called_at, lastfm_shares.called_at)""",
                   {"lane": lane.worker, "key": key, "spent": share["spent"], "share": share["share"],
                    "renews": _when(share.get("renews_at")), "moves": _when(share.get("moves_at")),
                    "charged": charged})
    if charged:
        db_execute("""
            INSERT INTO lastfm_calls (month, lane, calls)
            VALUES (date_trunc('month', now() AT TIME ZONE 'UTC')::date, %(lane)s::lastfm_lane, 1)
            ON CONFLICT (month, lane) DO UPDATE SET calls = lastfm_calls.calls + 1""",
                   {"lane": lane.ledger})


def _spent(lane: Lane, body: Dict[str, Any], key: str) -> BudgetSpent:
    """A refusal for a spent share (403) or a full lane or network (503):
    kept for `key` until the time the Worker named, with whose it was, so
    nothing asks before it. No call was made: when the Worker last called
    Last.fm in the lane stays as it was."""
    from db_pool import db_execute
    frees_at = _when(body.get("frees_at"))
    share = body.get("share") if isinstance(body.get("share"), dict) else {}
    own = body.get("error") == "share_spent"
    db_execute("""
        INSERT INTO lastfm_shares (lane, node_pubkey, spent, share, renews_at, moves_at, frees_at, refused_own)
        VALUES (%(lane)s::lastfm_share_lane, %(key)s, COALESCE(%(spent)s, 0), %(share)s, %(renews)s, %(moves)s,
                %(frees)s, %(own)s)
        ON CONFLICT (lane, node_pubkey) DO UPDATE SET
            spent = COALESCE(%(spent)s, lastfm_shares.spent), share = COALESCE(%(share)s, lastfm_shares.share),
            renews_at = CASE WHEN %(said)s THEN %(renews)s ELSE lastfm_shares.renews_at END,
            moves_at = CASE WHEN %(said)s THEN %(moves)s ELSE lastfm_shares.moves_at END,
            frees_at = EXCLUDED.frees_at, refused_own = EXCLUDED.refused_own""",
               {"lane": lane.worker, "key": key, "spent": share.get("spent"), "share": share.get("share"),
                "said": "spent" in share, "renews": _when(share.get("renews_at")),
                "moves": _when(share.get("moves_at")), "frees": frees_at, "own": own})
    whose = "this node's share" if own else "the network's"
    said = (lane.worker, whose, frees_at)
    if said not in _said_spent:
        _said_spent.add(said)
        logger.info("Last.fm: %s of the %s lane is spent until %s", whose, lane.worker,
                    frees_at.strftime("%Y-%m-%d %H:%M UTC") if frees_at else "the Worker's next word")
    return BudgetSpent(f"Last.fm: {whose} of the {lane.worker} lane is spent", frees_at, own=own)


def _ask_worker(lane: Lane, path: str, req: Dict[str, Any], retries: int = 1) -> Dict[str, Any]:
    """One request to the Worker in `lane`, behind the pace: its answer for a
    200 — Last.fm's data, `ok`, or its verdict, raised as LastFmError. A
    failure of Last.fm's or of the road is retried `retries` times; what is
    left of it raises (the taxonomy above). The Worker counts every call it
    makes for us, a retry's too: the retries are few. A request it refused as
    out of its minute (this machine's clock off its own) is signed again by
    the time it named, once — it asked Last.fm nothing."""
    global _skew
    attempt, resigned = 0, False
    while True:
        _take_slot(lane)
        envelope = _envelope(path, req)
        key = envelope["cert"]["pubkey"]
        try:
            status, body = _send(path, envelope, lane.waited)
        except _NotSent as e:
            failure, unsent = f"the Last.fm proxy cannot be reached ({e})", True
        except httpx.HTTPError as e:
            failure, unsent = f"the Last.fm proxy's answer was lost ({type(e).__name__})", False
        else:
            unsent = False
            told = (isinstance(body, dict) and type(body.get("now")) in (int, float)
                    and 0 < body["now"] < _CLOCK_END)
            if told:
                _skew = float(round(body["now"] - time.time()))
            if not isinstance(body, dict):
                failure = f"the Last.fm proxy answered HTTP {status} without its answer"
            elif body.get("error") in ("share_spent", "spent"):
                raise _spent(lane, body, key)
            else:
                # Every answer: a call the Worker charged is counted, whatever
                # Last.fm made of it, and the node's share kept
                _heard(lane, body, key)
                if status == 200:
                    if lane.worker in _READS:
                        api_cooldown.clear("lastfm")
                    if body.get("ok") is True:
                        return body
                    verdict = body.get("lastfm") if isinstance(body.get("lastfm"), dict) else {}
                    raise LastFmError(int(verdict.get("error") or 0), str(verdict.get("message") or ""))
                if status == 429:
                    wait = float(body.get("retry_after") or 60)
                    _busy_until[lane] = max(_busy_until.get(lane, 0.0), time.monotonic() + wait)
                    _day_ends[lane] = _when(body.get("frees_at")) if body.get("why") == "network" else None
                    if wait <= lane.patience and attempt < retries:
                        attempt += 1
                        continue
                    raise WorkerBusy(wait, _day_ends[lane])
                if body.get("error") == "ticket":
                    raise TicketRefused("the Last.fm proxy did not take this session's ticket")
                if status == 401 and body.get("error") == "stale" and not resigned and told:
                    resigned = True
                    logger.warning("Last.fm: this machine's clock is %+.0f s off the proxy's — "
                                   "its requests are signed by the proxy's time", -_skew)
                    continue
                if status in (401, 403, 503):
                    # stopped (Last.fm's 33, 26, 10, the owner's pause), or this
                    # node refused (stale, unborn, signature, denied)
                    reason = f"the Last.fm proxy refused: {body.get('error')}"
                    api_cooldown.arm("lastfm", reason)
                    raise SourceRefused(reason)
                if status in _OURS:
                    raise RuntimeError(f"the Last.fm proxy refused {path} as {body.get('error')} (HTTP {status})")
                failure = f"Last.fm did not answer (the proxy's HTTP {status})"
        if attempt < retries:
            attempt += 1
            logger.warning("Last.fm: %s — retry %d/%d in 2 s", failure, attempt, retries)
            time.sleep(2.0)
            continue
        if unsent:
            api_cooldown.arm("lastfm", f"Last.fm unreachable: {failure}", escalate=False)
            raise Unreachable(failure)
        raise SourceUnavailable(failure)


def scrobble(session: Dict[str, str], plays: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One batch of the account's plays (lastfm_scrobbles): how many Last.fm
    took ({accepted, ignored, ignored_codes}). Never asked again at once: a
    batch that failed waits in the outbox for the road's next word, and one
    whose answer was lost may have reached Last.fm already."""
    return _ask_worker(SCROBBLE, "/v1/scrobble", {"session": session, "scrobbles": plays}, retries=0)["data"]


def now_playing(session: Dict[str, str], play: Dict[str, Any]) -> None:
    """The account's now-playing (lastfm_scrobbles.playing_now): once, never
    retried — it is stale a moment later."""
    _ask_worker(NOW_PLAYING, "/v1/nowplaying", {"session": session, **play}, retries=0)


# The Worker's last word on this node's share of a lane, about this node's
# key: a word about another — the key it held before a rotation — is none
_WORD_SQL = """
    SELECT spent, share, frees_at > now() AS refused, frees_at, refused_own,
           LEAST(renews_at, moves_at) AS renews, LEAST(renews_at, moves_at) <= now() AS renewed,
           renews_at <= now() AS started_over,
           CASE WHEN renews_at > now() THEN renews_at END AS starts_over_at,
           CASE WHEN moves_at > now() THEN moves_at END AS moves_at
      FROM lastfm_shares WHERE lane = %(lane)s::lastfm_share_lane AND node_pubkey = %(key)s"""


def _word(lane: Lane) -> Optional[Dict[str, Any]]:
    from db_pool import db_query_one
    return db_query_one(_WORD_SQL, {"lane": lane.worker, "key": node_pubkey()})


def _left(lane: Lane, word: Optional[Dict[str, Any]]) -> Optional[int]:
    if word is None:
        return None
    if word["refused"]:
        return 0
    if word["share"] is None or word["renewed"]:
        return None
    return max(0, int(word["share"] * lane.part) - word["spent"])


def budget_left(lane: Lane) -> Optional[int]:
    """How many requests `lane` may still make by the Worker's last word on
    this node's share: 0 until the time it named after a refusal; None
    before any word, or once the word has renewed — the node's 32 days ended
    and its count starts over, or a day passed while it had spent nothing
    and the others' spends moved its share, or for a word at the share the
    others' 32 days ending carried it further (`moves_at`) — by what only
    the next ask learns: a word left at the share would otherwise hold the
    lane shut for good."""
    return _left(lane, _word(lane))


def held_back(lane: Lane) -> Optional[BudgetSpent]:
    """The refusal the Worker's last word holds `lane` by now, as it would
    say it — until the time a refusal named or, for a word that left the
    share spent, until that word renews (budget_left) — or None while the
    lane may ask; read once, so its time and whose it is are one word's.
    Its `own`: the node's share holds it — a refusal of its share's (the
    young keys' half of the lookups too, which the Worker refuses as one),
    or a word at the share — not the network's lane."""
    word = _word(lane)
    if _left(lane, word) != 0:
        return None
    own = word["refused_own"] if word["refused"] else True
    whose = "this node's share" if own else "the network's"
    return BudgetSpent(f"Last.fm: {whose} of the {lane.worker} lane is spent",
                       word["frees_at"] if word["refused"] else word["renews"], own=own)


def share() -> Optional[Dict[str, Any]]:
    """The Worker's last word on this key's share of the lookups, for the
    settings' row — a page's and the background's asks; the history, the
    scrobbles, the now-playing and the connection are lanes of their own —
    None before any. Its count is 0 once its 32 days ended (`renews_at`), as
    the Worker counts it from then. When room comes back, each while it is
    ahead: a refusal's `frees_at`, and whose the refusal was (`refusal`: the
    share's, the first week's — the young keys' half full — or the
    network's, which may come after the 32 days ended: the word it carries
    names no new count); `renews_at`, when the count starts over; for a word
    at the share, `moves_at`, when the others' 32 days ending would carry it
    further and a page's ask learns by how much (budget_left).
    `background_spent`: the background's part (`background_share`) is used;
    `spent_all`: the whole of it, so a page asks no more either."""
    word = _word(BACKGROUND)
    if word is None or word["share"] is None:
        return None
    spent = 0 if word["started_over"] else word["spent"]
    refusal = None
    if word["refused"]:
        refusal = ("network" if not word["refused_own"]
                   else "share" if spent >= word["share"] else "first_week")
    return {"spent": spent, "share": word["share"],
            "background_share": int(word["share"] * BACKGROUND.part),
            "frees_at": word["frees_at"].isoformat() if word["refused"] else None, "refusal": refusal,
            "renews_at": word["starts_over_at"] and word["starts_over_at"].isoformat(),
            "moves_at": word["moves_at"] and word["moves_at"].isoformat(),
            "background_spent": _left(BACKGROUND, word) == 0,
            "spent_all": _left(PERSON, word) == 0}


def month_spent() -> int:
    """This calendar month's calls the Worker made for this node, every lane's
    (the statistics)."""
    from db_pool import db_query_one
    return int(db_query_one("SELECT coalesce(sum(calls), 0) AS n FROM lastfm_calls "
                            "WHERE month = date_trunc('month', now() AT TIME ZONE 'UTC')::date")["n"])


# Entities this process's own code failed on, by entity type ('artist',
# 'genre'). Read by every candidate query as an exclusion list; forgotten
# with the process.
_internal_failures: Dict[str, set] = {}


def note_internal_failure(entity_type: str, entity_id) -> None:
    _internal_failures.setdefault(entity_type, set()).add(str(entity_id))


def internal_failures(entity_type: str) -> List[str]:
    """For `<> ALL(CAST(:skip AS uuid[]))` in a candidate query."""
    return sorted(_internal_failures.get(entity_type, ()))


def strip_html(s: str) -> str:
    """Strip HTML tags and decode common entities."""
    if not s:
        return ""
    text = re.sub(r'<[^>]+>', '', s)
    text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
    text = text.replace('&quot;', '"').replace('&#39;', "'").replace('&nbsp;', ' ')
    return re.sub(r'\s+', ' ', text).strip()


# What Last.fm appends to every bio and tag text: its link back, its
# licence, and on a text taken from Wikipedia that notice. The text is what
# comes before the earliest of them (bio_text; app-shell.js trimLastFmTail
# cuts the page's alike); the notices stay on the page, under it
# (bio_notice): Last.fm's terms (4.2.4) ask the licence notices kept intact
# and the text's own CC BY-SA asks its attribution. A marker added here
# makes stored texts no bio that were one: its change wants a data step like
# lastfm_bio_stubs_v1 and a new enrichment_embeddings.BIO_TEXT_RULE.
_BIO_TAIL = re.compile(
    r"Read more on Last\.fm|User-contributed text is available"
    r"|This article uses material from the Wikipedia article")


def bio_text(summary: Optional[str], content: Optional[str]) -> str:
    """The biography in one Last.fm answer — its content, else its summary —
    with the HTML stripped and the notices cut: what the embedding reads and
    what tells a bio from none (the page shows the notices under it,
    bio_notice). Empty where the
    answer has none: an artist Last.fm knows but no one wrote about is
    answered with a summary of the link line alone, `Read more on Last.fm`,
    which until 2026-12-05 was stored and embedded as a bio (B-27)."""
    for raw in (content, summary):
        cleaned = strip_html(raw)
        tail = _BIO_TAIL.search(cleaned)
        if tail:
            cleaned = cleaned[:tail.start()].strip()
        if cleaned:
            return cleaned
    return ""


def bio_notice(summary: Optional[str], content: Optional[str]) -> str:
    """The notices Last.fm appended to a text — its link back, the CC BY-SA
    licence, a Wikipedia article's — as the page shows them under it: the
    content's, which carries the licence, else the summary's (its link line
    alone). Empty where neither has one."""
    for raw in (content, summary):
        cleaned = strip_html(raw)
        tail = _BIO_TAIL.search(cleaned)
        if tail:
            return cleaned[tail.start():].strip()
    return ""


# MusicBrainz spells names with typographic marks and the canon keeps its
# spelling; Last.fm's canonical page of such an artist is the ASCII one, the
# typographic spelling a small page of its own with no bio (B-407: "Jane’s
# Addiction" 11 050 listeners and no bio, "Jane's Addiction" 1.4 M and one).
# Only what is sent to Last.fm is folded: the stored name and its identity
# (uuid_utils.normalize) never are. A change here makes the names it changes
# asked under another spelling: it wants a data step like
# lastfm_folded_ask_v1, which marks them due (FOLDED_MARKS reads this table).
_ASK_FOLD = {"’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"',
             "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "…": "..."}
_ASK_TABLE = str.maketrans(_ASK_FOLD)
FOLDED_MARKS = "".join(_ASK_FOLD)


def asked_name(name: str) -> str:
    """An artist's name as Last.fm is asked it: its typographic marks
    folded to the ASCII ones Last.fm's canonical pages are spelled with."""
    return name.translate(_ASK_TABLE)


def _artist_info(data: Dict[str, Any]) -> Dict[str, Any]:
    """The fields enrichment keeps from one artist.getInfo answer, as the
    Worker shaped it."""
    bio = data.get("bio") or {}
    return {
        "bio": {"summary": bio.get("summary") or None, "content": bio.get("content") or None,
                "url": web_address(data.get("url"))},
        "stats": {"listeners": int(data.get("listeners") or 0),
                  "playcount": int(data.get("playcount") or 0)},
        # Last.fm's canonical MBID for this name — disambiguates namesakes
        # (one display name → several real MB artists).
        "mbid": data.get("mbid") or None,
    }


# A scrobble's strings are stored while it waits for the canon; the columns
# they land in are bounded like every other name in the schema.
_SCROBBLE_TEXT_MAX = 500


def _uuid_or_none(value: str) -> Optional[str]:
    try:
        return str(uuid.UUID(value)) if value else None
    except ValueError:
        return None


def _recent_tracks(data: Dict[str, Any]) -> Dict[str, Any]:
    """One page of the account's listens as the Worker shaped it: the range's
    total and its dated scrobbles, newest first (the one playing now is none:
    the Worker leaves it out). The MBIDs are Last.fm's own name-based
    association — hints (an album's is an MB release, a track's often an MB
    track, not a recording), never anchors."""
    items, dated = [], []
    for listen in data.get("listens") or []:
        played_at = datetime.fromtimestamp(int(listen["played_at"]), tz=timezone.utc)
        dated.append(played_at)
        items.append({
            "played_at": played_at,
            "artist": (listen.get("artist") or "").strip()[:_SCROBBLE_TEXT_MAX],
            "title": (listen.get("title") or "").strip()[:_SCROBBLE_TEXT_MAX],
            "album": (listen.get("album") or "").strip()[:_SCROBBLE_TEXT_MAX] or None,
            "artist_mbid": _uuid_or_none(listen.get("artist_mbid") or ""),
            "album_mbid": _uuid_or_none(listen.get("album_mbid") or ""),
            "track_mbid": _uuid_or_none(listen.get("mbid") or ""),
        })
    # `dated` counts every scrobble on the page, a nameless one included: the
    # walk's end and its next bound read the page as Last.fm sent it — one
    # scrobble without a title once ended a walk 55,000 scrobbles early.
    return {"total": int(data.get("total") or 0),
            "dated": len(dated), "oldest": min(dated, default=None),
            "items": [i for i in items if i["artist"] and i["title"]]}


class LastFmService:
    """Service for fetching and storing Last.fm metadata."""

    def __init__(self, lane: Lane):
        """The requests of `lane`."""
        self.lane = lane

    def recent_tracks_page(self, session: Dict[str, str], before: Optional[datetime],
                           after: Optional[datetime]) -> Dict[str, Any]:
        """The newest page (≤200) of the connected account's listens before
        `before` and after `after` — the import walks down by moving
        `before`, never by page number (Last.fm's deep pages are slow and
        unstable) — and `bound`, the Worker's word on how many of the newest
        listens an import reads. `session`: the account as lastfm_auth holds
        it; the Worker reads only that account's history, unsigned (a
        private profile answers 17)."""
        req: Dict[str, Any] = {"session": session}
        if before is not None:
            req["to"] = int(before.timestamp())
        if after is not None:
            req["from"] = int(after.timestamp())
        body = _ask_worker(self.lane, "/v1/history", req)
        page = _recent_tracks(body["data"])
        page["bound"] = int(body.get("bound") or 0)
        return page

    def auth_url(self, callback: str) -> str:
        """Last.fm's authorisation page for this node's callback, as the
        Worker gives it (its key is in it, not ours)."""
        return str(_ask_worker(self.lane, "/v1/auth/url", {"cb": callback})["url"])

    def auth_session(self, token: str) -> Dict[str, str]:
        """auth.getSession for a token the owner granted on Last.fm's page:
        {username, sk, ticket} — the ticket the Worker binds to this node's
        key, which every later request of the account carries. Last.fm's
        verdict about the token is the LastFmError itself (lastfm_auth
        decides what each means for the flow)."""
        data = _ask_worker(self.lane, "/v1/auth/session", {"token": token})["data"]
        return {"username": data["username"], "sk": data["sk"], "ticket": data["ticket"]}

    @staticmethod
    def _is_genuine_not_found(e: LastFmError) -> bool:
        """True only for Last.fm status 6 ("... could not be found") — the sole
        permanent miss, read by its code, never its message."""
        return e.code == 6

    def get_artist_info(self, artist_name: str, parts: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
        """
        Fetch the `parts` of Last.fm's artist answer asked for — of "info"
        (getInfo), "tags" (getTopTags), "similar" (getSimilar), ARTIST_PARTS
        — one request each; None when Last.fm does not know the name.

        Returns dict with, each None when its part was not asked:
        - bio: {summary, content, url}, stats: {listeners, playcount},
          lastfm_mbid ("info")
        - tags: [{name, count}, ...] ("tags")
        - similar: [{name, match}, ...] ("similar")
        - expires: {part: until when it is kept (kept_until)}, each part asked
        """
        # getInfo, getTopTags and getSimilar, each where asked. Nothing is
        # caught per section: a missing section reads as None or [], and an
        # exception here is the road failing or refusing, which _ask_worker
        # classified for the caller. Per-section swallowing once turned a ban
        # into "empty artist" verdicts cached for a week. getInfo's own five
        # tags and five similar artists carry no count and no match, and
        # every reader weighs them: the Worker does not pass them on
        # (LASTFM-LAZY-1 Q4).
        ask = {"artist": asked_name(artist_name)}
        out: Dict[str, Any] = {"bio": None, "stats": None, "lastfm_mbid": None,
                               "tags": None, "similar": None, "expires": {}}
        try:
            if "info" in parts:
                answer = _ask_worker(self.lane, "/v1/artist/info", ask)
                info = _artist_info(answer["data"])
                out.update(bio=info["bio"], stats=info["stats"], lastfm_mbid=info["mbid"])
                out["expires"]["info"] = kept_until(answer)
            if "tags" in parts:
                answer = _ask_worker(self.lane, "/v1/artist/tags", ask)
                out["tags"] = [{"name": t["name"], "count": int(t["count"])} for t in answer["data"]["tags"]]
                out["expires"]["tags"] = kept_until(answer)
            if "similar" in parts:
                answer = _ask_worker(self.lane, "/v1/artist/similar", ask)
                out["similar"] = [{"name": a["name"], "match": float(a["match"])}
                                  for a in answer["data"]["similar"]]
                out["expires"]["similar"] = kept_until(answer)
            return out

        except LastFmError as e:
            if self._is_genuine_not_found(e):
                logger.debug("Artist not found on Last.fm: %s", artist_name)
                return None
            raise

    def store_artist_metadata(
        self, db: Session, artist_id: int, artist_name: str, data: Dict[str, Any],
    ) -> Dict[str, bool]:
        """
        Store one get_artist_info answer: the bio row, the tags and the
        similar artists, each where its part was asked.

        Returns dict indicating what was stored: {bio: True, tags: True, similar: False, ...}
        """
        stored = {"bio": False, "tags": False, "similar_artists": False}
        if data["bio"] is not None:
            self._store_bio(db, artist_id, artist_name, data, stored)
        if data["tags"] is not None:
            tags_count = self._store_artist_tags(db, artist_id, artist_name, data["tags"])
            stored["tags"] = tags_count > 0
            logger.debug(f"Stored {tags_count} tags for artist {artist_id} ({artist_name})")
        if data["similar"] is not None:
            # The stored set includes out-of-catalog phantoms (see
            # _store_similar_artists). Stamped on every answer, an empty one
            # too: getSimilar's failures raise (nothing is caught per
            # section), so [] is Last.fm's word, and the stamp keeps a page
            # and the top set's backfill from asking it again.
            similar_count = self._store_similar_artists(db, artist_id, artist_name, data["similar"])
            stored["similar_artists"] = similar_count > 0
            db.execute(text("UPDATE artists SET last_similar_sync = NOW() WHERE id = :id"),
                       {"id": str(artist_id)})
        # Each part asked is kept until the Worker's word on it, an empty
        # answer too: it is Last.fm's word as much as a list
        # (sql_queries.ARTIST_LASTFM_EXPIRED). The info's rides on its row
        # (_store_bio).
        db.flush()
        for part in ("tags", "similar"):
            if part in data["expires"]:
                db.execute(text(f"UPDATE artist_bios SET {part}_expires_at = :at "
                                "WHERE artist_id = :id AND source = 'lastfm'"),
                           {"at": data["expires"][part], "id": str(artist_id)})
        db.commit()
        return stored

    def _store_bio(self, db: Session, artist_id, artist_name: str, data: Dict[str, Any],
                   stored: Dict[str, bool]) -> None:
        """getInfo's part: the bio row, its counts, the gender and vocalist
        readings of a text just stored."""
        # Persist Last.fm's canonical MBID for this name onto the artist row.
        # A name-UUID may conflate namesakes; this records which real MB artist
        # Last.fm's name-based bio/photo/similar actually describe, so the UI can
        # gate the photo/similar block to the matching artist_mbids row. NULL
        # (Last.fm returned no/empty mbid) overwrites stale values — idempotent.
        db.execute(
            text("UPDATE artists SET lastfm_mbid = :m WHERE id = :a"),
            {"m": data.get("lastfm_mbid"), "a": str(artist_id)},
        )

        # The row is Last.fm's word on the artist: its page (the credit link
        # of the API terms) and its counts (the local rarity proxy) whatever
        # the answer, the bio's text only where the answer has one. A text
        # stored before stays when an answer has none.
        bio = data["bio"]
        has_bio = bool(bio_text(bio.get("summary"), bio.get("content")))
        stats = data.get("stats", {})
        row = db.query(ArtistBio).filter(
            ArtistBio.artist_id == artist_id,
            ArtistBio.source == "lastfm"
        ).first()
        if row is None:
            row = ArtistBio(artist_id=artist_id, source="lastfm")
            db.add(row)
        elif has_bio:
            # the vectors of the text replaced keep its digest: a refresh
            # that changed it is embedded again, one that did not is not
            pin_bio_digests(db, [str(artist_id)])
        if has_bio:
            row.summary = bio.get("summary")
            row.content = bio.get("content")
        row.url = bio.get("url")
        row.listeners = stats.get("listeners")
        row.playcount = stats.get("playcount")
        row.info_expires_at = data["expires"]["info"]
        stored["bio"] = has_bio
        if has_bio:
            # A verdict of before (a not-found of the spelling asked then)
            # would hold his similars back for its window
            db.execute(text(
                "DELETE FROM external_metadata WHERE entity_type = 'artist' AND entity_id = :id "
                "AND source = 'lastfm' AND metadata_type = 'bio'"), {"id": str(artist_id)})
        elif row.summary is None and row.content is None:
            # Last.fm's verdict that it has no bio, the step's to wait out
            # (sql_queries.ARTIST_BIO_DUE)
            self._upsert_metadata(
                db,
                entity_type="artist",
                entity_id=artist_id,
                source="lastfm",
                metadata_type="bio",
                data={"found": True, "no_bio": True},
                fetch_status="success",
            )
            logger.debug(f"Artist {artist_id} ({artist_name}) found on Last.fm but has no bio")

        # Update artist gender from bio pronouns
        if stored["bio"] and bio.get("content"):
            self._update_artist_gender(db, artist_id, bio["content"])
            self._update_artist_is_vocalist(db, artist_id, bio["content"])

    @staticmethod
    def _update_artist_gender(db: Session, artist_id, bio_content: str) -> None:
        """The bio's reading of the artist's gender (bio_gender_reading, the
        one rule), kept apart in bio_gender; the gender shown is
        MusicBrainz's word where it gives one, else the one a bundle carried
        (carried_gender), else this one (apply_mb_artist_facts). A Group's or a Choir's story is never read:
        its gender is its singers' voice (VOICE-BUILD)."""
        db.execute(
            text("UPDATE artists SET bio_gender = bio_gender_reading(:content) "
                 "WHERE id = :id AND coalesce(mb_artist_type_id(id), 0) NOT IN (2, 6)"),
            {"content": bio_content, "id": artist_id},
        )
        db.execute(text("SELECT apply_mb_artist_facts(ARRAY[CAST(:id AS uuid)])"),
                   {"id": str(artist_id)})

    # Strong: unambiguous vocal/singer terms (each occurrence is a high-confidence signal).
    _VOCAL_STRONG_PATTERNS = (
        r'\bsinger\b', r'\bsingers\b',
        r'\bvocalist\b', r'\bvocalists\b',
        r'\bfrontman\b', r'\bfrontwoman\b',
        r'\bcrooner\b', r'\bchanteuse\b',
        r'\bsoprano\b', r'\btenor\b', r'\bbaritone\b', r'\bcontralto\b',
        r'\brapper\b',
    )
    # Medium: weaker terms, sometimes used metaphorically ("voice of a generation").
    _VOCAL_MEDIUM_PATTERNS = (
        r'\bvocal\b', r'\bvocals\b',
        r'\bsinging\b', r'\bsings\b', r'\bsang\b',
        r'\brapping\b',
    )
    _INSTRUMENTAL_PATTERNS = (
        r'\binstrumental\b', r'\binstrumentals\b', r'\binstrumentalist\b',
    )

    @staticmethod
    def _update_artist_is_vocalist(db: Session, artist_id, bio_content: str) -> None:
        """Classify artist as vocal/instrumental from bio keywords.

        Rules:
            - Short bios (< 200 chars) stay 'unknown'.
            - Any strong or medium vocal keyword → 'vocal'.
            - Only instrumental keywords, no vocal ones → 'instrumental'.
            - Otherwise → 'unknown'.
        """
        if not bio_content or len(bio_content) < 200:
            return
        text_lower = bio_content.lower()

        vocal_hits = sum(
            len(re.findall(p, text_lower))
            for p in LastFmService._VOCAL_STRONG_PATTERNS + LastFmService._VOCAL_MEDIUM_PATTERNS
        )
        instrumental_hits = sum(
            len(re.findall(p, text_lower))
            for p in LastFmService._INSTRUMENTAL_PATTERNS
        )

        if vocal_hits >= 1:
            is_vocalist = 'vocal'
        elif instrumental_hits >= 1:
            is_vocalist = 'instrumental'
        else:
            is_vocalist = 'unknown'

        db.execute(
            text("UPDATE artists SET is_vocalist = :v, updated_at = NOW() WHERE id = :id"),
            {"v": is_vocalist, "id": artist_id},
        )

    def _store_similar_artists(
        self, db: Session, artist_id, artist_name: str, similar_data: List[Dict[str, Any]],
        answered: bool = True,
    ) -> int:
        """Store Last.fm similar artists as edges, minting a phantom artist row
        (no media_files) for any not yet in the library — those become the
        out-of-catalog recommendations and accumulate enrichment to share.

        A credit of several names (feat./vs./pres./…) is split via
        detect_compound_type and each member becomes its own edge; a name
        MusicBrainz registers whole ("Boy Meets Girl") and '&'/',' duos
        stay whole — they are real entities with their own discography.

        A minted stub only becomes a similar-seed once a human completes a
        listen on it (backfill_similar's engagement gate), so expansion is
        linear in listening — no unconditional similar-of-similar cascade.
        `answered`: the list is Last.fm's answer, the artist's similars now
        (a refresh past the Worker's word, LASTFM-WORKER-2) — his edges it no
        longer gives go, their neighbours' rows stay; a verdict instead
        changes none.
        Returns the number of new edges stored.
        """
        from uuid_utils import artist_uuid
        from canon.split import detect_compound_type
        from transliterate import latinize
        from routers.settings import _read as _read_setting

        # The phantom layer is the owner's switch (discovery.phantom_layer),
        # never the hardware profile's. Off: edges are stored only between
        # artists that already exist; unknown similars are dropped instead
        # of minted (FK requires the row).
        mint_phantoms = bool(_read_setting("discovery.phantom_layer"))

        seed = str(artist_id)
        seen: set = set()   # sids already handled this batch — pending db.add()s
                            # aren't visible to the existence query, so without this
                            # a name that recurs (collab split, spelling variant)
                            # would double-insert and trip uq_similar_artists.
        stored_count = 0

        for similar in similar_data:
            raw_name = (similar.get("name") or "").strip()
            if not raw_name:
                continue
            match_score = similar.get("match", 0.0)

            detected = detect_compound_type(raw_name)
            names = detected[2] if detected else [raw_name]

            for name in names:
                name = name.strip()
                if not name:
                    continue
                sid = artist_uuid(name)
                if str(sid) == seed or sid in seen:
                    continue   # self-loop (chk_not_self_similar) or already this batch
                seen.add(sid)

                # Mint the phantom row if absent. id derives from normalize(name),
                # so a namesake collapses to the same bucket — intended.
                if mint_phantoms:
                    db.execute(text(
                        "INSERT INTO artists (id, name, name_latin) VALUES (:id, :name, :nl) "
                        "ON CONFLICT (id) DO NOTHING"
                    ), {"id": str(sid), "name": name, "nl": latinize(name)})
                elif not db.execute(text(
                    "SELECT 1 FROM artists WHERE id = :id"
                ), {"id": str(sid)}).first():
                    continue

                existing = db.query(SimilarArtist).filter(
                    SimilarArtist.artist_id == artist_id,
                    SimilarArtist.similar_artist_id == sid,
                    SimilarArtist.source == "lastfm",
                ).first()
                if existing:
                    if abs(float(existing.match_score) - match_score) > 0.0001:
                        existing.match_score = Decimal(str(match_score))
                else:
                    db.add(SimilarArtist(
                        artist_id=artist_id,
                        similar_artist_id=sid,
                        match_score=Decimal(str(match_score)),
                        source="lastfm",
                    ))
                    stored_count += 1

        if answered:
            db.execute(text("DELETE FROM similar_artists WHERE artist_id = :id AND source = 'lastfm' "
                            "AND similar_artist_id <> ALL(CAST(:kept AS uuid[]))"),
                       {"id": str(artist_id), "kept": sorted(str(s) for s in seen)})
        return stored_count

    def fetch_and_store_similar(self, db: Session, artist_id, artist_name: str) -> Dict[str, Any]:
        """Re-fetch ONLY Last.fm similar artists for a library artist and store
        them (minting phantoms, splitting collaborations), then stamp
        `last_similar_sync`. The backfill primitive: bio/tags are already cached,
        so this is a getSimilar-only call. Idempotent."""
        result = {"status": "success", "stored": 0}
        try:
            answer = _ask_worker(self.lane, "/v1/artist/similar", {"artist": asked_name(artist_name)})
            similar_data = [{"name": a["name"], "match": float(a["match"])} for a in answer["data"]["similar"]]
            until = kept_until(answer)
        except LastFmError as e:
            # Last.fm's verdict about this name — not found, or another
            # per-entity refusal (the road's own failures raised
            # SourceUnavailable). Nothing to store either way, and the stamp
            # below keeps the backfill from asking again; the expiry keeps a
            # refresh from asking before the verdict's own window ends.
            if self._is_genuine_not_found(e):
                result["status"] = "not_found"
            else:
                logger.warning("Last.fm error for the similars of artist %s: %s", artist_id, e)
                result["status"] = "error"
            similar_data = []
            until = None
        result["stored"] = self._store_similar_artists(db, artist_id, artist_name, similar_data,
                                                       answered=result["status"] == "success")
        db.execute(text("UPDATE artist_bios SET similar_expires_at = "
                        "coalesce(:at, now() + CAST(:verdict AS interval)) "
                        "WHERE artist_id = :id AND source = 'lastfm'"),
                   {"at": until, "verdict": VERDICT_KEPT.get(result["status"]), "id": str(artist_id)})
        # Stamped on every verdict, not only on a list: a dead name is asked once.
        db.execute(text("UPDATE artists SET last_similar_sync = NOW() WHERE id = :id"),
                   {"id": str(artist_id)})
        db.commit()
        return result

    def _store_artist_tags(
        self, db: Session, artist_id: int, artist_name: str, tags_data: List[Dict[str, Any]]
    ) -> int:
        """
        Store artist tags in normalized tags/artist_tags tables.
        Creates tag records as needed.

        Returns number of tags stored.
        """
        stored_count = 0

        # Track tag IDs processed in this batch to avoid duplicates in same transaction
        processed_tag_ids = set()
        kept = set()

        for tag_item in tags_data:
            raw_tag_name = tag_item.get("name")
            tag_weight = tag_item.get("count", 50)  # Default weight if missing

            if not raw_tag_name or not raw_tag_name.strip():
                continue

            # Split compound tags like "Rock/Pop/Indie" into separate tags
            sub_tags = [t.strip() for t in raw_tag_name.split("/") if t.strip()]
            if not sub_tags:
                continue

            for tag_name in sub_tags:
                # Truncate to 100 chars max
                tag_name = tag_name[:100]

                # Get or create tag (deterministic UUID PK)
                tid = tag_uuid(tag_name)

                tag = db.query(Tag).filter(Tag.id == tid).first()

                if not tag:
                    tag = Tag(id=tid, name=tag_name)
                    db.add(tag)
                    db.flush()
                    logger.debug(f"Created new tag: {tag_name} (ID: {tag.id})")
                kept.add(str(tag.id))

                # Check if we already processed this tag in current batch
                if tag.id in processed_tag_ids:
                    logger.debug(f"Skipping duplicate tag in batch: {artist_name} - {tag_name}")
                    continue

                # Check if artist_tag relationship already exists in database
                existing = db.query(ArtistTag).filter(
                    ArtistTag.artist_id == artist_id,
                    ArtistTag.tag_id == tag.id,
                    ArtistTag.source == "lastfm"
                ).first()

                if existing:
                    # Update weight if changed
                    if existing.weight != tag_weight:
                        existing.weight = tag_weight
                        logger.debug(f"Updated tag weight for {artist_name} - {tag_name}: {tag_weight}")
                else:
                    # Create new relationship
                    artist_tag = ArtistTag(
                        artist_id=artist_id,
                        tag_id=tag.id,
                        weight=tag_weight,
                        source="lastfm"
                    )
                    db.add(artist_tag)
                    processed_tag_ids.add(tag.id)  # Mark as processed
                    stored_count += 1
                    logger.debug(f"Added tag: {artist_name} - {tag_name} (weight: {tag_weight})")

        # The answer is the artist's tags now (a refresh past the Worker's
        # word, LASTFM-WORKER-2): what Last.fm no longer gives goes
        db.execute(text("DELETE FROM artist_tags WHERE artist_id = :id AND source = 'lastfm' "
                        "AND tag_id <> ALL(CAST(:kept AS uuid[]))"),
                   {"id": str(artist_id), "kept": sorted(kept)})
        return stored_count

    def _upsert_metadata(
        self,
        db: Session,
        entity_type: str,
        entity_id,
        source: str,
        metadata_type: str,
        data: Dict[str, Any],
        fetch_status: str = "success",
        error_message: Optional[str] = None,
    ):
        """Insert or update metadata record."""
        # entity_id column is Text — ensure we pass a string, not UUID object
        entity_id = str(entity_id)

        # Check if record exists
        existing = (
            db.query(ExternalMetadata)
            .filter_by(
                entity_type=entity_type,
                entity_id=entity_id,
                source=source,
                metadata_type=metadata_type,
            )
            .first()
        )

        if existing:
            existing.data = data
            existing.fetch_status = fetch_status
            existing.error_message = error_message
            # updated_at is when Last.fm was last asked — the planners' window
            # (sql_queries.NEGATIVE_CACHE_WINDOW). A verdict of the
            # same words changes no other value, so without this the ORM sends
            # no UPDATE, the table's trigger never runs, and an expired
            # not-found was asked again on every pass (B-176)
            existing.updated_at = func.now()
        else:
            # Insert
            record = ExternalMetadata(
                entity_type=entity_type,
                entity_id=entity_id,
                source=source,
                metadata_type=metadata_type,
                data=data,
                fetch_status=fetch_status,
                error_message=error_message,
            )
            db.add(record)

    @staticmethod
    def _answered(db: Session, artist_id) -> bool:
        """Last.fm gave its word on the artist's name: the mark that his
        stored answers were asked under another spelling (`reask`,
        lastfm_folded_ask_v1) is spent. True when he had one."""
        return db.execute(text(
            "DELETE FROM external_metadata WHERE entity_type = 'artist' AND entity_id = :id "
            "AND source = 'lastfm' AND metadata_type = 'reask'"), {"id": str(artist_id)}).rowcount > 0

    def _info_by_mbid(self, db: Session, artist_id, artist_name: str
                      ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """B-407's second ask, where the name's page is found but empty: the
        page of the artist's one MBID, when MusicBrainz names him otherwise
        than we do beyond case and typography (a tag's spelling the canon
        kept: "Lil' Jon & …" against MB's "Lil Jon & …"). Last.fm answers an
        MBID with the page that claims it, else with MB's name's page — a
        namesake's as easily (measured 2026-12-11) — so the answer is taken
        only when its MBID is ours and it has a bio. Never by the AI
        canon's MBID: what the bio derives (is_vocalist) travels, and a fact
        read through a judgment is the judgment in another form (B-433).
        Returns (asked, the getInfo fields to store or None)."""
        rows = db.execute(text(
            "SELECT mbid::text AS mbid, name, confidence::text AS confidence "
            "FROM artist_mbids WHERE artist_id = :id LIMIT 2"),
            {"id": str(artist_id)}).fetchall()
        if len(rows) != 1 or rows[0].name is None or rows[0].confidence == "ai":
            return False, None
        mbid, mb_name = rows[0].mbid, rows[0].name
        if asked_name(mb_name).casefold() == asked_name(artist_name).casefold():
            return False, None
        try:
            info = _artist_info(_ask_worker(self.lane, "/v1/artist/info", {"mbid": mbid})["data"])
        except LastFmError as e:
            # Last.fm's word that the MBID is no page of its own: the name's
            # answer stands
            logger.debug("Last.fm has no page by MBID %s of artist %s: %s", mbid, artist_id, e)
            return True, None
        if (info["mbid"] or "").lower() != mbid or not bio_text(info["bio"]["summary"],
                                                              info["bio"]["content"]):
            return True, None
        logger.info("Last.fm: the bio of artist %s came by his MBID", artist_id)
        return True, {"bio": info["bio"], "stats": info["stats"], "lastfm_mbid": info["mbid"]}

    def enrich_artist(
        self, db: Session, artist_id: int, artist_name: str, parts: Tuple[str, ...],
    ) -> Dict[str, Any]:
        """
        Fetch the `parts` of Last.fm's answer for an artist (ARTIST_PARTS)
        and store them: what the top set's fill and an opened page find
        lacking (sql_queries.ARTIST_LASTFM_LACKS), or getInfo alone, the bio,
        for Now Playing and the queue's next item. A bio fetched without the
        tags, of an artist who has none, leaves an `info` row in
        external_metadata, so they still come when his page opens or he
        enters the top set; a fetch of the tags removes it. Last.fm's word on
        the bio's ask (an answer, a not-found, an error code) spends his
        `reask` mark; the road's failure keeps it. A found page with no bio
        may take a second ask, by his MBID (_info_by_mbid: `by_mbid`).

        Returns summary dict with status and stored flags.
        """
        logger.info("Enriching artist %s: %s", artist_id, ", ".join(parts))

        try:
            data = self.get_artist_info(artist_name, parts)
            by_mbid = False
            if data is not None and data["bio"] is not None and not bio_text(
                    data["bio"]["summary"], data["bio"]["content"]):
                by_mbid, better = self._info_by_mbid(db, artist_id, artist_name)
                if better is not None:
                    data.update(better)

            if data is None:
                if "info" in parts:
                    self._answered(db, artist_id)
                # Not found: its window stands for the full fetch too, or
                # an opened page would ask past it
                db.execute(text(
                    "DELETE FROM external_metadata WHERE entity_type = 'artist' "
                    "AND entity_id = :id AND source = 'lastfm' AND metadata_type = 'info'"),
                    {"id": str(artist_id)})
                self._upsert_metadata(
                    db,
                    entity_type="artist",
                    entity_id=artist_id,
                    source="lastfm",
                    metadata_type="bio",
                    data={},
                    fetch_status="not_found",
                    error_message="Artist not found on Last.fm",
                )
                db.commit()
                return {
                    "status": "not_found",
                    "artist_id": artist_id,
                    "artist_name": artist_name,
                    "stored": {},
                }

            reasked = "info" in parts and self._answered(db, artist_id)
            if "tags" in parts:
                db.execute(text(
                    "DELETE FROM external_metadata WHERE entity_type = 'artist' "
                    "AND entity_id = :id AND source = 'lastfm' AND metadata_type = 'info'"),
                    {"id": str(artist_id)})
            elif "info" in parts and (reasked or db.execute(text(
                    "SELECT NOT EXISTS (SELECT 1 FROM artist_tags WHERE artist_id = :id "
                    "AND source = 'lastfm')"), {"id": str(artist_id)}).scalar()):
                # A re-ask's tags are the old spelling's page's: owed as well
                self._upsert_metadata(db, entity_type="artist", entity_id=artist_id,
                                      source="lastfm", metadata_type="info",
                                      data={"bio_only": True})
            # Store bio/tags/similar in normalized tables
            stored = self.store_artist_metadata(db, artist_id, artist_name, data)

            return {
                "status": "success",
                "artist_id": artist_id,
                "artist_name": artist_name,
                "stored": stored,
                "by_mbid": by_mbid,
                "tags_count": len(data["tags"] or []),
                "similar_count": len(data["similar"] or []),
            }

        except SourceUnavailable as e:
            # Not a statement about this artist: no marker, and a status
            # that ends the batch.
            db.rollback()
            return {
                "status": "unavailable",
                "budget_spent": isinstance(e, BudgetSpent),
                "artist_id": artist_id,
                "artist_name": artist_name,
                "error": str(e),
            }
        except LastFmError as e:
            # Last.fm's verdict about this name (status 6 was answered as
            # not_found above). Cached so the planner backs off for the
            # window.
            logger.warning("Last.fm error for artist %s: %s", artist_id, e)
            db.rollback()
            if "info" in parts:
                self._answered(db, artist_id)
            self._upsert_metadata(
                db,
                entity_type="artist",
                entity_id=artist_id,
                source="lastfm",
                metadata_type="bio",
                data={},
                fetch_status="error",
                error_message=str(e)[:500],
            )
            db.commit()
            return {
                "status": "error",
                "artist_id": artist_id,
                "artist_name": artist_name,
                "error": str(e),
            }
        except Exception as e:
            # Ours (see the taxonomy at the top): logged with its trace,
            # registered for this process, never cached.
            logger.error(f"Enriching artist {artist_id} failed in our code: {e}",
                         exc_info=True)
            db.rollback()
            note_internal_failure("artist", artist_id)
            return {
                "status": "error",
                "artist_id": artist_id,
                "artist_name": artist_name,
                "error": str(e),
            }

    def get_tag_info(self, tag_name: str) -> Optional[Dict[str, Any]]:
        """
        Fetch tag/genre info from Last.fm.

        Returns dict with:
        - summary: Short description
        - content: Full wiki text
        - url: Last.fm tag page URL
        """
        try:
            answer = _ask_worker(self.lane, "/v1/tag/info", {"tag": tag_name})
        except LastFmError as e:
            if self._is_genuine_not_found(e):
                logger.debug("Tag not found on Last.fm: %s", tag_name)
                return None
            raise
        data = answer["data"]
        wiki = data.get("wiki") or {}
        summary, content = wiki.get("summary") or None, wiki.get("content") or None
        if not summary and not content:
            return None
        return {"summary": summary, "content": content, "url": web_address(data.get("url")),
                "expires_at": kept_until(answer)}

    def enrich_genre(self, db: Session, genre_id: int, genre_name: str) -> Dict[str, Any]:
        """
        Fetch Last.fm data for a genre/tag and store in normalized genre_descriptions table.

        Returns summary dict with status.
        """
        logger.info("Enriching genre %s", genre_id)

        try:
            data = self.get_tag_info(genre_name)

            if data is None:
                # No wiki (or no such tag): marked here, not by the caller,
                # so every batch — background or CLI — stops asking.
                logger.info("Genre %s not found on Last.fm", genre_id)
                self._upsert_metadata(
                    db,
                    entity_type="genre",
                    entity_id=genre_id,
                    source="lastfm",
                    metadata_type="description",
                    data={},
                    fetch_status="not_found",
                    error_message="No wiki on Last.fm",
                )
                db.commit()
                return {
                    "status": "not_found",
                    "genre_id": genre_id,
                    "genre_name": genre_name,
                }

            # Store in normalized table
            existing = db.query(GenreDescription).filter(
                GenreDescription.genre_id == genre_id,
                GenreDescription.source == "lastfm"
            ).first()

            if existing:
                # Update existing; its vectors keep the replaced text's digest
                pin_genre_digests(db, [str(genre_id)])
                existing.summary = data.get("summary")
                existing.content = data.get("content")
                existing.url = data.get("url")
                existing.expires_at = data["expires_at"]
                logger.debug(f"Updated description for genre {genre_id} ({genre_name})")
            else:
                # Create new
                description = GenreDescription(
                    genre_id=genre_id,
                    source="lastfm",
                    summary=data.get("summary"),
                    content=data.get("content"),
                    url=data.get("url"),
                    expires_at=data["expires_at"],
                )
                db.add(description)
                logger.debug(f"Created description for genre {genre_id} ({genre_name})")

            db.commit()

            return {
                "status": "success",
                "genre_id": genre_id,
                "genre_name": genre_name,
                "has_description": bool(data.get("summary") or data.get("content")),
                "summary_length": len(data.get("summary") or ""),
                "content_length": len(data.get("content") or ""),
            }

        except SourceUnavailable as e:
            db.rollback()
            return {
                "status": "unavailable",
                "budget_spent": isinstance(e, BudgetSpent),
                "genre_id": genre_id,
                "genre_name": genre_name,
                "error": str(e),
            }
        except LastFmError as e:
            logger.warning("Last.fm error for genre %s: %s", genre_id, e)
            db.rollback()
            self._upsert_metadata(
                db,
                entity_type="genre",
                entity_id=genre_id,
                source="lastfm",
                metadata_type="description",
                data={},
                fetch_status="error",
                error_message=str(e)[:500],
            )
            db.commit()
            return {
                "status": "error",
                "genre_id": genre_id,
                "genre_name": genre_name,
                "error": str(e),
            }
        except Exception as e:
            logger.error(f"Enriching genre {genre_id} failed in our code: {e}",
                         exc_info=True)
            db.rollback()
            note_internal_failure("genre", genre_id)
            return {
                "status": "error",
                "genre_id": genre_id,
                "genre_name": genre_name,
                "error": str(e),
            }


# --- On request: what a person is shown (LASTFM-LAZY-1) ----------------------
# Outside the top set nothing is fetched ahead: an artist's Last.fm data is
# asked when a person is shown him, through the PERSON lane (an opened page's
# through PAGE, which tells the Worker a person waits), and its arrival
# reaches his open page over /api/events ('artist' with his id, routers/artists
# .wake_artist_clients), which re-reads its own snapshot.
#   - an opened artist page: whichever of the three calls he still lacks
#     (sql_queries.ARTIST_LASTFM_LACKS) — the person's explicit interest,
#     the full set, each call counted;
#   - Now Playing and the queue's next item: getInfo alone, the bio, where
#     it is due — a show the person did not ask for;
#   - an opened genre page: its one tag.getInfo, where its text is due.
# Each at most once a day in a process (a failure that leaves no marker would
# otherwise ask again at every re-read of the page; an answer is kept a day
# at least, kept_until, so a day later a page past the Worker's word on it
# asks again), unless the node's share refused it: then the page's re-read
# asks again within what is left, or says the text comes later (the Worker's
# word on when its share frees).
#
# One fetch at a time per ENTITY, whoever asks: a page, playback or the
# background's top-set steps (`claim`/`release`). Two fetches of one artist
# would store his rows from two sessions at once and pay twice; one that
# finds him in flight waits for its end — a page says "pending", and the
# end's wake has it re-read and ask for what it still lacks (a page opened
# during a bio-only fetch takes the full set then).
_ask_lock = threading.Lock()
_asking: set = set()          # entities in flight: ("artist" | "genre", id)
_asked: Dict[tuple, float] = {}   # (kind, id) → when this process asked it (monotonic)


def _asked_lately(key: tuple) -> bool:
    at = _asked.get(key)
    return at is not None and time.monotonic() - at < _KEEP_MIN.total_seconds()


def claim(entity: tuple) -> bool:
    """Take `entity` for a fetch; False when one is in flight."""
    with _ask_lock:
        if entity in _asking:
            return False
        _asking.add(entity)
        return True


def release(entity: tuple) -> None:
    """The fetch of `entity` ended: its open page re-reads."""
    with _ask_lock:
        _asking.discard(entity)
    from routers.artists import wake_artist_clients
    wake_artist_clients([entity[1]])


# Last.fm's artist calls, in the order a short budget takes them
ARTIST_PARTS = ("info", "tags", "similar")
_ARTIST_LACKS = f"""SELECT * FROM (SELECT {ARTIST_LASTFM_LACKS} FROM artists a
                                    WHERE a.id = %(id)s::uuid) lacks
                    WHERE lacks.info OR lacks.tags OR lacks.similar"""
_ARTIST_BIO_DUE = f"SELECT 1 AS x FROM artists a WHERE a.id = %(id)s::uuid AND {ARTIST_BIO_DUE}"
_GENRE_DUE = f"SELECT 1 AS x FROM genres g WHERE g.id = %(id)s::uuid AND {GENRE_TEXT_DUE}"


def _ask(key: tuple, due_sql: str, entity_id: str, fetch: Callable[[dict], str],
         what: str) -> Optional[str]:
    """Start `fetch` (given `due_sql`'s row) for one shown entity: "pending" while it (or another
    fetch of the entity) is on its way, "later" when it is due and the node's
    share is spent (nothing asked, nothing marked), None when there is
    nothing to ask — or no road to ask it by (no birth certificate, the
    cooldown)."""
    from api_cooldown import cooling_down
    from db_pool import db_query_one
    entity = (key[0] if key[0] == "genre" else "artist", entity_id)
    with _ask_lock:
        if entity in _asking:
            return "pending"
        if _asked_lately(key):
            return None
    if cooling_down("lastfm") or not available():
        return None
    due = db_query_one(due_sql, {"id": entity_id})
    if due is None:
        return None
    left = budget_left(PERSON)
    if left is not None and left < 1:
        return "later"
    with _ask_lock:
        if entity in _asking:
            return "pending"
        if _asked_lately(key):
            return None
        _asked[key] = time.monotonic()
        _asking.add(entity)

    def run() -> None:
        try:
            status = fetch(due)
            logger.info("%s: Last.fm %s", what, status)
            # Settings › Library's Last.fm row counts what it stored
            import library_counts
            library_counts.moved()
            if status == "budget_spent":
                # The share, not the source, refused it: the page's re-read
                # asks within what is left, or says the text comes later
                with _ask_lock:
                    _asked.pop(key, None)
        except Exception:
            logger.error("%s: the Last.fm fetch failed", what, exc_info=True)
        finally:
            release(entity)

    threading.Thread(target=run, daemon=True, name="lastfm-ask").start()
    return "pending"


def _status(result: Dict[str, Any]) -> str:
    return "budget_spent" if result.get("budget_spent") else result["status"]


def _enrich(artist_id: str, name: str, parts: Tuple[str, ...], lane: Lane) -> str:
    from database import get_db_context
    with get_db_context() as db:
        return _status(LastFmService(lane).enrich_artist(db, artist_id, name, parts))


# A person opened the page: what it shows is kept 30 days from that day,
# whoever else engages the artist or the genre (lastfm_layer.keep_to_cap). At
# most one write a day; read again after a fetch, whose row may be new.
_OPENED = {
    "artist": """UPDATE artist_bios SET opened_at = now()
                  WHERE artist_id = %(id)s::uuid AND source = 'lastfm'
                    AND (opened_at IS NULL OR opened_at < now() - INTERVAL '1 day')""",
    "genre": """UPDATE genre_descriptions SET opened_at = now()
                 WHERE genre_id = %(id)s::uuid AND source = 'lastfm'
                   AND (opened_at IS NULL OR opened_at < now() - INTERVAL '1 day')""",
}


def _opened(kind: str, entity_id: str) -> None:
    from db_pool import db_execute
    db_execute(_OPENED[kind], {"id": entity_id})


def ask_page(artist_id: str, name: str) -> Optional[str]:
    """An opened artist page (see above): the calls he lacks, as many as
    the node's share has left, in ARTIST_PARTS' order — the rest stays
    lacking for a page opened once the share frees."""
    def fetch(lacks: dict) -> str:
        owed = tuple(p for p in ARTIST_PARTS if lacks[p])
        left = budget_left(PERSON)
        parts = owed if left is None else owed[:left]
        status = _enrich(artist_id, name, parts, PAGE) if parts else "budget_spent"
        _opened("artist", artist_id)
        # a fetch the share cut short is not the page's done: a page opened
        # once it frees asks for the rest
        return "budget_spent" if status == "success" and len(parts) < len(owed) else status
    _opened("artist", artist_id)
    return _ask(("page", artist_id), _ARTIST_LACKS, artist_id, fetch, f"Opened page of artist {artist_id}")


def ask_shown(artist_id: str, name: str) -> Optional[str]:
    """An artist Now Playing or the queue's next item shows: his bio."""
    return _ask(("shown", artist_id), _ARTIST_BIO_DUE, artist_id,
                lambda due: _enrich(artist_id, name, ("info",), PERSON), f"Playing artist {artist_id}")


def ask_genre(genre_id: str, name: str) -> Optional[str]:
    """An opened genre page: its text."""
    def fetch(due: dict) -> str:
        from database import get_db_context
        with get_db_context() as db:
            status = _status(LastFmService(PAGE).enrich_genre(db, genre_id, name))
        _opened("genre", genre_id)
        return status
    _opened("genre", genre_id)
    return _ask(("genre", genre_id), _GENRE_DUE, genre_id, fetch, f"Opened genre {genre_id}")


def ask_for_tracks(track_ids: List[str]) -> None:
    """The primary artists of the tracks playback shows (the playing one,
    the next), asked off the caller's thread: the status thread calls it."""
    if not track_ids or not available():
        return

    def run() -> None:
        from db_pool import db_query
        for row in db_query("""
                SELECT DISTINCT a.id::text AS id, a.name FROM track_artists ta
                  JOIN artists a ON a.id = ta.artist_id
                 WHERE ta.track_id = ANY(%(t)s::uuid[]) AND ta.role = 'primary'""",
                            {"t": track_ids}):
            ask_shown(row["id"], row["name"])
    threading.Thread(target=run, daemon=True, name="lastfm-shown").start()


def backfill_similar(limit: Optional[int] = None,
                     cancel_flag: Optional[Callable[[], bool]] = None) -> Dict[str, int]:
    """Fetch Last.fm similars for the TOP SET's artists that never had them
    (sql_queries.LASTFM_TOP_SET): one whose bio a page or playback fetched
    before he entered it.

    In random order (since 2026-11-14): after an imported history the queue
    is the history's artists, and their stubs minted in the order of the
    owner's latest listens would enter the MB slice stream's pool in it. One
    commit per artist for resumability; incremental + idempotent.

    Every row counted in ``processed`` left the queue — stamped, or registered
    as this process's own failure (internal_failures). An unavailable source,
    or the background's part of the node's share spent, ends the batch
    (``unavailable``) with the row unstamped for the next pass.
    """
    from database import get_db_context

    svc = LastFmService(BACKGROUND)
    lim = "LIMIT :lim" if limit else ""
    sql = text(f"""
        SELECT a.id, a.name
        FROM artists a
        WHERE a.id IN (SELECT artist_id FROM ({LASTFM_TOP_SET}) top)
        AND a.last_similar_sync IS NULL
        AND a.id <> ALL(CAST(:skip AS uuid[]))
        ORDER BY random()
        {lim}
    """)
    params: Dict[str, Any] = {"skip": internal_failures("artist")}
    if limit:
        params["lim"] = limit
    stats = {"processed": 0, "stored": 0, "not_found": 0, "errors": 0}
    with get_db_context() as db:
        rows = db.execute(sql, params).fetchall()
    logger.info(f"backfill_similar: {len(rows)} top-set artists queued")
    for row in rows:
        if cancel_flag and cancel_flag():
            break
        entity = ("artist", str(row.id))
        if not claim(entity):
            continue            # a page's fetch of him is on its way
        try:
            with get_db_context() as db:
                # read under his claim: a page may have fetched him since
                if db.execute(text("SELECT last_similar_sync IS NOT NULL FROM artists "
                                   "WHERE id = :id"), {"id": row.id}).scalar():
                    continue
                r = svc.fetch_and_store_similar(db, row.id, row.name)
        except SourceUnavailable:
            logger.info("backfill_similar: Last.fm unavailable — ending batch")
            stats["unavailable"] = True
            break
        except Exception as e:
            stats["errors"] += 1
            note_internal_failure("artist", row.id)
            logger.error(f"backfill_similar failed for artist {row.id} in our code: {e}",
                         exc_info=True)
        else:
            stats["stored"] += r["stored"]
            if r["status"] == "not_found":
                stats["not_found"] += 1
        finally:
            release(entity)
        stats["processed"] += 1
    return stats
