"""The owner's Last.fm listening history, imported.

When the owner connects Last.fm — and whenever they press Sync — this module
walks their scrobbles (user.getRecentTracks) from the newest down, one page of
200 per transaction, into the waiting room (`pending_scrobbles`): raw strings,
local-only like the rest of the Last.fm layer, kept only until the canon
(canon/scrobbles.py) binds each one to a canonical track and it becomes a
listen (`listening_history`, source 'lastfm'). Nothing is ever named after
Last.fm's strings: an entity is born canonical or not at all.

Sautium scrobbles what it plays, so the history hands this node's own listens
back. A scrobble with a record of the same listen already here
(play_stats.same_listen) never enters the room. The walk also stops short of
the listen in progress — its scrobble may be on Last.fm already while its
history row is written only when it ends.

The walk moves down by its `to` bound, never by page number (Last.fm's deep
pages are slow and unstable), and its position lives in `lastfm_import`, so a
restart resumes where it committed. A later sync re-reads from the last
watermark minus two weeks: Last.fm takes a late scrobble for that long.

A walk reads at most the newest `bound` listens (LASTFM-WORKER-1, the owner's
word of 2026-12-10): the bound is the Worker's answer on every page, so the
owner changes it without a release — 5 000 at the start. A walk that reaches
it ends there, as one that read everything does, and the listens it left on
Last.fm are counted (`older_left`): the import screen says how many, and
where they can come from — ListenBrainz's own Last.fm importer, then this
node's ListenBrainz import (listenbrainz_history). A first walk leaves the
older years; a later one the bound stops leaves the listens between the last
sync's top and its own last page, which no later walk reads (_left_above).
It bounds the two whole-history re-reads too: Remove followed by Sync, and
the reopen after a ListenBrainz removal. The pages are read unsigned, for
the connected account alone (the Worker signs only what scrobbles): a
profile that hides its recent listening answers 17.

No timer: Last.fm pushes nothing, and polling is not a design. The triggers
are events — the connection (lastfm_auth), the Sync button, and a restart that
finds a walk half done.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from db_pool import db_execute, db_query_one, transaction
from play_stats import LISTENS_LOCK_KEY

logger = logging.getLogger(__name__)

# The Worker's page (worker/lastfm.js HISTORY_PAGE): one with fewer dated
# listens is the range's last
PAGE_SIZE = 200
# Last.fm accepts a scrobble up to two weeks after it was played (offline
# scrobblers submit late), so a later sync reads that far behind its watermark.
LATE_SCROBBLE_WINDOW = timedelta(days=14)
# The Last.fm API licence covers a small, temporary portion of its data
# (ToS 4.3.4): raw scrobble strings live only while they wait, and past this
# many (~250 B each) the walk pauses until the canon has bound enough of them.
PENDING_ROW_BUDGET = 250_000
RESUME_BELOW = int(PENDING_ROW_BUDGET * 0.8)
_PRIVATE_PROFILE = 17

_state: Dict[str, Any] = {"running": False, "phase": "idle", "progress": "",
                          "pct": None, "error": None, "paused": None, "budget": False}
_cancel = threading.Event()
# A reopen asked while a session runs: the reason the next session begins
# with, at that session's end
_again: Dict[str, Optional[str]] = {"reason": None}
# A removal between its stop and its commit (stop(close=True)): a start asked
# meanwhile waits for its end (opened(), reopen()) — begun before it, the
# walk would read the bounds the removal is about to clear
_closed = False
_lock = threading.Lock()


def _notify() -> None:
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def _set(**fields) -> None:
    _state.update(fields)
    _notify()


def name_key(artist: str) -> str:
    """The waiting room's per-name key: the head of a safe compound credit
    ("A feat. B" → "A") in the MB slice ledger's own form, so the slice cycle
    can ask for it as it is."""
    from canon.split import detect_compound_type
    from desktop.p2p.mb_slice_queries import name_key as slice_key
    compound = detect_compound_type(artist)
    return slice_key(compound[2][0] if compound else artist)


def _account() -> Optional[str]:
    import lastfm_auth
    session = lastfm_auth.held()
    return session["username"].strip().lower() if session else None


def status() -> Dict[str, Any]:
    """The walk's live state plus what the database knows: listens imported,
    scrobbles waiting, the last completed sync."""
    user = _account()
    row = db_query_one("""
        SELECT (SELECT count(*) FROM listening_history WHERE source = 'lastfm') AS imported,
               (SELECT count(*) FROM pending_scrobbles WHERE source = 'lastfm') AS waiting,
               (SELECT last_sync_at FROM lastfm_import WHERE username = %(u)s) AS last_sync_at,
               (SELECT last_error FROM lastfm_import WHERE username = %(u)s) AS last_error,
               (SELECT older_left FROM lastfm_import WHERE username = %(u)s) AS older_left
    """, {"u": user})
    waiting = None
    if row["waiting"]:
        from canon import scrobbles
        waiting = scrobbles.waiting_breakdown("lastfm")
    return {
        "waiting_why": waiting,
        "connected": user is not None,
        "running": bool(_state["running"]),
        "phase": _state["phase"],
        "progress": _state["progress"],
        "pct": _state["pct"],
        "paused": _state["paused"],
        "error": _state["error"] or row["last_error"],
        "imported": int(row["imported"]),
        "waiting": int(row["waiting"]),
        "last_sync_at": row["last_sync_at"].isoformat() if row["last_sync_at"] else None,
        # The listens the bound left on Last.fm, for the screen's pointer
        # to ListenBrainz
        "older_left": row["older_left"],
    }


def start(reason: str) -> bool:
    """Begin (or continue) the walk for the connected account. Single flight:
    False when one is already running or no account is connected."""
    user = _account()
    if user is None:
        return False
    with _lock:
        if _closed:
            _again["reason"] = reason
            return True
        if _state["running"]:
            if not _cancel.is_set():
                return False
            # Stopped and not yet ended: its end begins this one
            _again["reason"] = reason
            return True
        _cancel.clear()
        _state.update(running=True, phase="starting", progress="", pct=None,
                      error=None, paused=None, budget=False)
        threading.Thread(target=_run, args=(user, reason), daemon=True,
                         name="lastfm-history").start()
    _notify()
    return True


def stop(close: bool = False) -> None:
    """End the walk in progress (Remove, this one's or the other history's):
    no page lands after the caller next takes the listens lock. A reopen
    asked before it is forgotten; with `close` (a removal), a start asked
    after it waits for the removal's end."""
    global _closed
    with _lock:
        _again["reason"] = None
        _closed = _closed or close
        if close:
            # No budget pause outlives a removal: the next canon pass would
            # resume it (resume_below_budget) and read back what goes
            _state["budget"] = False
    _cancel.set()
    from desktop.p2p import load_meter
    load_meter.listening.interrupt()


