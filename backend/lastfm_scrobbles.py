"""Sautium's listens, scrobbled to the person's Last.fm account through the
network's Worker (LASTFM-WORKER-1), in batches.

The tracker reports a listen at the scrobble rule's point (playback/tracker.py:
half the track or four minutes, at least 30 s): queue() writes it to the
outbox (`lastfm_outbox`) in one statement, gated by the Scrobbling switch and
a connected account — held, or waiting for the person to connect it again —
and returns. Nothing waits on Last.fm, and a refusal or an outage loses
nothing: a row leaves when Last.fm has answered for it. A listen heard while
the switch is off is never queued, and what waits goes only while it is on:
turned off, nothing is posted from that moment — not the rest of a batch being
halved either; turned on again, what waited goes, within Last.fm's two weeks.

Every call spends this node's share of the Worker's scrobble lane — 60 to
600 calls in 32 days, by how many nodes scrobble (worker/lastfm.js) — so a
call carries what it can:
  - a full batch — 50 scrobbles, the most Last.fm takes in one call, or as
    many as the Worker's body holds — goes at once, on the 50th waiting;
  - a partial one goes once the listening paused or stopped (a pause, Stop,
    the queue's end, another app taking the output: playback.manager, behind
    the write of the listen it ended), the backend started, the account
    connected or the switch turned on — and then at the lane's turn: the
    share spread evenly over the 32 days from the lane's last call (pace()),
    one call every 12.8 hours on a share of 60, every 1.3 hours on 600.
So a scrobble reaches the profile within about that pace — sooner once 50
wait, about three hours of unbroken play. Later only when the road says to
wait, and then by its word:
  - the Worker's "come back in N s" (busy): N seconds;
  - this node's share of the scrobble lane, or the network's, spent: until
    the time the Worker named;
  - the Worker stopped (Last.fm's word on the key, the owner's pause),
    Last.fm did not answer, or a batch was refused as the road built it —
    Last.fm's verdict on the request, or the Worker's refusal of one it
    holds malformed (a node and a Worker that disagree, a release behind
    its code): a backoff of this process's, 30 minutes doubling to a day —
    the Worker names no end for a stop;
  - the Worker cannot be reached: 30 minutes, never escalated (an outage
    costs Last.fm nothing);
  - a pass of its own that failed (the database gone, a fault): the
    backoff, so plays set aside do not wait for the next play to come back.
A call that failed is never asked again at once (lastfm.scrobble): its batch
goes when the road next lets it — and one Last.fm took whose answer was lost
on the way back reaches it twice (LASTFM-WORKER-1-PROPOSAL § 8).
Last.fm takes a scrobble up to two weeks after it was played: one still
waiting then is dropped, said — the one loss a durable outbox cannot spare
(the switch off, the account to connect again, the road closed, or this
node's share spent, for two weeks). Beside it, only Last.fm's word on one
play drops that play: a batch it refuses (its error 6) is halved to find the
play within a bound of calls, and what those calls leave unresolved is set
aside — two of the lane's turns, or as long again as it has waited — so it
never holds up the plays behind it (_carry).

The now-playing is the person's own choice (`lastfm.now_playing`, off until
they turn it on): sent once at a listen's start, off the poller's thread,
never queued or retried — it is stale a moment later.
"""

import json
import logging
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from db_pool import db_execute, db_query, db_query_one

logger = logging.getLogger(__name__)

# Last.fm's own most in one track.scrobble call
BATCH = 50
# What a batch's request may come to: the Worker takes a body of 64 KB,
# the certificate and signature around it, and the request's JSON text
# escaped once more inside it — in UTF-8, as the node encodes the body
# itself (lastfm._body): a client's own JSON could escape every letter
# outside ASCII to six bytes.
_BATCH_TEXT = 56_000
_TEXT_MAX = 500
_BACKOFF_FIRST = 30 * 60
_BACKOFF_LAST = 24 * 60 * 60
_NOW_PLAYING_KEY = "lastfm.now_playing"
# The Worker's window: a node's share of a lane is what it may spend in 32
# days from its first call in them (worker/lastfm.js WINDOW_DAYS)
_PERIOD_S = 32 * 86_400
# The least share of the scrobble lane the Worker gives a node while the
# lane holds room (worker/lastfm.js LANES.scrobble.min): the pace the words
# promise before the Worker's first word on this node's share
SHARE_FLOOR = 60

