"""
Last.fm API integration for Sautium.
Fetches artist bios, tags, and similar artists, storing in external_metadata table.
"""

import logging
import re
import threading
import time
import uuid
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from xml.dom.minidom import Document

import pylast

import api_cooldown
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from decimal import Decimal

from config import settings
from desktop import tls_trust
from sql_queries import ARTIST_BIO_DUE, ARTIST_LASTFM_LACKS, GENRE_TEXT_DUE, LASTFM_TOP_SET
from models import (
    ExternalMetadata, Artist, SimilarArtist, Genre, GenreDescription,
    ArtistBio, Tag, ArtistTag, Album, TrackArtist
)
from uuid_utils import tag_uuid

logger = logging.getLogger(__name__)

# One pace for every Last.fm request this process makes — enrichment,
# scrobbles, the history import, the authorization flow. pylast's own limiter lives on
# each network object (every LastFmService built its own, so parallel callers
# never saw each other), holds no lock, and stamps the time BEFORE its sleep,
# so back-to-back calls left in pairs. The lock is held through the sleep,
# which is what queues the callers onto the pace. It spaces the STARTS, so
# any 300 s holds at most 501 of them (1.67 req/s): under the API terms' 4.4,
# an average of two a second over any rolling five minutes, with room for the
# network to bunch arrivals — 0.5 s would already allow 601.
_PACE_S = 0.6

# pylast builds every request's client with its module's SSL_CONTEXT, read at
# the call — made at its import from the default context, which on a fresh
# Windows trusts only the roots the machine's store has cached (B-250). One
# context for every request, the module's: their starts are a pace apart, and
# two that overlap wait for each other's handshake (truststore holds its lock
# across one), within pylast's 5 s connect timeout.
pylast.SSL_CONTEXT = tls_trust.context()
_pace_lock = threading.Lock()
_last_call = 0.0

# The node's own budget under the shipped key (LASTFM-LAZY-1, the owner's
# word of 2026-12-09): Last.fm's terms (4.4) cap the whole network — every
# node asks with the one key — at 50 000 requests a calendar month, so a node
# makes at most MONTHLY_BUDGET of them, counted per UTC month in
# `lastfm_calls`. The background stops at BACKGROUND_CEILING of the month's
# total, so a page opened late in the month is still answered.
MONTHLY_BUDGET = 500
BACKGROUND_CEILING = MONTHLY_BUDGET * 7 // 10


class Lane(NamedTuple):
    """Who a request is for. `ledger`: its row in `lastfm_calls`, None for a
    request outside the budget; `rank`: its place in the pace — a caller
    goes to the next slot only while no caller of a lower rank waits;
    `ceiling`: the month's total (every lane's) at which it makes no more
    requests, None for one the budget counts but never refuses."""
    ledger: Optional[str]
    rank: int
    ceiling: Optional[int]


# A person is looking: an artist or genre page, Now Playing, the queue's
# next item.
PERSON = Lane("person", 0, MONTHLY_BUDGET)
# The person connecting their account: counted, never refused — one
# request, their own act.
CONNECT = Lane("person", 0, None)
# The person's history import: asked for by them, so ahead of the top set's
# fill, but a long walk — the background's share, and it pauses at its end.
HISTORY = Lane("background", 1, BACKGROUND_CEILING)
# The background loop's steps: the top set, ahead of anyone asking.
BACKGROUND = Lane("background", 2, BACKGROUND_CEILING)
# THE BUDGET'S BOUNDARY. The person's own listening reported to Last.fm —
# the scrobble and the now-playing — is outside the node's budget (the
# owner's reading, 2026-12-09): paced as every request is, never counted,
# never refused by it. Nothing else may use this lane.
SCROBBLE = Lane(None, 0, None)


_turn = threading.Condition()
_waiting = [0, 0, 0]          # callers waiting for a slot, by Lane.rank
_said_spent: set = set()


def _month_sql(alias: str = "") -> str:
    return f"{alias}month = date_trunc('month', now() AT TIME ZONE 'UTC')::date"