def reopen(reason: str) -> None:
    """The other history was removed and this one's bounds cleared
    (canon.scrobbles.remove_source) — its remover stopped this walk (stop())
    before it took the listens lock, so nothing of it lands after the clear:
    a walk still winding down begins again at its end, reading the whole
    history; none running, one begins."""
    global _closed
    with _lock:
        _closed = False
        _again["reason"] = None
        if _state["running"]:
            _again["reason"] = reason
            _cancel.set()
            from desktop.p2p import load_meter
            load_meter.listening.interrupt()
            return
    start(reason)


def opened() -> None:
    """A removal stop(close=True) began has ended: a start asked meanwhile
    begins now."""
    global _closed
    with _lock:
        _closed = False
        again, _again["reason"] = _again["reason"], None
    if again:
        start(again)


def resume() -> None:
    """At startup: continue a walk a restart interrupted — not one Last.fm's
    verdict stopped (a hidden profile): asked again at every start, it was a
    call each restart that could only be refused again; Sync asks."""
    user = _account()
    if user and db_query_one("SELECT 1 AS x FROM lastfm_import WHERE username = %(u)s "
                             "AND walk_top_at IS NOT NULL AND last_error IS NULL", {"u": user}):
        start("resume")


def resume_below_budget() -> None:
    """After a canon pass: a walk the waiting room's budget paused goes on once
    the canon has placed enough of what waits."""
    if _state["budget"] and not _state["running"] and _pending_rows() < RESUME_BELOW:
        start("budget")