# The Scrobbling switch, on unless turned off — read in the statement that
# queues, beside the connected account's name the row carries
_SWITCH_ON_SQL = """COALESCE((SELECT value FROM user_settings WHERE key = 'lastfm.scrobbling_enabled'),
                             'true'::jsonb) = 'true'::jsonb"""
# Last.fm's error 6, "Invalid parameters": its word on a scrobble as it was
# sent — the one refusal a batch is halved for. Every other verdict on a
# batch is on the request as the Worker built it — its method, its
# signature, the key's permission — never on a play.
_INVALID_PARAMETERS = 6

_wake = threading.Event()
# flush()es asked, and the count drain last found the outbox empty at: a
# partial batch may go while a flush came since. A count, so one that lands
# while drain finds the outbox empty is never lost with the one before it.
_flushes = 0
_flushes_seen = 0
_started = False
# Nothing is sent before it (time.time()): the Worker's word, or the backoff
_held_until = 0.0
_backoff = 0.0
_lock = threading.Lock()


def _text(value: Optional[str]) -> str:
    """A name as the Worker takes one (worker/lastfm.js text()): what is
    left without the whitespace round it — and without the byte-order marks
    JavaScript's trim counts as whitespace — at most _TEXT_MAX characters."""
    return (value or "").replace("\ufeff", "").strip()[:_TEXT_MAX]


def queue(*, started_at: datetime, artist: str, title: str, album: Optional[str],
          duration: Optional[float]) -> bool:
    """One listen into the outbox, when the switch is on and an account
    connected; wakes the consumer, which sends once a batch is full. True
    once the listen is in the outbox (queued now, or before) or has nothing
    Last.fm takes; False when the gate held it back."""
    artist, title = _text(artist), _text(title)
    if not (artist and title):
        return True
    album = _text(album) or None
    seconds = round(duration) if duration and 1 <= duration <= 86_400 else None
    row = db_execute(f"""
        INSERT INTO lastfm_outbox (listened_at, username, artist, title, album, duration_s)
        SELECT %(at)s, u.value #>> '{{}}', %(artist)s, %(title)s, %(album)s, %(seconds)s
          FROM user_settings u
         WHERE u.key = 'lastfm.username' AND {_SWITCH_ON_SQL}
        ON CONFLICT (listened_at) DO UPDATE SET queued_at = lastfm_outbox.queued_at
        RETURNING 1 AS queued""",
        {"at": started_at, "artist": artist, "title": title, "album": album, "seconds": seconds})
    if row:
        _wake.set()
    return bool(row)


def flush() -> None:
    """The listening paused or stopped (playback.manager, behind the write of
    the listen it ended), the backend started, the account connected, the
    switch turned on: a partial batch may go, at the lane's turn."""
    global _flushes
    with _lock:
        _flushes += 1
    _wake.set()


def pace() -> float:
    """The seconds between two partial batches: this node's share of the
    scrobble lane spread evenly over the Worker's 32 days, by its last word —
    the floor's before any. What the words' "within about N hours" reads."""
    import lastfm
    row = db_query_one("SELECT share FROM lastfm_shares WHERE lane = 'scrobble' AND share > 0 AND node_pubkey = %s",
                       (lastfm.node_pubkey(),))
    return _PERIOD_S / (row["share"] if row else SHARE_FLOOR)


def _turn() -> Optional[float]:
    """When a partial batch may go (time.time()): a pace after the lane's
    last call — a refusal made none; None before any, the first call learns
    the share."""
    import lastfm
    row = db_query_one("""SELECT extract(epoch FROM called_at)::float8 AS called, share FROM lastfm_shares
                           WHERE lane = 'scrobble' AND share > 0 AND called_at IS NOT NULL
                             AND node_pubkey = %s""", (lastfm.node_pubkey(),))
    return row["called"] + _PERIOD_S / row["share"] if row else None


def connected() -> None:
    """A session was earned (lastfm_auth.callback): what waited for it goes,
    and a wait the last session's refusal began is over."""
    global _held_until, _backoff
    with _lock:
        _held_until, _backoff = 0.0, 0.0
    flush()


def start() -> None:
    """The consumer (backend startup); what a last run left may go, a
    partial batch at the lane's turn."""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_consume, daemon=True, name="lastfm-scrobbles").start()
    if db_query_one("SELECT 1 AS x FROM lastfm_outbox LIMIT 1"):
        flush()