def _count(lane: Lane) -> date:
    """Reserve one request of `lane` in this month's ledger and return the
    month, or BudgetSpent when the month's total has reached the lane's
    ceiling. Read and written in one statement, under the pace lock: the
    backend process is the only one that asks Last.fm (LASTFM-PACE-1), so
    nothing else counts between.

    Taken before the request, not at its answer: the pace spaces only the
    starts, and a request may wait up to 25 s for its answer (pylast's
    timeouts), so dozens can be in flight at once — counted at their
    answers, they would all pass a ceiling they were checked against
    together. A request that never reached Last.fm gives its unit back
    (_give_back); one that did, answered or not, keeps it: what Last.fm
    received is what its terms (4.4) count."""
    from db_pool import db_execute
    row = db_execute(f"""
        WITH spent AS (SELECT coalesce(sum(calls), 0) AS n FROM lastfm_calls WHERE {_month_sql()})
        INSERT INTO lastfm_calls (month, lane, calls)
        SELECT date_trunc('month', now() AT TIME ZONE 'UTC')::date, %(lane)s::lastfm_lane, 1
          FROM spent WHERE %(ceiling)s::int IS NULL OR spent.n < %(ceiling)s::int
        ON CONFLICT (month, lane) DO UPDATE SET calls = lastfm_calls.calls + 1
        RETURNING month""", {"lane": lane.ledger, "ceiling": lane.ceiling})
    if row is not None:
        return row["month"]
    said = (datetime.now(timezone.utc).strftime("%Y-%m"), lane.ledger)
    if said not in _said_spent:
        _said_spent.add(said)
        if lane.ceiling >= MONTHLY_BUDGET:
            logger.info("Last.fm: this month's %d requests are spent; "
                        "the rest waits for the 1st", MONTHLY_BUDGET)
        else:
            logger.debug("Last.fm: the %s lane's share of this month is spent", lane.ledger)
    raise BudgetSpent(f"Last.fm budget spent for {lane.ledger} this month")


def month_spent() -> int:
    """This month's requests under the budget, every lane's."""
    from db_pool import db_query_one
    return int(db_query_one(f"SELECT coalesce(sum(calls), 0) AS n FROM lastfm_calls "
                            f"WHERE {_month_sql()}")["n"])


def budget_left(lane: Lane) -> int:
    """How many requests `lane` may still make this month."""
    return max(0, lane.ceiling - month_spent())


class _Held(threading.local):
    """The unit (month, ledger) the last slot of this thread reserved: the
    request pylast sends right after the slot, on the same thread, is the
    one it is for. None for a slot outside the budget or one it refused."""
    unit: Optional[Tuple[date, str]] = None


_held = _Held()


def _give_back() -> None:
    """The request this thread's last slot reserved never reached Last.fm
    (no connection opened): its unit goes back to the month it was taken
    from, not the month it failed in — a request begun before midnight of
    the 1st was counted in the month that ended. Called only by _with_retry
    for the NetworkError of the request that slot let through, which a
    counted lane's slot reserved: pylast raises one solely from its send,
    right after the slot (_delay_call)."""
    from db_pool import db_execute
    (month, ledger), _held.unit = _held.unit, None
    db_execute("UPDATE lastfm_calls SET calls = calls - 1 "
               "WHERE month = %(month)s AND lane = %(lane)s::lastfm_lane",
               {"month": month, "lane": ledger})


def _stamp(lane: Lane) -> None:
    """The slot itself, under the pace lock, held through the sleep: that is
    what queues the callers onto the pace. A counted request is reserved
    after its wait, before its stamp — one the budget refuses takes no
    slot."""
    global _last_call
    wait = _last_call + _PACE_S - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _held.unit = None
    if lane.ledger is not None:
        _held.unit = (_count(lane), lane.ledger)
    _last_call = time.monotonic()


def _take_slot(lane: Lane) -> None:
    """The next slot goes to the lowest rank waiting: a caller goes to the
    pace lock only while no caller of a lower rank waits, and steps back if
    one came meanwhile — so a person waits at most for the slot already
    given (one pace), never behind the history's walk or the background's
    drain."""
    with _turn:
        _waiting[lane.rank] += 1
    try:
        while True:
            with _turn:
                while any(_waiting[:lane.rank]):
                    _turn.wait()
            with _pace_lock:
                if any(_waiting[:lane.rank]):
                    continue
                _stamp(lane)
                return
    finally:
        with _turn:
            _waiting[lane.rank] -= 1
            _turn.notify_all()


