"""The owner's ListenBrainz listening history, imported.

When the person connects their ListenBrainz account (their user token) — and
whenever they press Sync — this module brings their listens into the waiting
room (`pending_scrobbles`, source 'listenbrainz') through
canon.scrobbles.enter_waiting_room, where the scrobble canon places them on
canonical tracks exactly as it places Last.fm's. LOCAL-ONLY like Last.fm's:
nothing of the history leaves the node but the owner's own `.sbk`.

How the history is read is ListenBrainz's own rule (core.html: "To retrieve
a user's entire listening history, use the export API. Do not scrape or
paginate through the user's entire history using the listens endpoint."):

- **The first time, the export.** The connection asks ListenBrainz for an
  export of every listen up to that moment; ListenBrainz builds a ZIP of
  `listens/<year>/<month>.jsonl` in its own time and pushes nothing — it
  emails the person. The export's waiter asks its status on the schedule
  ListenBrainz prescribes to clients (30 s, growing to 120 s, jittered).
  **This is the one stated exception to the rule that bans polling:** that
  rule is about our own state, whose mutating party can send us an event;
  here the other party offers no event to a client and prescribes this very
  schedule. It is no precedent for our own state. One waiter per pending
  export, persisted (`listenbrainz_import.export_*`): a restart resumes it
  and never asks for a second export. It ends at completed, failed, expired
  or Disconnect, and holds no model and no transaction while it waits. The
  ZIP is written to disk as it arrives, read member by member and line by
  line (a long history on a Pi is never loaded whole), and removed once
  placed.
- **Every later sync, the listens endpoint, bounded** — "for recent listens,
  bounded queries, and incremental updates after importing an export": from
  now down to the watermark minus the late window, by `max_ts`, as the
  Last.fm walk moves (lastfm_history), its position in `listenbrainz_import`.

Sautium submits what it plays (listenbrainz_submit), so the history hands
this node's own listens back; a listen with a record of the same listen
here already (play_stats.same_listen) never enters the room, and the walk
stops short of the listen in progress, as Last.fm's does. Every write
happens under the listens lock and only while not cancelled, so Remove,
which takes that lock, never sees a page land after it (Disconnect stops the
session too; what it writes meanwhile is imported history, which Disconnect
keeps). While a
session reads — pages or the export's lines — the scrobble canon places
nothing (reading()) and the waiting names stay out of the MB slice stream
(`reading_since`): the names join at the stream's ordinary pace when the
session stops (G7 P2+), and the import wakes no network lane of its own.

No other timer: the triggers are the connection, the Sync button, a restart
that finds a session half done, and the other history's removal.
"""

import io
import json
import logging
import random
import re
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from db_pool import db_execute, db_query_one, transaction
from play_stats import LISTENS_LOCK_KEY

logger = logging.getLogger(__name__)

SOURCE = "listenbrainz"
# A listen may reach ListenBrainz late (an offline player, an import of its
# own); a sync reads this far behind its watermark, as Last.fm's does
LATE_WINDOW = timedelta(days=14)
# The export's status, asked on ListenBrainz's own schedule for clients
EXPORT_FIRST_ASK = 30.0
EXPORT_ASK_GROWTH = 1.5
EXPORT_ASK_CAP = 120.0
# Lines of the export placed per transaction
BATCH = 1000
EXPORT_DIR = Path(__file__).parent / "data" / "listenbrainz_export"

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MEMBER = re.compile(r"^listens/\d{4}/\d{1,2}\.jsonl$")

_state: Dict[str, Any] = {"running": False, "phase": "idle", "progress": "", "error": None,
                          "paused": None}
_cancel = threading.Event()
_reading = threading.Event()
_lock = threading.Lock()
# A start asked while a stopped session still winds down: the reason the
# next session begins with, at that session's end
_again: Dict[str, Optional[str]] = {"reason": None}
# A removal between its stop and its commit (stop(close=True)): a start asked
# meanwhile waits for its end (opened(), reopen()) — begun before it, the
# session would read the bounds the removal is about to clear
_closed = False
# The account generation the running session read its token at
# (listenbrainz_auth.credentials)
_session: Dict[str, int] = {"gen": -1}