def _consume() -> None:
    due: Optional[float] = None
    while True:
        # an event, or the time drain named: the road's word, the lane's turn, plays set aside back
        _wake.wait(timeout=None if due is None else max(0.0, due - time.time()))
        _wake.clear()
        try:
            due = drain()
        except Exception as e:
            logger.error("Last.fm scrobbles: sending failed: %s", e, exc_info=True)
            # A pass that failed read no time to come back — plays set aside
            # would wait for the next play — so the backoff names one
            _hold(0, "sending failed", escalate=True)
            with _lock:
                due = _held_until


def _hold(seconds: float, why: str, *, escalate: Optional[bool] = None) -> None:
    """Nothing is sent for `seconds` (the Worker's word), or — with
    `escalate` — for the backoff: doubled from 30 minutes to a day, or its
    first window alone for a road that was never reached."""
    global _held_until, _backoff
    with _lock:
        if escalate is not None:
            _backoff = (min(_BACKOFF_LAST, max(_BACKOFF_FIRST, _backoff * 2)) if escalate
                        else max(_backoff, _BACKOFF_FIRST))
            seconds = _backoff
        _held_until = max(_held_until, time.time() + seconds)
        until = datetime.fromtimestamp(_held_until, tz=timezone.utc)
    logger.info("Last.fm scrobbles wait until %s UTC: %s", until.strftime("%Y-%m-%d %H:%M"), why)


def _held_by(e: Exception) -> bool:
    """A batch that did not go: True when the road said to wait — the wait
    is set — or the session was refused (the rows wait for the account to
    connect again); False for anything else."""
    import lastfm
    import lastfm_auth
    if isinstance(e, lastfm.WorkerBusy):
        _hold(e.retry_after, "the Last.fm proxy is busy")
    elif isinstance(e, lastfm.BudgetSpent):
        wait = (e.frees_at - datetime.now(timezone.utc)).total_seconds() if e.frees_at else 0.0
        if wait > 0:
            _hold(wait, str(e))
        else:
            # no time named, or one this clock has passed: never asked again at once
            _hold(0, str(e), escalate=True)
    elif isinstance(e, lastfm.Unreachable):
        # an outage costs Last.fm nothing: its first window, never escalated
        _hold(0, str(e), escalate=False)
    elif isinstance(e, lastfm.SourceUnavailable):
        # the Worker stopped, refused this node, or Last.fm did not answer
        _hold(0, str(e), escalate=True)
    elif lastfm_auth.rejects_session(e):
        lastfm_auth.session_rejected()
    elif isinstance(e, lastfm.LastFmError) and e.code != _INVALID_PARAMETERS:
        # Dropping the plays one by one would lose every listen to a fault of
        # the road's: they wait, within Last.fm's two weeks, for it to be fixed
        logger.error("Last.fm refused the scrobbles as the proxy sent them (%d: %s)", e.code, e)
        _hold(0, f"Last.fm's error {e.code}", escalate=True)
    elif isinstance(e, RuntimeError):
        # The Worker's refusal of a request it holds malformed: every play is
        # bound here as it reads them (_text, queue), so it is a node and a
        # Worker that disagree — every listen would go the same way, one by
        # one
        logger.error("Last.fm scrobbles: %s", e)
        _hold(0, str(e), escalate=True)
    else:
        return False
    return True


def _answered() -> None:
    """Last.fm answered for a batch: the backoff starts again from its first
    window."""
    global _backoff
    with _lock:
        _backoff = 0.0


def _play(r: Dict[str, Any]) -> Dict[str, Any]:
    play: Dict[str, Any] = {"artist": r["artist"], "track": r["title"],
                            "timestamp": int(r["listened_at"].timestamp())}
    if r["album"]:
        play["album"] = r["album"]
    if r["duration_s"]:
        play["duration"] = r["duration_s"]
    return play