class _PacedNetwork(pylast.LastFMNetwork):
    """pylast calls `_delay_call` before every request once `limit_rate` is
    set (`_Request._download_response`); this one waits for the process-wide
    slot of its lane instead of the instance's own clock."""

    def __init__(self, lane: Lane, **kwargs):
        super().__init__(**kwargs)
        self.lane = lane
        self.limit_rate = True

    def _delay_call(self) -> None:
        _take_slot(self.lane)


def lastfm_network(lane: Lane, session_key: str = "", username: str = "") -> pylast.LastFMNetwork:
    """The only way this codebase builds a Last.fm network: behind the pace,
    in `lane`, signing every call when a session key is given."""
    return _PacedNetwork(lane, api_key=settings.lastfm_api_key,
                         api_secret=settings.lastfm_api_secret,
                         session_key=session_key or "", username=username or "")


# A failed fetch means one of three things, and each has its own handling —
# reading them as one "error" is how a ban once marked thirty innocent
# artists per pass, and how one bug of ours held a queue for weeks.
#
#   1. The SOURCE'S VERDICT about the entity: a pylast.WSError that reaches
#      the caller — status 6 (not found) or another per-entity refusal.
#      Cached in external_metadata so the planner backs off for the window
#      (not_found 90 days, error 7 days).
#   2. The SOURCE IS UNAVAILABLE to us: a transport failure, a 5xx, its own
#      "offline / try again" statuses, or a refusal — the rate limit (29),
#      a dead key, an HTML challenge page instead of XML. _with_retry turns
#      these into SourceUnavailable (SourceRefused for the refusals, which
#      also arm the persistent cooldown). Says nothing about the entity:
#      the batch ends, the entity stays unmarked, the next pass retries.
#      An attempt whose connection never opened — no route, no name, a
#      refused or failed handshake — never reached Last.fm: it costs the
#      budget nothing (_give_back), and when the last retry finds the route
#      still down the cooldown is armed for its first window (never
#      escalated): an outage spends nothing, and pages, passes and the
#      history import stop asking until that window ends (B-341). The
#      person's scrobbles heed a refusal alone (playback/tracker).
#   3. OUR OWN FAILURE: anything else — a UniqueViolation, a value too
#      long, a TypeError. Nothing here is a statement about the artist, and
#      recording it as a verdict turned a transient bug into permanent
#      data loss: measured on the master before this existed, 26 of 49
#      cached "errors" were our own database errors, one captioned
#      "(transient)" and five months old. Never cached. But the same code
#      fed the same row fails the same way, and an unmarked row is
#      re-selected at the head of every pass — so it is registered here
#      (internal_failures) and skipped until this process is replaced,
#      because a fix is a restart.

class SourceUnavailable(Exception):
    """Last.fm gave no answer about the entity asked for, and every retry
    in _with_retry failed. Callers end the batch and leave the entity
    unmarked; the loop's interval is the backoff — the cooldown's window
    when the last attempt never reached Last.fm."""


class BudgetSpent(SourceUnavailable):
    """The node's own budget for the lane is spent this month (_count): no
    request was made. Every caller's "unavailable" path holds — the batch
    ends, nothing is marked, no cooldown — and the month's first ask takes it
    up again."""


class SourceRefused(SourceUnavailable):
    """The refusal variant — rate limit (29), invalid or suspended key
    (10, 26), or a non-API answer such as an HTML challenge page — and the
    persistent 'lastfm' cooldown has been armed (api_cooldown)."""


_REFUSED_STATUSES = {"29", "10", "26"}
# 8 "operation failed, try again", 11 "service offline", 16 "temporary
# error"; pylast reports an HTTP 5xx as a WSError carrying the HTTP code.
_TRANSIENT_STATUSES = {"8", "11", "16", "500", "502", "503", "504"}
# The connection never opened, so the request never left: the name did not
# resolve, there was no route, the connection was refused, the TLS
# handshake failed or timed out, a proxy would not open the tunnel (pylast
# opens a fresh connection for every request, so none of these follows a
# request already sent). A read timeout or a reset comes after the request
# went out and may have been served: it counts. The classes are those of
# the HTTP library pylast's one request path raises from (httpx2 under
# pylast 7), wrapped in its NetworkError; tests/test_lastfm_ledger_db.py
# fails if a refused connection stops reading as one.
_UNSENT = (pylast.httpx.ConnectError, pylast.httpx.ConnectTimeout, pylast.httpx.ProxyError)