def _open_walk(cur, user: str) -> Dict[str, Any]:
    """The walk's bounds, fixing the top of a new one: now, or just before the
    listen in progress."""
    from playback.tracker import open_listen_started_at
    top = datetime.now(timezone.utc)
    playing = open_listen_started_at()
    if playing is not None:
        top = min(top, playing - timedelta(seconds=1))
    cur.execute("INSERT INTO lastfm_import (username) VALUES (%s) ON CONFLICT DO NOTHING", (user,))
    cur.execute("""
        UPDATE lastfm_import
           SET walk_top_at = COALESCE(walk_top_at, %(top)s),
               walk_cursor_at = CASE WHEN walk_top_at IS NULL THEN NULL ELSE walk_cursor_at END,
               walk_total = CASE WHEN walk_top_at IS NULL THEN NULL ELSE walk_total END,
               walk_fetched = CASE WHEN walk_top_at IS NULL THEN 0 ELSE walk_fetched END,
               last_error = NULL
         WHERE username = %(u)s
     RETURNING watermark_at, walk_top_at, walk_cursor_at, walk_total, walk_fetched
    """, {"top": top, "u": user})
    watermark, top, cursor, total, fetched = cur.fetchone()
    # A walk resumed re-reads the second its last page ended on, as the next
    # page would have (_store_page): those listens are no new reads, for the
    # count and the bound
    return {"watermark": watermark, "top": top, "cursor": cursor,
            "reread": cursor - timedelta(seconds=1) if cursor else None,
            "total": total, "fetched": fetched}


def _store_page(cur, user: str, items: List[Dict[str, Any]], walk: Dict[str, Any],
                before: datetime, oldest: datetime) -> List[str]:
    """One page into the waiting room (canon.scrobbles.enter_waiting_room)
    and the walk's position after it (`oldest`: the page's oldest scrobble).
    Returns the name keys that received scrobbles."""
    from canon.scrobbles import enter_waiting_room
    touched = enter_waiting_room(cur, items, "lastfm")
    # Next page: below this one's oldest second, re-reading that second (the
    # natural key absorbs it — a second can hold two scrobbles, split by the
    # page) unless the whole page sat in it. The re-read is not counted twice.
    walk["fetched"] += sum(1 for i in items if i["played_at"] != walk.get("reread"))
    cursor = oldest + timedelta(seconds=1)
    walk["cursor"], walk["reread"] = (cursor, oldest) if cursor < before else (oldest, None)
    cur.execute("""UPDATE lastfm_import SET walk_cursor_at = %s, walk_fetched = %s, walk_total = %s
                    WHERE username = %s""", (walk["cursor"], walk["fetched"], walk["total"], user))
    return touched


def _within(items: List[Dict[str, Any]], walk: Dict[str, Any], bound: int) -> "tuple[List[Dict[str, Any]], bool]":
    """The page's listens the walk's bound still has room for, newest first,
    and whether the bound ends the walk with them. The re-read second's
    listens are no new reads (_store_page)."""
    if not bound:
        return items, False
    room, kept, new = bound - walk["fetched"], [], 0
    for item in items:
        fresh = item["played_at"] != walk.get("reread")
        if fresh and new >= room:
            return kept, True
        kept.append(item)
        new += fresh
    return kept, new >= room


def _left_above(svc, session: Dict[str, str], watermark: datetime, below: datetime) -> int:
    """The listens a later walk the bound stopped leaves for good: those
    between the last sync's top and the walk's last page — each later walk
    starts LATE_SCROBBLE_WINDOW behind the top it takes. Last.fm's own count
    of them, one request; what the walk left behind the watermark is the
    last sync's own, read or counted then."""
    above = watermark + timedelta(seconds=1)
    if below <= above:
        return 0
    return svc.recent_tracks_page(session, below, above)["total"]


def _close_walk(cur, user: str, left: int) -> None:
    """The walk is over — read to its end, or to the bound with `left`
    listens still on Last.fm that no walk reads: a first walk's (no
    watermark yet) are the older years, counted anew; a later walk's join
    them."""
    cur.execute("""UPDATE lastfm_import
                      SET older_left = NULLIF(CASE WHEN watermark_at IS NULL THEN %(left)s
                                                   ELSE COALESCE(older_left, 0) + %(left)s END, 0),
                          watermark_at = walk_top_at, walk_top_at = NULL, walk_cursor_at = NULL,
                          last_sync_at = now(), last_error = NULL
                    WHERE username = %(u)s""", {"left": left, "u": user})


def _pending_rows() -> int:
    """Last.fm's own rows: the budget is its terms', and ListenBrainz's rows
    in the same room have none."""
    return int(db_query_one("SELECT count(*) AS n FROM pending_scrobbles WHERE source = 'lastfm'")["n"])


def _share_spent(frees_at: Optional[datetime]) -> str:
    """The import's own share of the Worker's history lane is spent (the
    Worker's word, lastfm.HISTORY). Draft words (WORDS-SITTING)."""
    when = f"after {frees_at.day} {frees_at:%B}" if frees_at else "later"
    return (f"The import's share of Last.fm requests is used up — Sync again {when}; "
            "it goes on where it stopped.")


