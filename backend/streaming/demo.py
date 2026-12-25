"""The demo policy: the demo channel (a provider with ``manifest.demo_limited``
— YouTube) streams a track in full at most ONCE. Streaming here is an
acquaintance tool, not a free replacement for a streaming service; past its
one listen a track does not stream from the demo channel again — it is
`heard` (routers/player.py), and only a full-length provider that is not
demo-limited (a bring-your-own module) still plays it. No excerpt stands in:
the host serves none (streaming/base.py, contract 4).

One ledger (``demo_plays``: track_id, provider, played_at — life data, backed
up and merged, never synced) and three readers/writers of it:

- the resolve waterfall (routers/player.py) asks ``consumed`` once per pass
  and builds a spent track's chain WITHOUT its demo-limited providers, so the
  chain holds what is left — often nothing: the track is heard;
- the media proxy asks ``link_admissible`` before every chain link it is
  about to fetch — a chain is a plan made at resolve time, the decision "may
  this stream from the demo channel NOW" belongs to the moment the bytes are
  fetched;
- the status observer spends the listen the moment it passes
  CONSUMED_FRACTION — `consumed` counts it from then on; the row is the
  listens' writer's (playback.tracker), never the status thread's, and one
  the database did not take is owed until it does (since 2026-12-25: refused
  once, it was never written, and the track streamed in full again) — and
  when that listen ends drops the spent buffer
  from the proxy: a replay refetches, and the gate walks it past the demo
  channel — to a provider still admitted, or to `heard`. The slot that
  played it is spent: the fetch lane never fetches
  it again unasked (the queue's row reads nothing, as any played row;
  B-479); the same track queued again ahead, or Previous back onto it, asks
  anew past the demo channel. What an output has already buffered for itself (a browser blob,
  a renderer's cache) is beyond reach — a documented limit, not a hole in
  the ledger.

A listen is counted by position, not by the tracker's high-water mark: a
seek to the last tenth is a listener who has heard what they came for.

The listen is the track's, whatever id it has: a streamed slot keeps the one it
was queued with, and the canon may rename or merge the track under it. The row
is written to the track that id names now, and every question is answered by
the track the asked id names now, in the ids it was asked with
(play_stats.track_now_sql, as the history does) — since 2026-12-25 (B-643).
"""
from __future__ import annotations

import logging
import threading
from typing import Iterable, Optional

from psycopg2.extras import RealDictCursor

from db_pool import NO_ANSWER, db_query, transaction
from play_stats import hold_track, track_now_sql
from playback import tracker

from .events import preview_events

logger = logging.getLogger(__name__)

CONSUMED_FRACTION = 0.9


_lock = threading.Lock()
# The id its slot knows a track by → provider: spent, its row not written yet
_owed: dict = {}


# ---- the ledger --------------------------------------------------------

# A track is asked about by the id a slot was queued with, a page's by the one
# it has now, and owed by either: each is read as the track it names now
_CONSUMED_SQL = f"""
    SELECT asked.id::text AS id
      FROM (SELECT a.id, {track_now_sql("a.id")} AS track_id
              FROM unnest(CAST(%(ids)s AS uuid[])) AS a(id)) asked
     WHERE asked.track_id IN (SELECT track_id FROM demo_plays)
        OR asked.track_id IN (SELECT {track_now_sql("o.id")}
                                FROM unnest(CAST(%(owed)s AS uuid[])) AS o(id))"""


def consumed(track_ids: Iterable[str]) -> set:
    """The ids among `track_ids` whose track's demo listen is spent."""
    ids = {str(t) for t in track_ids if t}
    # What is owed first: a row written between the two reads is in the second
    with _lock:
        owed = sorted(_owed)
    known = ids.intersection(owed)
    left = sorted(ids - known)
    if not left:
        return known
    return known | {r["id"] for r in db_query(_CONSUMED_SQL, {"ids": left, "owed": owed})}


def mark_consumed(track_id: str, provider_id: str) -> None:
    with _lock:
        _owed[track_id] = provider_id
    logger.info("demo listen spent: track %s via %s — it does not stream from the demo "
                "channel again", track_id, provider_id)
    tracker.hand_over(_write_owed)
    preview_events.ping()   # the open album page re-reads availability → the row's heard line