def _failure_class(exc: BaseException) -> Optional[str]:
    """'refused', 'transient' or 'unreachable' (_UNSENT: the request never
    left) for a failure of the source; None for its verdict about the
    entity (any other WSError) and for our own errors — neither is
    retried."""
    if isinstance(exc, pylast.NetworkError) and isinstance(exc.underlying_error, _UNSENT):
        return "unreachable"
    if isinstance(exc, pylast.WSError):
        status = str(exc.status)
        if status in _REFUSED_STATUSES:
            return "refused"
        if status in _TRANSIENT_STATUSES:
            return "transient"
        return None
    if isinstance(exc, pylast.MalformedResponseError):
        return "refused"
    if isinstance(exc, (pylast.NetworkError, ConnectionError, TimeoutError, OSError)):
        return "transient"
    return None


# Entities this process's own code failed on, by entity type ('artist',
# 'genre'). Read by every candidate query as an exclusion list; forgotten
# with the process.
_internal_failures: Dict[str, set] = {}


def note_internal_failure(entity_type: str, entity_id) -> None:
    _internal_failures.setdefault(entity_type, set()).add(str(entity_id))


def internal_failures(entity_type: str) -> List[str]:
    """For `<> ALL(CAST(:skip AS uuid[]))` in a candidate query."""
    return sorted(_internal_failures.get(entity_type, ()))


def _first_text(doc: Document, tag: str) -> Optional[str]:
    """Text of the first `tag` element (pylast's own reading: the artist's
    fields come before the similar-artist block in getInfo), or None."""
    nodes = doc.getElementsByTagName(tag)
    if not nodes or nodes[0].firstChild is None:
        return None
    return nodes[0].firstChild.wholeText.strip() or None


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


def _artist_info(doc: Document) -> Dict[str, Any]:
    """The fields enrichment keeps from one artist.getInfo answer."""
    return {
        "bio": {"summary": _first_text(doc, "summary"),
                "content": _first_text(doc, "content")},
        "stats": {"listeners": int(_first_text(doc, "listeners") or 0),
                  "playcount": int(_first_text(doc, "playcount") or 0)},
        # Last.fm's canonical MBID for this name — disambiguates namesakes
        # (one display name → several real MB artists).
        "mbid": _first_text(doc, "mbid"),
    }


# A scrobble's strings are stored while it waits for the canon; the columns
# they land in are bounded like every other name in the schema.
_SCROBBLE_TEXT_MAX = 500


def _uuid_or_none(value: str) -> Optional[str]:
    try:
        return str(uuid.UUID(value)) if value else None
    except ValueError:
        return None


def _recent_tracks(doc: Document) -> Dict[str, Any]:
    """One user.getRecentTracks page: the range's total and its dated
    scrobbles, newest first. The now-playing item carries no date and is not a
    scrobble. The MBIDs are Last.fm's own name-based association — hints
    (an album's is an MB release, a track's often an MB track, not a
    recording), never anchors."""
    root = doc.getElementsByTagName("recenttracks")[0]
    items, dated = [], []
    for track in root.getElementsByTagName("track"):
        dates = track.getElementsByTagName("date")
        if track.getAttribute("nowplaying") == "true" or not dates:
            continue
        played_at = datetime.fromtimestamp(int(dates[0].getAttribute("uts")), tz=timezone.utc)
        dated.append(played_at)
        artist = track.getElementsByTagName("artist")[0]
        album = track.getElementsByTagName("album")[0]
        items.append({
            "played_at": played_at,
            "artist": (_first_text(track, "artist") or "")[:_SCROBBLE_TEXT_MAX],
            "title": (_first_text(track, "name") or "")[:_SCROBBLE_TEXT_MAX],
            "album": (_first_text(track, "album") or "")[:_SCROBBLE_TEXT_MAX] or None,
            "artist_mbid": _uuid_or_none(artist.getAttribute("mbid")),
            "album_mbid": _uuid_or_none(album.getAttribute("mbid")),
            "track_mbid": _uuid_or_none(_first_text(track, "mbid") or ""),
        })
    # `dated` counts every scrobble on the page, a nameless one included: the
    # walk's end and its next bound read the page as Last.fm sent it — one
    # scrobble without a title once ended a walk 55,000 scrobbles early.
    return {"total": int(root.getAttribute("total") or 0),
            "dated": len(dated), "oldest": min(dated, default=None),
            "items": [i for i in items if i["artist"] and i["title"]]}