def _shares_frees_at() -> Optional[datetime]:
    """When the history lane is the import's again: the time the Worker's
    refusal named or, for a word that left the share spent before any
    refusal, when that word renews."""
    row = db_query_one("""
        SELECT COALESCE(CASE WHEN frees_at > now() THEN frees_at END,
                        CASE WHEN renews_at > now() THEN renews_at END) AS at
          FROM lastfm_shares WHERE lane = 'history'""")
    return row["at"] if row else None


# Draft words (WORDS-SITTING): the older years' road, after the bound
_HIDDEN_PROFILE = ("Your Last.fm profile hides its recent listening — allow it in Last.fm's "
                   "privacy settings, then Sync again. Or bring your history in through "
                   "ListenBrainz: connect Last.fm on listenbrainz.org (Settings › Connect services), "
                   "then connect ListenBrainz here.")


def _run(user: str, reason: str) -> None:
    from api_cooldown import cooling_down
    from canon import scrobbles
    import lastfm_auth
    from lastfm import HISTORY, BudgetSpent, LastFmError, LastFmService, SourceUnavailable, budget_left
    pages = 0
    try:
        # A pass of the scrobble canon under way ends before this session reads
        # a page — the listens it placed meanwhile would be the newest pages';
        # none starts after it while the session runs (reading()).
        scrobbles.wait_for_pass()
        if cooling_down('lastfm'):
            # A refusal and an outage both arm it (LASTFM-LEDGER-1), so the
            # words name neither. Draft words (WORDS-SITTING Group 4).
            _set(paused="Last.fm is paused for this node — Sync again later.")
            return
        left = budget_left(HISTORY)
        if left is not None and left < 1:
            _set(paused=_share_spent(_shares_frees_at()))
            return
        session = lastfm_auth.held()
        if session is None:
            return
        with transaction() as cur:
            # Every write of the walk happens under the listens lock — the one
            # Remove deletes under — and only if Remove has not been asked
            # meanwhile: a walk stopping or a page in flight while Remove ran
            # can then never write after it, whatever the timing.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
            if _cancel.is_set():
                return
            walk = _open_walk(cur, user)
            # While this session reads, the names it stores wait outside the
            # MB slice stream (mb_slice_queries.pending_slice_names) and the
            # scrobble canon places none of them (canon.scrobbles._consume):
            # the walk reads the newest scrobbles first, and names asked or
            # listens placed mid-walk would be the most recent listens'. They
            # join when the session stops — done, paused or failed —, at the
            # stream's pace; the import wakes no cycle of its own.
            cur.execute("UPDATE lastfm_import SET reading_since = now() WHERE username = %s", (user,))
        svc = LastFmService(HISTORY)
        after = walk["watermark"] - LATE_SCROBBLE_WINDOW if walk["watermark"] else None
        # The account's name stays out of every line from INFO up: whose
        # history it is is the listener's, not the log's
        logger.info("Last.fm history: walk (%s) from %s", reason, (walk["cursor"] or walk["top"]).isoformat())
        _set(phase="fetching")
        from desktop.p2p import load_meter
        while not _cancel.is_set():
            # Between two pages, the last one committed: held while HQPlayer
            # plays here (LISTEN-YIELD-1); the scrobble canon waits the same
            load_meter.listening.hold(stop=_cancel.is_set)
            if _cancel.is_set():
                break
            if _pending_rows() >= PENDING_ROW_BUDGET:
                _set(paused="Waiting for the catalogue to place the scrobbles already fetched.",
                     budget=True)
                break
            before = walk["cursor"] or walk["top"] + timedelta(seconds=1)
            page = svc.recent_tracks_page(session, before, after)
            if walk["total"] is None:
                walk["total"] = page["total"]
            items = [i for i in page["items"] if i["played_at"] <= walk["top"]]
            items, bounded = _within(items, walk, page["bound"])
            # Asked before the page is kept: the page and the count land
            # together, or neither (a pause reads the page again)
            gap = (_left_above(svc, session, walk["watermark"],
                               min((i["played_at"] for i in items), default=before))
                   if bounded and walk["watermark"] else 0)
            oldest = page["oldest"] or before
            with transaction() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
                if _cancel.is_set():
                    break
                touched = _store_page(cur, user, items, walk, before, oldest)
                done = bounded or page["dated"] < PAGE_SIZE
                if done:
                    left = gap if walk["watermark"] else max(0, (walk["total"] or 0) - walk["fetched"])
                    _close_walk(cur, user, left if bounded else 0)
            pages += 1
            if touched:
                # The names a pass takes once the session stops.
                scrobbles.wake(names=touched)
            total = max(min(walk["total"] or 0, page["bound"] or walk["total"] or 0), walk["fetched"])
            _set(progress=f"{walk['fetched']:,} of {total:,} scrobbles read",
                 pct=int(walk["fetched"] * 100 / total) if total else None)
            if done:
                logger.info("Last.fm history: walk complete — %d scrobbles read in %d pages%s",
                            walk["fetched"], pages,
                            f", the newest {page['bound']:,} of {walk['total']:,}" if bounded else "")
                _set(phase="done")
                break
    except BudgetSpent as e:
        logger.info("Last.fm history: its share of requests is spent after %d pages — "
                    "the walk resumes on a sync once it frees", pages)
        _set(paused=_share_spent(e.frees_at))
    except SourceUnavailable as e:
        logger.info("Last.fm history: source unavailable after %d pages (%s) — the walk resumes "
                    "on the next sync", pages, e)
        _set(paused="Last.fm is not answering — Sync again later; the import resumes where it stopped.")
    except Exception as e:
        if not (lastfm_auth.rejects_session(e) or isinstance(e, LastFmError)):
            logger.error("Last.fm history walk failed: %s", e, exc_info=True)
            _set(error=f"The import failed: {e}")
            return
        if lastfm_auth.rejects_session(e):
            lastfm_auth.session_rejected()
            message = "Last.fm no longer accepts this node's connection — connect it again, then Sync."
        elif e.code == _PRIVATE_PROFILE:
            message = _HIDDEN_PROFILE
        else:
            message = f"Last.fm refused the history: {e}"
        logger.warning("Last.fm history: %s", message)
        db_execute("UPDATE lastfm_import SET last_error = %s WHERE username = %s", (message, user))
        _set(error=message)
    finally:
        with _lock:
            _state["running"] = False
            again, _again["reason"] = _again["reason"], None
        if _state["phase"] not in ("done",):
            _state["phase"] = "idle"
        # The scrobble canon placed nothing while the session ran; it holds no
        # more (reading() is this process's own flag, cleared above), whatever
        # the row below — the MB slice stream's view — meets on its way.
        scrobbles.wake(names=())
        _notify()
        db_execute("UPDATE lastfm_import SET reading_since = NULL WHERE username = %s", (user,))
        if again:
            start(again)