def write_what_is_owed() -> None:
    """What the database did not take is tried once more: it is back (the
    files listener's connect), or the node stops and the debt would go with
    the process (PlaybackManager.persist_owed)."""
    with _lock:
        owes = bool(_owed)
    if owes:
        tracker.hand_over(_write_owed)


_SPENT_TRACK = track_now_sql("%(t)s::uuid")


def _write_owed() -> None:
    """Each row against the track the id names now, as a listen's
    (play_stats.hold_track): the canon may have renamed or merged it while
    its slot stood in the queue. One whose track is gone has no row to have,
    and stays owed: its slot may still ask, and the same track found again
    has the same id."""
    with _lock:
        owed = list(_owed.items())
    for track_id, provider_id in owed:
        try:
            with transaction(cursor_factory=RealDictCursor) as cur:
                track = hold_track(cur, _SPENT_TRACK, {"t": track_id})
                if track is not None:
                    cur.execute("INSERT INTO demo_plays (track_id, provider) VALUES (%(t)s::uuid, %(p)s) "
                                "ON CONFLICT (track_id) DO NOTHING", {"t": track, "p": provider_id})
        except NO_ANSWER as e:
            logger.warning("%d spent demo listen(s) not in the ledger yet, the database did not take them: %s",
                           len(_owed), str(e).strip())
            return
        except Exception:
            logger.exception("the spent demo listen of track %s is not in the ledger: "
                             "it counts until the node stops", track_id)
            continue
        if track is None:
            logger.warning("the spent demo listen of track %s is not in the ledger, the track is gone: "
                           "it counts until the node stops", track_id)
            continue
        with _lock:
            del _owed[track_id]


def admits(provider, track_id: Optional[str], spent: set) -> bool:
    """Whether `provider` may serve `track_id`, given the spent set a pass
    read up front — the resolve waterfall's per-link test."""
    return not (provider.manifest.demo_limited and track_id in spent)


def link_admissible(provider, query) -> bool:
    """The media proxy's fetch-time gate (MediaProxy.link_admissible): one
    ledger lookup, only for a demo-limited provider."""
    if not provider.manifest.demo_limited or not query.track_id:
        return True
    return not consumed([query.track_id])


# ---- the listen ----------------------------------------------------------

_watch: Optional[dict] = None    # the demo-channel listen in progress


def _demo_provider_id(item) -> Optional[str]:
    """The item's provider id when the item plays a full-length stream from a
    demo-limited provider — the only kind of play this policy watches. Read
    off the slot's way in (QueueItem.stream_token), never off how it was
    queued: a slot that is the track itself, or stands in for a copy this
    output cannot reach, streams as a queued stream does (2026-11-22; before
    it such a listen was never spent)."""
    if item is None or not item.stream_token or not item.track_id:
        return None
    from . import service
    prov = service.get_provider(item.provider) if item.provider else None
    return item.provider if prov is not None and prov.manifest.demo_limited else None


def _drop_buffer(track_id: str) -> None:
    from . import service
    proxy = service.get_proxy()
    if proxy is not None and proxy.drop_audio(track_id):
        logger.info("demo buffer dropped: track %s — a replay refetches past the demo channel",
                    track_id)


def status_observer(new_data: dict, item) -> None:
    """PlaybackManager status observer (subscribe_status): runs on the active
    output's status thread, after the tracker, on every tick."""
    global _watch
    state = new_data.get("state")
    provider_id = _demo_provider_id(item)
    tid = item.track_id if provider_id else None
    ended = None
    mark = False
    with _lock:
        if _watch is not None and (_watch["track_id"] != tid or state == "stopped"):
            ended, _watch = _watch, None
        if tid is not None and state != "stopped":
            if _watch is None:
                _watch = {"track_id": tid, "provider": provider_id, "marked": False}
            length = new_data.get("length") or 0.0
            position = new_data.get("position") or 0.0
            if (not _watch["marked"] and state == "playing" and length > 0
                    and position / length >= CONSUMED_FRACTION):
                _watch["marked"] = mark = True
    if ended is not None and ended["marked"]:
        _drop_buffer(ended["track_id"])
    if mark:
        mark_consumed(tid, provider_id)