class LastFmService:
    """Service for fetching and storing Last.fm metadata."""

    def __init__(self, lane: Lane, session_key: str = ""):
        """Initialize Last.fm network connection in `lane` — signed as the
        owner when a session key is given (their own history, even a private
        one)."""
        if not settings.lastfm_api_key:
            raise ValueError("LASTFM_API_KEY is not configured")

        self.network = lastfm_network(lane, session_key)
        logger.debug("Last.fm service initialized")

    @staticmethod
    def _with_retry(fn, max_retries=3, base_delay=2.0):
        """Call fn(), retrying a failure of the SOURCE (see _failure_class)
        with exponential backoff. One that survives every retry becomes
        SourceUnavailable — SourceRefused, with the persistent 'lastfm'
        cooldown armed, when the source is refusing us rather than merely
        failing. An attempt that never reached Last.fm gives back the unit
        its slot reserved (_give_back): only what Last.fm received is
        counted; when the last one is such, the cooldown is armed for its
        first window, never escalated (api_cooldown.arm(escalate=False)).
        A verdict about the entity and our own errors are raised untouched,
        at once. A successful call clears the cooldown's strikes: this is
        the one place that arms it, so it is the one place that resets
        it."""
        for attempt in range(max_retries + 1):
            try:
                result = fn()
                api_cooldown.clear('lastfm')
                return result
            except Exception as e:
                kind = _failure_class(e)
                if kind is None:
                    raise
                if kind == "unreachable":
                    _give_back()
                if attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    logger.warning(f"Last.fm {kind} ({type(e).__name__}: {e}), "
                                   f"retry {attempt + 1}/{max_retries} in {delay:.0f}s")
                    time.sleep(delay)
                    continue
                if kind == "refused":
                    api_cooldown.arm('lastfm', str(e))
                    raise SourceRefused(str(e)) from e
                if kind == "unreachable":
                    cause = e.underlying_error
                    api_cooldown.arm('lastfm', f"Last.fm unreachable: {type(cause).__name__}: {cause}",
                                     escalate=False)
                raise SourceUnavailable(str(e)) from e

    @staticmethod
    def _is_genuine_not_found(e: pylast.WSError) -> bool:
        """True only for Last.fm status 6 ("... could not be found") — the sole
        permanent miss. Rate-limit (29), malformed/empty bodies and server errors
        carry misleading messages, so classifying by error code (not a substring
        of the message) is what keeps transient failures out of the negative cache
        and stops real entities being recorded as missing forever."""
        return str(getattr(e, "status", "")) == str(pylast.STATUS_INVALID_PARAMS)

    def recent_tracks_page(self, user: str, before: Optional[datetime],
                           after: Optional[datetime]) -> Dict[str, Any]:
        """The newest page (≤200) of `user`'s scrobbles before `before` and
        after `after` — the import walks down by moving `before`, never by
        page number (Last.fm's deep pages are slow and unstable). Requested
        page by page rather than through pylast's own paging, which drops the
        MBIDs and turns a refusal (error 29) into a bare PyLastError the
        failure classifier cannot read."""
        params = {"user": user, "limit": "200", "extended": "0"}
        if before is not None:
            params["to"] = str(int(before.timestamp()))
        if after is not None:
            params["from"] = str(int(after.timestamp()))
        doc = self._with_retry(
            lambda: pylast._Request(self.network, "user.getRecentTracks", params).execute(False))
        return _recent_tracks(doc)

    def auth_session(self, token: str) -> Tuple[str, str]:
        """auth.getSession for a token the owner granted on Last.fm's page:
        (session key, username). Under the failure policy of every other
        call — a source that does not answer ends in SourceUnavailable, and
        Last.fm's verdict about the token is the WSError itself
        (lastfm_auth decides what each means for the flow)."""
        generator = pylast.SessionKeyGenerator(self.network)
        return self._with_retry(
            lambda: generator.get_web_auth_session_key_username(None, token))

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
        """
        try:
            artist = self.network.get_artist(artist_name)
            # One getInfo read whole (pylast's per-field getters each send
            # their own — five requests for one answer), getTopTags and
            # getSimilar, each where asked. Nothing is caught per section:
            # a missing section reads as None or [], and an exception here is
            # the source failing or refusing, which _with_retry classifies for
            # the caller. Per-section swallowing once turned a ban into
            # "empty artist" verdicts cached for a week. getInfo's own five
            # tags and five similar artists carry no count and no match, and
            # every reader weighs them: they are not taken (LASTFM-LAZY-1 Q4).
            out: Dict[str, Any] = {"bio": None, "stats": None, "lastfm_mbid": None,
                                   "tags": None, "similar": None}
            if "info" in parts:
                info = _artist_info(artist._request(artist.ws_prefix + ".getInfo", True))
                out.update(bio={**info["bio"], "url": artist.get_url()}, stats=info["stats"],
                           lastfm_mbid=info["mbid"])
            if "tags" in parts:
                out["tags"] = [
                    {"name": tag.item.get_name(), "count": int(tag.weight)}
                    for tag in artist.get_top_tags(limit=30)
                ]
            if "similar" in parts:
                out["similar"] = [
                    {"name": s.item.get_name(), "match": float(s.match)}
                    for s in artist.get_similar(limit=20)
                ]
            return out

        except pylast.WSError as e:
            if self._is_genuine_not_found(e):
                logger.info(f"Artist not found on Last.fm: {artist_name}")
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
        if data["tags"]:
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
        if has_bio:
            row.summary = bio.get("summary")
            row.content = bio.get("content")
        row.url = bio.get("url")
        row.listeners = stats.get("listeners")
        row.playcount = stats.get("playcount")
        stored["bio"] = has_bio
        if not has_bio and row.summary is None and row.content is None:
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
        """Classify artist gender from bio pronouns and update the artists row."""
        if not bio_content or len(bio_content) < 200:
            return
        text_lower = bio_content.lower()
        female_score = len(re.findall(r'\bshe\b', text_lower)) + len(re.findall(r'\bher\b', text_lower))
        male_score = len(re.findall(r'\bhe\b', text_lower)) + len(re.findall(r'\bhis\b', text_lower))
        group_score = len(re.findall(r'\bthey\b', text_lower))

        if female_score >= 2 and female_score > male_score * 2 and (male_score == 0 or (female_score - male_score) >= 4):
            gender = 'female'
        elif male_score >= 2 and male_score > female_score * 2 and (female_score == 0 or (male_score - female_score) >= 4):
            gender = 'male'
        elif group_score > max(female_score, male_score) and group_score >= 3:
            gender = 'mixed'
        else:
            gender = 'unknown'

        # The bio's reading is kept apart (bio_gender); the gender shown is
        # MusicBrainz's word for a Person where it gives one, else this one
        # (apply_mb_artist_facts, LASTFM-LAZY-1)
        db.execute(
            text("UPDATE artists SET bio_gender = CAST(:gender AS artist_gender) WHERE id = :id"),
            {"gender": gender, "id": artist_id},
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
        self, db: Session, artist_id, artist_name: str, similar_data: List[Dict[str, Any]]
    ) -> int:
        """Store Last.fm similar artists as edges, minting a phantom artist row
        (no media_files) for any not yet in the library — those become the
        out-of-catalog recommendations and accumulate enrichment to share.

        A guaranteed-collaboration name (feat./vs./pres./…) is split via
        detect_compound_type and each member becomes its own edge; '&'/',' duos
        stay whole — they are real entities with their own discography.

        A minted stub only becomes a similar-seed once a human completes a
        listen on it (backfill_similar's engagement gate), so expansion is
        linear in listening — no unconditional similar-of-similar cascade.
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

        return stored_count

    def fetch_and_store_similar(self, db: Session, artist_id, artist_name: str) -> Dict[str, Any]:
        """Re-fetch ONLY Last.fm similar artists for a library artist and store
        them (minting phantoms, splitting collaborations), then stamp
        `last_similar_sync`. The backfill primitive: bio/tags are already cached,
        so this is a getSimilar-only call. Idempotent."""
        result = {"status": "success", "stored": 0}
        try:
            artist = self.network.get_artist(artist_name)
            similar = self._with_retry(lambda: artist.get_similar(limit=20))
            similar_data = [
                {"name": s.item.get_name(), "match": float(s.match)} for s in similar
            ]
        except pylast.WSError as e:
            # The source's verdict about this name — not found, or another
            # per-entity refusal (its own failures became SourceUnavailable
            # in _with_retry). Nothing to store either way, and the stamp
            # below keeps the backfill from asking again.
            if self._is_genuine_not_found(e):
                result["status"] = "not_found"
            else:
                logger.warning(f"Last.fm error for similars of {artist_name}: {e}")
                result["status"] = "error"
            similar_data = []
        result["stored"] = self._store_similar_artists(db, artist_id, artist_name, similar_data)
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
        enters the top set; a fetch of the tags removes it.

        Returns summary dict with status and stored flags.
        """
        logger.info(f"Enriching artist: {artist_name} (ID: {artist_id}): {', '.join(parts)}")

        try:
            data = self._with_retry(lambda: self.get_artist_info(artist_name, parts))

            if data is None:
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

            if "tags" in parts:
                db.execute(text(
                    "DELETE FROM external_metadata WHERE entity_type = 'artist' "
                    "AND entity_id = :id AND source = 'lastfm' AND metadata_type = 'info'"),
                    {"id": str(artist_id)})
            elif "info" in parts and db.execute(text(
                    "SELECT NOT EXISTS (SELECT 1 FROM artist_tags WHERE artist_id = :id "
                    "AND source = 'lastfm')"), {"id": str(artist_id)}).scalar():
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
        except pylast.WSError as e:
            # The source's verdict about this name (status 6 was answered
            # as not_found above). Cached so the planner backs off for the
            # window.
            logger.warning(f"Last.fm error for artist {artist_name}: {e}")
            db.rollback()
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
            logger.error(f"Enriching artist {artist_name} failed in our code: {e}",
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
            tag = self.network.get_tag(tag_name)
            # One tag.getInfo read whole: pylast's get_wiki_summary and
            # get_wiki_content each send their own. Not caught: an exception
            # is the source failing, for _with_retry.
            doc = tag._request(tag.ws_prefix + ".getInfo", True)
            wikis = doc.getElementsByTagName("wiki")
            if not wikis:
                return None
            summary = pylast._extract(wikis[0], "summary")
            content = pylast._extract(wikis[0], "content")
            if not summary and not content:
                return None

            return {
                "summary": summary,
                "content": content,
                "url": tag.get_url(),
            }

        except pylast.WSError as e:
            if self._is_genuine_not_found(e):
                logger.info(f"Tag not found on Last.fm: {tag_name}")
                return None
            raise

    def enrich_genre(self, db: Session, genre_id: int, genre_name: str) -> Dict[str, Any]:
        """
        Fetch Last.fm data for a genre/tag and store in normalized genre_descriptions table.

        Returns summary dict with status.
        """
        logger.info(f"Enriching genre: {genre_name} (ID: {genre_id})")

        try:
            data = self._with_retry(lambda: self.get_tag_info(genre_name))

            if data is None:
                # No wiki (or no such tag): marked here, not by the caller,
                # so every batch — background or CLI — stops asking.
                logger.info(f"Genre not found on Last.fm: {genre_name}")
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
                # Update existing
                existing.summary = data.get("summary")
                existing.content = data.get("content")
                existing.url = data.get("url")
                logger.debug(f"Updated description for genre {genre_id} ({genre_name})")
            else:
                # Create new
                description = GenreDescription(
                    genre_id=genre_id,
                    source="lastfm",
                    summary=data.get("summary"),
                    content=data.get("content"),
                    url=data.get("url"),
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
        except pylast.WSError as e:
            logger.warning(f"Last.fm error for genre {genre_name}: {e}")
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
            logger.error(f"Enriching genre {genre_name} failed in our code: {e}",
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
# asked when a person is shown him, through the PERSON lane, and its arrival
# reaches an open page over /api/events ('artist', routers/artists
# .wake_artist_clients), which re-reads its own snapshot.
#   - an opened artist page: whichever of the three calls he still lacks
#     (sql_queries.ARTIST_LASTFM_LACKS) — the person's explicit interest,
#     the full set, each call counted;
#   - Now Playing and the queue's next item: getInfo alone, the bio, where
#     it is due — a show the person did not ask for;
#   - an opened genre page: its one tag.getInfo, where its text is due.
# Each at most once per process (a failure that leaves no marker would
# otherwise ask again at every re-read of the page), unless the month's
# budget refused it: then the page's re-read asks again within what is left,
# or says the month is spent.
#
# One fetch at a time per ENTITY, whoever asks: a page, playback or the
# background's top-set steps (`claim`/`release`). Two fetches of one artist
# would store his rows from two sessions at once and pay twice; one that
# finds him in flight waits for its end — a page says "pending", and the
# end's wake has it re-read and ask for what it still lacks (a page opened
# during a bio-only fetch takes the full set then).
_ask_lock = threading.Lock()
_asking: set = set()          # entities in flight: ("artist" | "genre", id)
_asked: set = set()           # (kind, id) asked this process


def claim(entity: tuple) -> bool:
    """Take `entity` for a fetch; False when one is in flight."""
    with _ask_lock:
        if entity in _asking:
            return False
        _asking.add(entity)
        return True


def release(entity: tuple) -> None:
    """The fetch of `entity` ended: every open page re-reads."""
    with _ask_lock:
        _asking.discard(entity)
    from routers.artists import wake_artist_clients
    wake_artist_clients()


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
    fetch of the entity) is on its way, "next_month" when it is due and the
    month's budget is spent (nothing asked, nothing marked), None when there
    is nothing to ask."""
    from api_cooldown import cooling_down
    from db_pool import db_query_one
    entity = (key[0] if key[0] == "genre" else "artist", entity_id)
    with _ask_lock:
        if entity in _asking:
            return "pending"
        if key in _asked:
            return None
    if not settings.lastfm_api_key or cooling_down("lastfm"):
        return None
    due = db_query_one(due_sql, {"id": entity_id})
    if due is None:
        return None
    if budget_left(PERSON) < 1:
        return "next_month"
    with _ask_lock:
        if entity in _asking:
            return "pending"
        if key in _asked:
            return None
        _asked.add(key)
        _asking.add(entity)

    def run() -> None:
        try:
            status = fetch(due)
            logger.info("%s: Last.fm %s", what, status)
            if status == "budget_spent":
                # The budget, not the source, refused it: the page's re-read
                # asks within what is left, or says the month is spent
                with _ask_lock:
                    _asked.discard(key)
        except Exception:
            logger.error("%s: the Last.fm fetch failed", what, exc_info=True)
        finally:
            release(entity)

    threading.Thread(target=run, daemon=True, name="lastfm-ask").start()
    return "pending"


def _status(result: Dict[str, Any]) -> str:
    return "budget_spent" if result.get("budget_spent") else result["status"]


def _enrich(artist_id: str, name: str, parts: Tuple[str, ...]) -> str:
    from database import get_db_context
    with get_db_context() as db:
        return _status(LastFmService(PERSON).enrich_artist(db, artist_id, name, parts))


def ask_page(artist_id: str, name: str) -> Optional[str]:
    """An opened artist page (see above): the calls he lacks, as many as
    this month has left, in ARTIST_PARTS' order — the rest stays lacking
    for the month's first page."""
    def fetch(lacks: dict) -> str:
        owed = tuple(p for p in ARTIST_PARTS if lacks[p])
        parts = owed[:budget_left(PERSON)]
        status = _enrich(artist_id, name, parts) if parts else "budget_spent"
        # a fetch the month cut short is not the page's done: the 1st's page
        # asks for the rest
        return "budget_spent" if status == "success" and len(parts) < len(owed) else status
    return _ask(("page", artist_id), _ARTIST_LACKS, artist_id, fetch, f"Opened page of {name!r}")


def ask_shown(artist_id: str, name: str) -> Optional[str]:
    """An artist Now Playing or the queue's next item shows: his bio."""
    return _ask(("shown", artist_id), _ARTIST_BIO_DUE, artist_id,
                lambda due: _enrich(artist_id, name, ("info",)), f"Playing {name!r}")


def ask_genre(genre_id: str, name: str) -> Optional[str]:
    """An opened genre page: its text."""
    def fetch(due: dict) -> str:
        from database import get_db_context
        with get_db_context() as db:
            return _status(LastFmService(PERSON).enrich_genre(db, genre_id, name))
    return _ask(("genre", genre_id), _GENRE_DUE, genre_id, fetch, f"Opened genre {name!r}")


def ask_for_tracks(track_ids: List[str]) -> None:
    """The primary artists of the tracks playback shows (the playing one,
    the next), asked off the caller's thread: the status thread calls it."""
    if not settings.lastfm_api_key or not track_ids:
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
    or the background's share of the month spent, ends the batch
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
            logger.error(f"backfill_similar failed for {row.name} in our code: {e}",
                         exc_info=True)
        else:
            stats["stored"] += r["stored"]
            if r["status"] == "not_found":
                stats["not_found"] += 1
        finally:
            release(entity)
        stats["processed"] += 1
    return stats