def _fit(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The oldest rows a batch's request holds: at most BATCH, and no more
    than its text allows."""
    size, fitted = 0, []
    for r in rows:
        text = json.dumps(json.dumps(_play(r), ensure_ascii=False), ensure_ascii=False)
        size += len(text.encode("utf-8")) + 1
        if fitted and size > _BATCH_TEXT:
            break
        fitted.append(r)
    return fitted


def _sent(rows: List[Dict[str, Any]]) -> None:
    db_execute("DELETE FROM lastfm_outbox WHERE listened_at = ANY(%s)",
               ([r["listened_at"] for r in rows],))


def _prune(username: Optional[str]) -> None:
    """Rows Last.fm would no longer take — played more than two weeks ago —
    and rows queued for an account no longer the one connected: dropped,
    said by their count (what was played is the listener's, not the log's).
    The first whether or not a session is held: the outbox never keeps more
    than two weeks of listens, whoever reconnects."""
    from lastfm_history import LATE_SCROBBLE_WINDOW
    gone = db_execute("""
        WITH gone AS (DELETE FROM lastfm_outbox
                       WHERE listened_at < now() - %(window)s
                          OR (%(u)s IS NOT NULL AND lower(username) <> lower(%(u)s))
                      RETURNING listened_at < now() - %(window)s AS late)
        SELECT count(*) FILTER (WHERE late) AS late, count(*) FILTER (WHERE NOT late) AS other FROM gone""",
                      {"window": LATE_SCROBBLE_WINDOW, "u": username})
    if gone["late"]:
        logger.warning("Last.fm scrobbles: %d listen(s) waited past the two weeks Last.fm takes "
                       "a scrobble for — dropped", gone["late"])
    if gone["other"]:
        logger.warning("Last.fm scrobbles: %d listen(s) queued for another Last.fm account — dropped",
                       gone["other"])


def _switch_on() -> bool:
    return db_query_one(f"SELECT {_SWITCH_ON_SQL} AS enabled")["enabled"]


def _aside_until() -> Optional[float]:
    """When the first play set aside comes back (time.time()), or None."""
    row = db_query_one("""SELECT extract(epoch FROM min(next_try))::float8 AS at FROM lastfm_outbox
                           WHERE next_try > now()""")
    return row["at"]


def drain() -> Optional[float]:
    """Send what waits, oldest first but for plays set aside (_carry): a full
    batch at once, a partial one once flushed — or holding plays set aside,
    which went once already — and at the lane's turn; until the outbox is
    empty, or what is left waits: for the road's word, the turn, the switch,
    the account, a full batch, a flush, or plays set aside coming back.
    Returns when to look again with no event (time.time()), or None."""
    import lastfm_auth
    global _flushes_seen
    while True:
        with _lock:
            held = _held_until
        if time.time() < held:
            return held
        session = lastfm_auth.held()
        _prune(session["username"] if session else None)
        if session is None or not _switch_on():
            return None
        with _lock:
            flushes = _flushes
        rows = db_query("""SELECT listened_at, artist, title, album, duration_s, next_try IS NOT NULL AS back
                             FROM lastfm_outbox WHERE next_try IS NULL OR next_try <= now()
                            ORDER BY listened_at LIMIT %(n)s""", {"n": BATCH})
        if not rows:
            with _lock:
                _flushes_seen = max(_flushes_seen, flushes)
            return _aside_until()
        batch = _fit(rows)
        if len(batch) == len(rows) < BATCH:
            with _lock:
                flushed = _flushes > _flushes_seen
            if not (flushed or any(r["back"] for r in batch)):
                return _aside_until()
            turn = _turn()
            if turn is not None and time.time() < turn:
                return turn
        if not _carry(session, batch):
            with _lock:
                held = _held_until
            return held if held > time.time() else None


def _carry(session: Dict[str, str], rows: List[Dict[str, Any]]) -> bool:
    """`rows` to Last.fm: in one call or, Last.fm refusing a play in it (its
    error 6), within 2·⌈log₂ n⌉ + 1 — the parts it refused halved, a level at
    a time and the oldest part first, while the calls last. A play it refuses
    alone is dropped once another part was carried, which shows the request
    as Sautium builds it good. What the calls left unresolved is set aside
    (_set_aside), so the plays behind it go first; with nothing carried the
    fault may be the request's, and the outbox waits on the backoff as well.
    True when the outbox may go on; False when it waits: for the road's word,
    the backoff, the account connected again, or the switch."""
    import lastfm
    calls = 2 * math.ceil(math.log2(len(rows))) + 1
    parts, alone, carried, held, why = deque([rows]), [], False, False, None
    while parts and calls and not held:
        if not _switch_on():
            # Scrobbling turned off: nothing more goes from that moment
            held = True
            break
        part = parts.popleft()
        calls -= 1
        try:
            done = lastfm.scrobble(session, [_play(r) for r in part])
        except Exception as e:
            if _held_by(e):
                held = True
                continue
            if not isinstance(e, lastfm.LastFmError):
                raise
            why = e
            if len(part) == 1:
                alone.append((part[0], e))
            else:
                parts.extend((part[:len(part) // 2], part[len(part) // 2:]))
            continue
        carried = True
        _answered()
        if done["ignored"]:
            logger.info("Last.fm scrobbles: %d sent, %d ignored by Last.fm (codes %s)",
                        done["accepted"], done["ignored"], sorted({c for c in done["ignored_codes"] if c}))
        else:
            logger.info("Last.fm scrobbles: %d sent", done["accepted"])
        _sent(part)
    if carried:
        for row, e in alone:
            logger.error("Last.fm refused a scrobble for good (%s) — it is dropped", e)
            _sent([row])
        alone = []
    if held:
        # what the road's word or the switch stopped waits for it, as any play does
        return False
    left = [r for part in parts for r in part] + [row for row, _ in alone]
    if left:
        _set_aside(left, why)
    if not carried:
        logger.error("Last.fm refused every part of a batch it was sent (%s) — its plays are set aside "
                     "and the outbox waits", why)
        _hold(0, f"Last.fm's error {_INVALID_PARAMETERS} on every part of a batch", escalate=True)
    return carried


def _set_aside(rows: List[Dict[str, Any]], why: Exception) -> None:
    """Plays in parts Last.fm refused (its error 6) that a batch's calls
    could not resolve: they wait two of the lane's turns — the plays behind
    them have the next — or, once they have waited longer, as long again,
    so a play refused again and again is asked ever less often within
    Last.fm's two weeks."""
    db_execute("""UPDATE lastfm_outbox
                     SET next_try = now() + greatest(make_interval(secs => %(turns)s), now() - queued_at)
                   WHERE listened_at = ANY(%(at)s)""",
               {"turns": 2 * pace(), "at": [r["listened_at"] for r in rows]})
    logger.warning("Last.fm scrobbles: %d play(s) in parts Last.fm refused (%s) are set aside — "
                   "the plays behind them go first", len(rows), why)


_NOW_PLAYING_ON_SQL = f"""COALESCE((SELECT value FROM user_settings WHERE key = '{_NOW_PLAYING_KEY}'),
                                   'false'::jsonb) = 'true'::jsonb"""


def now_playing_on() -> bool:
    return db_query_one(f"SELECT {_NOW_PLAYING_ON_SQL} AS enabled")["enabled"]


def set_now_playing(enabled: bool) -> None:
    db_execute("""INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)
                  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,
                                                  updated_at = CURRENT_TIMESTAMP""",
               (_NOW_PLAYING_KEY, json.dumps(enabled)))


def playing_now(*, artist: str, title: str, album: Optional[str], duration: Optional[float]) -> None:
    """Last.fm's now-playing for a listen that began, where the person turned
    it on: sent once, off the poller's thread, never kept. Nothing is asked
    while the scrobbles wait out the road's word, or the node's share of the
    now-playing lane is spent."""
    import lastfm
    import lastfm_auth
    artist, title, album = _text(artist), _text(title), _text(album)
    session = lastfm_auth.held()
    if not (artist and title) or session is None:
        return
    with _lock:
        if time.time() < _held_until:
            return
    if not db_query_one(f"SELECT {_SWITCH_ON_SQL} AND {_NOW_PLAYING_ON_SQL} AS enabled")["enabled"]:
        return
    left = lastfm.budget_left(lastfm.NOW_PLAYING)
    if left is not None and left < 1:
        return
    play: Dict[str, Any] = {"artist": artist, "track": title}
    if album:
        play["album"] = album
    if duration and 1 <= duration <= 86_400:
        play["duration"] = round(duration)

    def _send() -> None:
        try:
            lastfm.now_playing(session, play)
        except (lastfm.SourceUnavailable, lastfm.LastFmError, lastfm.TicketRefused) as e:
            if lastfm_auth.rejects_session(e):
                lastfm_auth.session_rejected()
                return
            logger.info("Last.fm now-playing not sent: %s", e)

    threading.Thread(target=_send, daemon=True, name="lastfm-now").start()