def reading() -> bool:
    """Whether an import session runs in this process — from start(), before
    its thread reads a page, to its end, whatever it reads or writes on the
    way: the scrobble canon's hold. The row's `reading_since` is the same fact
    for the MB slice stream, which reads it from another process."""
    return bool(_state["running"])


def reset_reading() -> None:
    """At startup, before the scrobble canon and resume(): no session reads in
    a process that has just started, whatever one that ended without its
    `finally` left."""
    db_execute("UPDATE lastfm_import SET reading_since = NULL WHERE reading_since IS NOT NULL")


def remove_imported() -> Dict[str, int]:
    """The owner's explicit "Remove imported history": stop the walk, then
    delete every listen and waiting scrobble the Last.fm import brought in and
    its cursor (canon.scrobbles.remove_source). Native plays are untouched; a later Sync
    brings the history back. Nothing waits for the walk's thread: it writes
    only under the listens lock and only while not cancelled, so once this
    transaction holds the lock no page of it can land afterwards. A connected
    ListenBrainz account reads its history again at once."""
    import listenbrainz_history
    from canon import scrobbles
    with scrobbles.REMOVAL:
        done = False
        try:
            stop(close=True)
            # The other import's session too, before the lock: remove_source
            # clears its bounds, and a write of it waiting on the lock would
            # land after
            listenbrainz_history.stop(close=True)
            with transaction() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
                removed = scrobbles.remove_source(cur, "lastfm")
                cur.execute("DELETE FROM lastfm_import")
            done = True
            logger.info("Last.fm history removed: %d listens over %d tracks, %d waiting",
                        removed["listens"], removed["tracks"], removed["waiting"])
            _set(phase="idle", progress="", pct=None, error=None, paused=None, budget=False)
        finally:
            opened()
            if done:
                listenbrainz_history.reopen("the other history removed")
            else:
                listenbrainz_history.opened()
    return {"listens": removed["listens"], "sessions": removed["sessions"],
            "waiting": removed["waiting"]}