class _Stopped(Exception):
    """The session was cancelled (Remove, Disconnect) between two steps."""


def _notify() -> None:
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def _set(**fields) -> None:
    _state.update(fields)
    _notify()


def _account() -> Optional[str]:
    import listenbrainz_auth
    name = listenbrainz_auth.user()
    return name.strip().lower() if name else None


# --------------------------------------------------------------------------
# A listen, as ListenBrainz writes it
# --------------------------------------------------------------------------

def _uuid(value: Any) -> Optional[str]:
    if isinstance(value, str) and _UUID.match(value.strip().lower()):
        return value.strip().lower()
    return None


def _first_uuid(values: Any) -> Optional[str]:
    if isinstance(values, list):
        for v in values:
            if _uuid(v):
                return _uuid(v)
    return None


def item(listen: Any) -> Optional[Dict[str, Any]]:
    """A listen of the listens endpoint or an export line, as the waiting
    room takes it; None when it carries no artist, title or time. The MBIDs
    are the client's own (`additional_info`) where it sent them, else
    ListenBrainz's mapping (`mbid_mapping`) — hints both."""
    if not isinstance(listen, dict):
        return None
    md = listen.get("track_metadata")
    at = listen.get("listened_at")
    if not isinstance(md, dict) or not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    artist, title = md.get("artist_name"), md.get("track_name")
    if not (isinstance(artist, str) and artist.strip() and isinstance(title, str) and title.strip()):
        return None
    try:
        played_at = datetime.fromtimestamp(int(at), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        # A time no clock reads: not a listen
        return None
    album = md.get("release_name")
    info = md.get("additional_info") if isinstance(md.get("additional_info"), dict) else {}
    mapping = md.get("mbid_mapping") if isinstance(md.get("mbid_mapping"), dict) else {}
    return {
        # Whole seconds: the export writes a float, the endpoint an integer
        "played_at": played_at,
        "artist": artist.strip()[:500], "title": title.strip()[:500],
        "album": album.strip()[:500] if isinstance(album, str) and album.strip() else None,
        "artist_mbid": _first_uuid(info.get("artist_mbids")) or _first_uuid(mapping.get("artist_mbids")),
        "album_mbid": _uuid(info.get("release_mbid")) or _uuid(mapping.get("release_mbid")),
        "track_mbid": None,
        "recording_mbid": _uuid(info.get("recording_mbid")) or _uuid(mapping.get("recording_mbid")),
    }


def export_lines(path: Path, seen: Optional[Dict[str, int]] = None) -> Iterator[Dict[str, Any]]:
    """Every listen of an export's ZIP, member by member and line by line —
    never the archive in memory. A line that is not a listen is passed over;
    `seen` counts the lines read and the listens they gave."""
    seen = seen if seen is not None else {}
    seen.setdefault("lines", 0)
    seen.setdefault("listens", 0)
    with zipfile.ZipFile(path) as zf:
        for name in sorted(n for n in zf.namelist() if _MEMBER.match(n)):
            with zf.open(name) as raw:
                for line in io.TextIOWrapper(raw, encoding="utf-8"):
                    if not line.strip():
                        continue
                    seen["lines"] += 1
                    try:
                        listen = item(json.loads(line))
                    except ValueError:
                        continue
                    if listen is not None:
                        seen["listens"] += 1
                        yield listen


# --------------------------------------------------------------------------
# Status and the session's life
# --------------------------------------------------------------------------

def status() -> Dict[str, Any]:
    """The session's live state plus what the database knows."""
    user = _account()
    row = db_query_one("""
        SELECT (SELECT count(*) FROM listening_history WHERE source = 'listenbrainz') AS imported,
               (SELECT count(*) FROM pending_scrobbles WHERE source = 'listenbrainz') AS waiting,
               i.last_sync_at, i.last_error, i.export_state::text AS export_state
          FROM (SELECT 1) one
          LEFT JOIN listenbrainz_import i ON i.username = %(u)s
    """, {"u": user})
    waiting = None
    if row["waiting"]:
        from canon import scrobbles
        waiting = scrobbles.waiting_breakdown(SOURCE)
    return {
        "waiting_why": waiting,
        "connected": user is not None,
        "running": bool(_state["running"]),
        "phase": _state["phase"],
        "progress": _state["progress"],
        "paused": _state["paused"],
        "error": _state["error"] or row["last_error"],
        "export": row["export_state"],
        "imported": int(row["imported"]),
        "waiting": int(row["waiting"]),
        "last_sync_at": row["last_sync_at"].isoformat() if row["last_sync_at"] else None,
    }


def start(reason: str) -> bool:
    """Begin (or continue) the session for the connected account. Single
    flight: False when one is already running or no account is connected."""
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
            # Stopped (a new token) and not yet ended: its end begins this one
            _again["reason"] = reason
            return True
        _cancel.clear()
        _state.update(running=True, phase="starting", progress="", error=None, paused=None)
        threading.Thread(target=_run, args=(user, reason), daemon=True,
                         name="listenbrainz-history").start()
    _notify()
    return True


def reopen(reason: str) -> None:
    """The other history was removed and this one's bounds cleared
    (canon.scrobbles.remove_source) — its remover stopped this session
    (stop()) before it took the listens lock, so nothing of it lands after
    the clear: a session still winding down begins again at its end, reading
    the whole history; none running, one begins."""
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


def stop(close: bool = False) -> None:
    """End the session in progress (Remove, Disconnect): its waiter wakes at
    once, and no page lands after the caller next takes the listens lock. A
    start asked before it is forgotten; with `close` (a removal), one asked
    after it waits for the removal's end."""
    global _closed
    with _lock:
        _again["reason"] = None
        _closed = _closed or close
    _cancel.set()
    from desktop.p2p import load_meter
    load_meter.listening.interrupt()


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
    """At startup, before the scrobble canon's consumer: continue an export
    being waited for or placed, or a walk a restart interrupted — a walk's
    session holds the canon from this moment, so no pass places the part it
    read before the restart while it reads on. What a killed process left
    of a download goes first: nothing else runs yet, and a resumed export is
    downloaded afresh."""
    if EXPORT_DIR.is_dir():
        for leftover in EXPORT_DIR.iterdir():
            if leftover.is_file() or leftover.is_symlink():
                leftover.unlink(missing_ok=True)
            else:
                logger.warning("ListenBrainz history: %s in the export folder is not this node's file",
                               leftover.name)
    user = _account()
    row = db_query_one("""SELECT export_id, walk_top_at FROM listenbrainz_import
                           WHERE username = %(u)s""", {"u": user}) if user else None
    if row and (row["export_id"] is not None or row["walk_top_at"] is not None):
        if row["export_id"] is None:
            _reading.set()
        start("resume")


def reading() -> bool:
    """Whether this process stores listens of the history now — pages or the
    export's lines: the scrobble canon's hold (canon.scrobbles._take_scope).
    The export's waiter is not reading: a pass may run while ListenBrainz
    builds the archive."""
    return _reading.is_set()


def reset_reading() -> None:
    """At startup: no session reads in a process that has just started."""
    db_execute("UPDATE listenbrainz_import SET reading_since = NULL WHERE reading_since IS NOT NULL")


class _Reading:
    """The span a session stores listens in: the canon's hold and the slice
    stream's (`reading_since`) from its start to its end, whatever ends it."""

    def __init__(self, user: str):
        self.user = user

    def __enter__(self):
        from canon import scrobbles
        _reading.set()
        # A pass under way ends before this session stores a listen; none
        # starts after it while the session reads (reading())
        scrobbles.wait_for_pass()
        db_execute("UPDATE listenbrainz_import SET reading_since = now() WHERE username = %s",
                   (self.user,))
        return self

    def __exit__(self, *exc):
        from canon import scrobbles
        db_execute("UPDATE listenbrainz_import SET reading_since = NULL WHERE username = %s",
                   (self.user,))
        _reading.clear()
        scrobbles.wake(names=())
        return False


def _locked(cur) -> None:
    """The listens lock, then the cancellation: what a session writes lands
    before a Remove or Disconnect or not at all — nor once the account it
    read its token for is replaced or gone (a start that raced a stop)."""
    import listenbrainz_auth
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
    if _cancel.is_set() or not listenbrainz_auth.current(_session["gen"]):
        raise _Stopped()


def _check() -> None:
    """Before a request with the session's token: none once the session is
    stopped or its account replaced or gone."""
    import listenbrainz_auth
    if _cancel.is_set() or not listenbrainz_auth.current(_session["gen"]):
        raise _Stopped()


def _store(user: str, items: List[Dict[str, Any]]) -> None:
    """One batch into the waiting room, under the lock."""
    from canon import scrobbles
    with transaction() as cur:
        _locked(cur)
        touched = scrobbles.enter_waiting_room(cur, items, SOURCE)
    if touched:
        # The names a pass takes once the session stops
        scrobbles.wake(names=touched)


def _row(user: str) -> Dict[str, Any]:
    if _cancel.is_set():
        raise _Stopped()
    db_execute("INSERT INTO listenbrainz_import (username) VALUES (%s) ON CONFLICT DO NOTHING", (user,))
    return db_query_one("""SELECT watermark_at, export_id, export_state::text AS export_state,
                                  export_top_at, export_asked, walk_top_at, walk_cursor_at, walk_fetched
                             FROM listenbrainz_import WHERE username = %(u)s""", {"u": user})


def _top() -> datetime:
    """Now — or just before the listen in progress, whose submission may be
    on ListenBrainz already while its history row is written only when it
    ends."""
    from playback.tracker import open_listen_started_at
    top = datetime.now(timezone.utc).replace(microsecond=0)
    playing = open_listen_started_at()
    if playing is not None:
        top = min(top, playing.replace(microsecond=0) - timedelta(seconds=1))
    return top


def _run(user: str, reason: str) -> None:
    import listenbrainz_api as api
    import listenbrainz_auth
    try:
        token, _session["gen"] = listenbrainz_auth.credentials()
        name = listenbrainz_auth.user()
        if token is None or name is None:
            return
        db_execute("UPDATE listenbrainz_import SET last_error = NULL WHERE username = %s", (user,))
        row = _row(user)
        # The account's name stays out of every line from INFO up: it opens a
        # public listening history, and a log may go to Support
        logger.info("ListenBrainz history: session (%s)", reason)
        if row["watermark_at"] is None:
            if not _from_export(user, name, token, row):
                return
            row = _row(user)
        _walk(user, name, token, row)
        _set(phase="done")
    except _Stopped:
        logger.info("ListenBrainz history: session stopped")
    except api.Unauthorized:
        if not listenbrainz_auth.current(_session["gen"]):
            # The token of an account since replaced or disconnected
            return
        listenbrainz_auth.token_refused(_session["gen"])
        _fail(user, "ListenBrainz no longer accepts this token — paste a new one, then Sync.")
    except api.RateLimited as e:
        logger.info("ListenBrainz history: rate limited (%s) — resumes on the next sync", e)
        _set(paused="ListenBrainz asked this node to slow down — Sync again in a minute.")
    except api.Unavailable as e:
        logger.info("ListenBrainz history: source unavailable (%s) — resumes on the next sync", e)
        _set(paused="ListenBrainz is not answering — Sync again later; the import resumes where it stopped.")
    except api.NotFound:
        _fail(user, "ListenBrainz does not know this account's listens.")
    except Exception as e:
        logger.error("ListenBrainz history session failed: %s", e, exc_info=True)
        _set(error=f"The import failed: {e}")
    finally:
        if _reading.is_set():
            # A resumed walk's hold, when the session ended before it read
            from canon import scrobbles
            _reading.clear()
            scrobbles.wake(names=())
        with _lock:
            _state["running"] = False
            again, _again["reason"] = _again["reason"], None
        if _state["phase"] != "done":
            _state["phase"] = "idle"
        _notify()
        if again:
            start(again)


def _fail(user: str, message: str) -> None:
    logger.warning("ListenBrainz history: %s", message)
    db_execute("UPDATE listenbrainz_import SET last_error = %s WHERE username = %s", (message, user))
    _set(error=message)


# --------------------------------------------------------------------------
# The export
# --------------------------------------------------------------------------

def _ask_delay(asked: int) -> float:
    """The wait before the status ask after `asked` asks: ListenBrainz's
    schedule for clients — 30 s, growing to 120 s, with jitter."""
    # The power bounded before the cap: past a dozen asks it is the cap anyway
    grown = EXPORT_FIRST_ASK * EXPORT_ASK_GROWTH ** min(asked, 12)
    return min(EXPORT_ASK_CAP, grown) * random.uniform(0.85, 1.15)


def _save_export(user: str, export: Optional[Dict[str, Any]], **fields) -> None:
    """The export's job as the row keeps it — under the listens lock and only
    while not cancelled, as every write of a session: a Remove (which clears
    it) never sees it written back after it."""
    if export is None:
        sql, params = ("""UPDATE listenbrainz_import SET export_id = NULL, export_state = NULL,
                                                        export_top_at = NULL, export_asked = 0
                           WHERE username = %(u)s""", {"u": user})
    else:
        sets = ["export_id = %(id)s", "export_state = %(state)s::listenbrainz_export_state"]
        params = {"id": export["export_id"], "state": export["status"], "u": user}
        for k, v in fields.items():
            sets.append(f"{k} = %({k})s")
            params[k] = v
        sql = f"UPDATE listenbrainz_import SET {', '.join(sets)} WHERE username = %(u)s"
    with transaction() as cur:
        _locked(cur)
        cur.execute(sql, params)


def _pending(api, token: str) -> Optional[Dict[str, Any]]:
    """An export of this account ListenBrainz is still building (one the
    person asked for on the site, or this node's own whose answer was lost):
    ListenBrainz keeps one at a time."""
    return next((e for e in api.exports(token) if e["status"] in ("waiting", "in_progress")), None)


def _from_export(user: str, name: str, token: str, row: Dict[str, Any]) -> bool:
    """The whole history through ListenBrainz's export: asked once, waited
    for, downloaded, placed, removed. Returns True once the history up to the
    export's top is placed (the watermark set), False when the session ends
    without it (the export failed or is gone; the next sync asks anew)."""
    import listenbrainz_api as api
    if row["export_id"] is None:
        top = _top()
        _set(phase="exporting", progress="Asking ListenBrainz for your history…")
        _check()
        try:
            export = api.create_export(token, int(top.timestamp()))
        except api.Refused:
            export = _pending(api, token)
            if export is None:
                raise
            if export.get("start_time") is not None:
                # One the person asked for on the site, of a part of the
                # history: not the whole, and ListenBrainz builds one at a time
                _fail(user, "ListenBrainz is preparing another export of your history — "
                            "Sync again once it is ready.")
                return False
            # The whole history, asked elsewhere: its top is its end where it
            # names one, else this moment; the walk after it reads on from there
            top = _export_top(export) or top
        _save_export(user, export, export_top_at=top, export_asked=0)
        row = _row(user)
    export = {"export_id": row["export_id"], "status": row["export_state"]}
    asked = row["export_asked"]
    wait = 0.0
    while export["status"] in ("waiting", "in_progress"):
        _set(phase="exporting",
             progress="ListenBrainz is preparing your history — this can take a while.")
        if _cancel.wait(max(wait, _ask_delay(asked))):
            raise _Stopped()
        _check()
        asked += 1
        try:
            export = api.export_status(token, export["export_id"])
            wait = 0.0
        except api.NotFound:
            _save_export(user, None)
            _fail(user, "ListenBrainz no longer has the export of your history — Sync asks for a new one.")
            return False
        except api.Unavailable as e:
            # Not an answer about the export: the next ask on the schedule —
            # after ListenBrainz's own pause, where it named one (a 429)
            logger.info("ListenBrainz history: the export's status not read (%s) — asked again", e)
            wait = getattr(e, "retry_after", 0.0)
            continue
        _save_export(user, export, export_asked=asked)
    if export["status"] == "failed":
        _save_export(user, None)
        _fail(user, "ListenBrainz could not prepare your history — Sync asks again.")
        return False
    return _place_export(user, name, token, export["export_id"])


def _export_top(export: Dict[str, Any]) -> Optional[datetime]:
    end = export.get("end_time")
    if isinstance(end, (int, float)) and not isinstance(end, bool):
        return datetime.fromtimestamp(int(end), tz=timezone.utc)
    return None


def _has_listens(user: str, name: str, token: str) -> bool:
    """Whether the account holds a listen up to the export's top — asked of
    the listens endpoint, where an export gave none."""
    import listenbrainz_api as api
    _check()
    top = _row(user)["export_top_at"]
    return bool(api.listens(name, max_ts=int(top.timestamp()) + 1, token=token))


def _download(api, token: str, export_id: int, part: Path) -> None:
    """The ZIP into `part`; a part written is the person's listens, so one a
    failure cut short is never left behind."""
    try:
        with open(part, "wb") as out:
            api.download_export(token, export_id, out)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def _place_export(user: str, name: str, token: str, export_id: int) -> bool:
    """The completed export downloaded to the spool, its listens placed batch
    by batch, the file removed, the watermark moved to the export's top, the
    export deleted on ListenBrainz's side (it is the person's copy of their
    data, made for this node). False when ListenBrainz no longer has it."""
    import listenbrainz_api as api
    from desktop.p2p import load_meter
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"{int(export_id)}.zip"
    part = path.with_suffix(".part")
    _set(phase="downloading", progress="Downloading your history from ListenBrainz…")
    tries = 0
    while True:
        _check()
        try:
            _download(api, token, export_id, part)
            break
        except api.NotFound:
            _save_export(user, None)
            _fail(user, "ListenBrainz no longer has the export of your history — Sync asks for a new one.")
            return False
        except api.Unavailable as e:
            # Asked again on the waiter's schedule: the export is ListenBrainz's
            # for 30 days, and only Disconnect or Remove ends the wait for it
            logger.info("ListenBrainz history: the export not downloaded (%s) — asked again", e)
            if _cancel.wait(max(getattr(e, "retry_after", 0.0), _ask_delay(tries))):
                raise _Stopped()
            tries += 1
    part.replace(path)
    try:
        placed = 0
        with _Reading(user):
            _set(phase="reading", progress="Reading your listens…")
            batch: List[Dict[str, Any]] = []
            seen: Dict[str, int] = {}
            for listen in export_lines(path, seen):
                batch.append(listen)
                if len(batch) >= BATCH:
                    # Between two batches, the last one committed: held while
                    # HQPlayer plays here (LISTEN-YIELD-1)
                    load_meter.listening.hold(stop=_cancel.is_set)
                    _store(user, batch)
                    placed += len(batch)
                    batch = []
                    _set(progress=f"{placed:,} listens read")
            if batch:
                _store(user, batch)
                placed += len(batch)
            if not seen["listens"] and _has_listens(user, name, token):
                # Not one listen, and ListenBrainz holds some up to the
                # export's top: a form this release does not read (another
                # layout, another line). The watermark stays, so nothing of
                # it is taken as read
                logger.error("ListenBrainz history: the export gave no listen (%d lines read)",
                             seen["lines"])
                _save_export(user, None)
                _fail(user, "The export of your history could not be read — Sautium may need an update.")
                return False
            if seen["lines"] > seen["listens"]:
                logger.warning("ListenBrainz history: %d of the export's lines were not listens",
                               seen["lines"] - seen["listens"])
            with transaction() as cur:
                _locked(cur)
                # The walk after it starts afresh from its own top: a cursor
                # an earlier walk left would skip what lies above it
                cur.execute("""UPDATE listenbrainz_import
                                  SET watermark_at = export_top_at, export_id = NULL, export_state = NULL,
                                      export_top_at = NULL, export_asked = 0, last_sync_at = now(),
                                      walk_top_at = NULL, walk_cursor_at = NULL, walk_fetched = 0
                                WHERE username = %s""", (user,))
        logger.info("ListenBrainz history: the export placed — %d listens read", placed)
    finally:
        path.unlink(missing_ok=True)
    _check()
    try:
        api.delete_export(token, export_id)
    except (api.Unavailable, api.NotFound) as e:
        # ListenBrainz drops it by itself after 30 days
        logger.warning("ListenBrainz history: the export was not deleted on ListenBrainz (%s)", e)
    return True


# --------------------------------------------------------------------------
# The walk: what is new since the watermark
# --------------------------------------------------------------------------

def _walk(user: str, name: str, token: str, row: Dict[str, Any]) -> None:
    """From the walk's top (fixed at its start: now, or before the listen in
    progress) down to the watermark minus the late window, a page of the
    listens endpoint at a time; its position kept, so a restart resumes it."""
    import listenbrainz_api as api
    from desktop.p2p import load_meter
    after = row["watermark_at"] - LATE_WINDOW
    top = row["walk_top_at"] or _top()
    cursor = (row["walk_top_at"] and row["walk_cursor_at"]) or top + timedelta(seconds=1)
    fetched = row["walk_fetched"] if row["walk_top_at"] else 0
    with transaction() as cur:
        _locked(cur)
        cur.execute("UPDATE listenbrainz_import SET walk_top_at = %s, walk_cursor_at = %s "
                    "WHERE username = %s", (top, row["walk_top_at"] and row["walk_cursor_at"], user))
    _set(phase="fetching", progress="")
    with _Reading(user):
        while True:
            load_meter.listening.hold(stop=_cancel.is_set)
            _check()
            try:
                page = api.listens(name, max_ts=int(cursor.timestamp()), token=token)
            except api.RateLimited as e:
                # The window spent (by this walk or the outbox): ListenBrainz's
                # own Reset-In, then the same page
                if _cancel.wait(e.retry_after):
                    raise _Stopped()
                continue
            items = [i for i in (item(x) for x in page) if i is not None]
            oldest = min((i["played_at"] for i in items), default=None)
            keep = [i for i in items if after < i["played_at"] <= top]
            done = len(page) < api.PAGE_SIZE or oldest is None or oldest <= after
            with transaction() as cur:
                _locked(cur)
                from canon import scrobbles
                touched = scrobbles.enter_waiting_room(cur, keep, SOURCE)
                fetched += len(keep)
                # Next page: below this one's oldest second, re-reading that
                # second (a second may hold two listens, split by the page)
                # unless the whole page sat in it
                if oldest is not None:
                    cursor = oldest + timedelta(seconds=1) if oldest + timedelta(seconds=1) < cursor \
                        else oldest
                if done:
                    cur.execute("""UPDATE listenbrainz_import
                                      SET watermark_at = walk_top_at, walk_top_at = NULL,
                                          walk_cursor_at = NULL, walk_fetched = 0, last_sync_at = now()
                                    WHERE username = %s""", (user,))
                else:
                    cur.execute("""UPDATE listenbrainz_import SET walk_cursor_at = %s, walk_fetched = %s
                                    WHERE username = %s""", (cursor, fetched, user))
            if touched:
                scrobbles.wake(names=touched)
            _set(progress=f"{fetched:,} new listens read")
            if done:
                logger.info("ListenBrainz history: walk complete — %d listens read", fetched)
                return


# --------------------------------------------------------------------------
# Remove
# --------------------------------------------------------------------------

def remove_imported() -> Dict[str, int]:
    """The owner's explicit "Remove imported history" for ListenBrainz: the
    session stopped, every listen and waiting scrobble it brought removed
    (canon.scrobbles.remove_source), its cursor cleared — the export too, so
    a later Sync reads the whole history again. Native plays are untouched.
    A connected Last.fm account reads its history again at once."""
    import lastfm_history
    from canon import scrobbles
    with scrobbles.REMOVAL:
        done = False
        try:
            stop(close=True)
            # The other import's session too, before the lock: remove_source
            # clears its bounds, and a write of it waiting on the lock would
            # land after
            lastfm_history.stop(close=True)
            with transaction() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (LISTENS_LOCK_KEY,))
                removed = scrobbles.remove_source(cur, SOURCE)
                cur.execute("""UPDATE listenbrainz_import
                                  SET watermark_at = NULL, export_id = NULL, export_state = NULL,
                                      export_top_at = NULL, export_asked = 0, walk_top_at = NULL,
                                      walk_cursor_at = NULL, walk_fetched = 0, last_error = NULL""")
            done = True
            logger.info("ListenBrainz history removed: %d listens over %d tracks, %d waiting",
                        removed["listens"], removed["tracks"], removed["waiting"])
            _set(phase="idle", progress="", error=None, paused=None)
        finally:
            opened()
            if done:
                lastfm_history.reopen("the other history removed")
            else:
                lastfm_history.opened()
    return {"listens": removed["listens"], "sessions": removed["sessions"], "waiting": removed["waiting"]}
