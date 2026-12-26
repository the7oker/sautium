"""
Listening sessions (queue-lifetime snapshots) — the archival core.

Each destructive play archives the live queue as a snapshot and opens a new
active session — or, a Play from Listening history, makes the session it
plays the active one again (B-503): the same session goes on, its card on
top, and its next archive grows its snapshot (grown_snapshot) rather than
writing a second card. Snapshots are captured at the instant the queue is
replaced; `origin` (how the queue started) is the one fact the player
itself doesn't know, so it rides on the active-session marker. Reading the
live queue is the caller's job (routers/player.py) — this module owns the
transactional archive/open logic and the session card derivation.
"""

import logging
import threading
import time
import uuid
from collections import deque
from datetime import timedelta
from itertools import groupby
from typing import NamedTuple, Optional

from psycopg2.extras import execute_values

from db_pool import (
    db_query as _db_query,
    db_execute as _db_execute,
    get_conn as _get_conn,
)
from play_stats import listen_track_sql
from sql_queries import live_spans, shown_cover, song_order, song_place
from playback import tracker

logger = logging.getLogger(__name__)

_SESSION_ORIGINS = ("album", "track", "radio", "mix")
# Idempotent-replay window: a destructive play of the same origin within this
# many seconds of the active session opening is treated as a duplicate (double-
# tapped "Play all", a retried request) and skipped. Beyond it, replaying the
# same album/track from its page is a genuinely new listen and opens a fresh
# session — so re-playing a track minutes later isn't swallowed into the stale
# one. A Play from Listening history needs it for nothing but the cost: it
# names the session it goes on with, so a second Play of the same one — the
# session already the active one — archives it into itself and makes it the
# active one again, one card at any distance (B-503).
_SESSION_DEDUP_WINDOW_SEC = 30

# What the card and the snapshot's guard read of a session's row
_HEADER = ("id::text AS id, origin, title, origin_album_id::text AS origin_album_id, "
           "seed_track_id::text AS seed_track_id, seed_media_file_id")


# The line under a mix card: its artists by share, top three, "+N" for the
# rest. Window functions over the grouped rows rank and count in one pass.
_ARTIST_LINE_SQL = """
    SELECT string_agg(name, ', ' ORDER BY rn) FILTER (WHERE rn <= 3)
           || CASE WHEN max(total) > 3 THEN ' +' || (max(total) - 3) ELSE '' END AS line
    FROM (
        SELECT a.name,
               row_number() OVER (ORDER BY count(*) DESC, min(st.position)) AS rn,
               count(*) OVER () AS total
        FROM session_tracks st
        JOIN track_artists ta ON ta.track_id = st.track_id AND ta.role = 'primary'
        JOIN artists a ON a.id = ta.artist_id
        WHERE st.session_id = %s::uuid
        GROUP BY a.id, a.name
    ) ranked
"""


class _Current(NamedTuple):
    """The session a rotation of this process opened — ahead of the database
    while its write waits on the writer (B-283). `asked`: what the play
    passed (origin, origin_album_id, seed_track_id, seed_media_file_id,
    title — a replay's name: two sessions alike in the rest, the same seed
    or none, are two plays);
    `opened`: when, on the monotonic clock; `queue`, `held`: the queue and
    the items it held as the rotation archived it — while it holds those
    very items (by identity) its end has no session of its own left to
    close; an item added, removed or replaced since (a radio that follows a
    queue whose clear the output refused, its fill appended) is a queue the
    new session holds."""
    id: str
    asked: tuple
    opened: float
    queue: object
    held: tuple


class _Closed:
    """None open: left so by one close, which a give-back names."""


_AS_STORED = object()
# The active session as this process knows it, moved by its own hand-overs
# (rotate_session, close_active_session) in the order they reach the one
# writer of what a tick ends (tracker.hand_over): a person's Play never waits
# on the canon for it, and the archive a tick hands over never waits on a
# Play. _AS_STORED until this process hands one over: the session the
# database holds active, whichever it is — no read here, the writer's own
# transaction finds it; a _Closed: none is open
_current = _AS_STORED
_lock = threading.Lock()


def _slots(items) -> list:
    """(track_id, media_file_id, album_id) slots from the canonical queue's
    items — phantom (streamed) tracks carry a track UUID with media_file_id
    None, so they land in the session just like owned files. album_id is the
    album the slot was queued from (QueueItem.album_id): a track sits on every
    album that lists it, and the snapshot keeps the edition the listener
    pressed."""
    return [(it.track_id, it.media_file_id, it.album_id) for it in items]


def _same_items(a: tuple, b: tuple) -> bool:
    return len(a) == len(b) and all(x is y for x, y in zip(a, b))


def rotate_session(
    queue,
    origin: str,
    *,
    seed_track_id: Optional[str] = None,
    seed_media_file_id: Optional[int] = None,
    origin_album_id: Optional[str] = None,
    title: Optional[str] = None,
    resume: Optional[str] = None,
) -> None:
    """Archive the live queue as a session snapshot, then open a new active
    session. Called by every destructive play BEFORE the queue is replaced
    (under the queue lock), so the OLD queue is captured intact — read here,
    and written by the one writer (tracker.hand_over): the play goes on at
    once, never waiting on a rewrite of a track the snapshot names, and a
    write that fails is an error of its own, never the play's (B-283). Owned
    play endpoints pass only seed_media_file_id; _archive_and_open_session
    derives seed_track_id from it. `title` is a name the new session keeps —
    a replayed mix's, so the AI does not christen the same tracks anew.

    `resume` — a Play from Listening history: the session it plays, which
    is the active one again instead of a new one (B-503), under its own
    origin, seed and name — the rest names them only for the session's row
    should it be gone (it never is: nothing removes a session of the
    node's own with slots).

    Idempotent re-play: a repeated destructive play of the same thing within
    _SESSION_DEDUP_WINDOW_SEC (double-tapped "Play all", a retried request)
    does not archive the just-opened session against the still-old queue and
    open a duplicate. The window keeps this to genuine duplicates: re-playing
    the same album/track minutes later is a new listen and opens a fresh
    session instead of being swallowed into the stale one."""
    global _current
    with queue.reading():
        items = tuple(it for it in queue.snapshot() if it.track_id)
    slots, heard = _slots(items), tracker.heard_in(list(items))
    asked = (origin, origin_album_id, seed_track_id, seed_media_file_id, title, resume)
    with _lock:
        known = _current
        if (isinstance(known, _Current) and known.asked == asked
                and time.monotonic() - known.opened < _SESSION_DEDUP_WINDOW_SEC):
            return
        _current = _Current(resume or str(uuid.uuid4()), asked, time.monotonic(), queue, items)
        opened = _current

        def write() -> None:
            try:
                archived_mix_id = _archive_and_open_session(
                    slots, origin, seed_track_id, seed_media_file_id, origin_album_id,
                    title=title, heard=heard, new_id=opened.id)
            except Exception as e:
                logger.error("listening session %s was not opened (the one before it not archived "
                             "against the queue it replaced): %s", opened.id, e, exc_info=True)
                _as_stored_unless_moved(opened)
                return
            if archived_mix_id is not None:
                _schedule_mix_title(archived_mix_id)
        tracker.hand_over(write)


def close_active_session(queue, ended: list) -> None:
    """Archive the active session on a natural end-of-queue (the player
    stopped on the last track) WITHOUT opening a new one, so a fully-
    listened album lands in history without a follow-up play. It was heard
    to its end: no stop — a session a Play from Listening history went on
    with loses the one it had. Runs on the output's thread that said the end, with
    the queue's items as it read them there (`ended`): the session it saw as
    the queue's and its slots are handed to the one writer
    (tracker.hand_over), which archives that session only while it is still
    the active one — B-283: a rewrite of a track it names in flight is waited
    out there, never on the output's thread. A queue a rotation already
    archived — a person's Play that came first, read between its rotation
    and its replace — has none left to close."""
    global _current
    items = tuple(it for it in ended if it.track_id)
    slots = _slots(items)
    with _lock:
        known = _current
        if isinstance(known, _Closed) or (isinstance(known, _Current) and known.queue is queue
                                          and _same_items(known.held, items)):
            return
        _current = closed = _Closed()
        target = known.id if isinstance(known, _Current) else None

        def write() -> None:
            try:
                archived_mix_id = _archive_and_open_session(
                    slots, "mix", None, None, None, open_new=False, heard=(True, None), target=target)
            except Exception as e:
                logger.error("listening session %s was not archived at the end of its queue: %s",
                             target or "(the one open)", e, exc_info=True)
                _as_stored_unless_moved(closed)
                return
            if archived_mix_id is not None:
                _schedule_mix_title(archived_mix_id)
        tracker.hand_over(write)


def _as_stored_unless_moved(handed) -> None:
    """A write that failed left the database's active session as it was: what
    this process knows goes back to the database's own — unless a later
    hand-over moved it meanwhile (that one stands, its write still to come).
    No close is then skipped for a session never written, and no Play is
    taken for a double tap of one."""
    global _current
    with _lock:
        if _current is handed:
            _current = _AS_STORED


def _archive_and_open_session(
    old_slots: list[tuple[str, Optional[int], Optional[str]]],
    origin: str,
    seed_track_id: Optional[str],
    seed_media_file_id: Optional[int],
    origin_album_id: Optional[str],
    *,
    title: Optional[str] = None,
    open_new: bool = True,
    heard: tuple[bool, Optional[tuple[int, float]]] = (False, None),
    new_id: Optional[str] = None,
    target: Optional[str] = None,
) -> Optional[str]:
    """Archive the current active session against `old_slots` (track_id,
    media_file_id, album_id) and open a new one, `new_id` — atomically: the
    one writer's write (tracker.hand_over). db_pool connections are
    autocommit, so toggle it off for this multi-statement transaction (mirrors
    db_pool.db_query_with_ef_search). With open_new=False (end-of-queue
    completion) the session `target` is archived while it is the active one
    (None: whichever is), and no new one is opened.
    `heard` — tracker.heard_in over the queue: whether it sounded, and where
    its listen stopped, (index into `old_slots`, second) — kept on that
    slot, unless the snapshot is not the queue's own (_snapshot_slots_for
    put the origin's tracks in its place).
    A session that holds slots already is one a Play from Listening history
    went on with (B-503): its snapshot grows (grown_snapshot), never shrinks
    nor goes. `new_id` naming a session that exists is that Play: the
    session is the active one again, its live spans one more (or the one it
    had, if it was the active one itself).
    Returns the archived session id IFF it was a mix needing a background
    title (one opened without a name of its own), else None."""
    import psycopg2.extras

    archived_mix_id: Optional[str] = None
    with _get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                # Owned play endpoints pass only the seed's media_file_id; the
                # session keys on the logical track UUID, so derive it here (one
                # query) — keeps every owned call-site untouched. Phantom callers
                # pass seed_track_id directly (they have no media_file). A track
                # session's origin album is the file's album the same way — the
                # edition the row was played from, so the card's cover is that
                # album's and not the first one that happens to list the track.
                if seed_media_file_id is not None and (
                        seed_track_id is None
                        or (origin == "track" and origin_album_id is None)):
                    cur.execute(
                        "SELECT mf.track_id::text AS tid, av.album_id::text AS aid "
                        "FROM media_files mf "
                        "LEFT JOIN album_variants av ON av.id = mf.album_variant_id "
                        "WHERE mf.id = %s",
                        (seed_media_file_id,))
                    r = cur.fetchone()
                    if r:
                        seed_track_id = seed_track_id or r["tid"]
                        if origin == "track" and origin_album_id is None:
                            origin_album_id = r["aid"]

                # A rotation archives whatever is active — the session the one
                # before it opened, or one a write that failed left —, so one
                # session stays the active one (idx_listening_sessions_one_active)
                cur.execute(
                    f"SELECT {_HEADER} FROM listening_sessions WHERE ended_at IS NULL "
                    "AND (%(target)s::uuid IS NULL OR id = %(target)s::uuid) FOR UPDATE",
                    {"target": target})
                active = cur.fetchone()

                if active is not None:
                    old_slots = _slots_now(cur, old_slots)
                    kept = _kept_slots(cur, active["id"])
                    if kept:
                        snapshot, stop_at = grown_snapshot(kept, old_slots, heard)
                    else:
                        snapshot = _snapshot_slots_for(cur, active, old_slots)
                        stop_at = heard[1] if snapshot is old_slots else None
                    if snapshot:
                        _write_snapshot(cur, active, snapshot, stop_at, ends=True)
                        if active["origin"] == "mix" and not active["title"]:
                            archived_mix_id = active["id"]
                    else:
                        # Dangling empty active row — never show an empty card.
                        cur.execute(
                            "DELETE FROM listening_sessions WHERE id = %s::uuid",
                            (active["id"],),
                        )

                if open_new:
                    # A Play from Listening history names the session it goes
                    # on with (B-503): the active one again, one span more —
                    # adjacent to the one the archive above just ended when
                    # it was the active one itself, so one stretch stays one
                    cur.execute(
                        "INSERT INTO listening_sessions "
                        "(id, origin, title, seed_track_id, seed_media_file_id, origin_album_id) "
                        "VALUES (%s::uuid, %s, %s, %s::uuid, %s, %s::uuid) "
                        "ON CONFLICT (id) DO UPDATE SET ended_at = NULL, live_spans = "
                        + live_spans("listening_sessions")
                        + " + tstzmultirange(tstzrange(now(), NULL))",
                        (new_id, origin, title, seed_track_id, seed_media_file_id, origin_album_id),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return archived_mix_id


def _kept_slots(cur, session_id: str) -> list:
    """A session's stored slots in order, (track_id, media_file_id,
    album_id, stop_seconds): none for one never archived."""
    cur.execute("SELECT track_id::text AS track_id, media_file_id, album_id::text AS album_id, "
                "stop_seconds FROM session_tracks WHERE session_id = %s::uuid ORDER BY position",
                (session_id,))
    return [(r["track_id"], r["media_file_id"], r["album_id"], r["stop_seconds"]) for r in cur.fetchall()]


def _write_snapshot(cur, active: dict, snapshot: list, stop_at: Optional[tuple[int, float]],
                    *, ends: bool) -> None:
    """`snapshot` — (track_id, media_file_id, album_id) slots — as the
    session's slots in place of any it had, the stop on its slot, and its
    card and count from them; `ends`: the archive's — the session ended
    now, its open live span with it (one never continued keeps NULL: its
    one span is started_at to ended_at)."""
    cur.execute("DELETE FROM session_tracks WHERE session_id = %s::uuid", (active["id"],))
    # Each reference as its foreign key keeps it. The snapshot is written
    # after the fact, so a file or an album that left the catalogue while
    # queued is NULL (ON DELETE SET NULL) and a track that did is no row (ON
    # DELETE CASCADE) — what those deletes would have left of a row written
    # before them; the album of a file that is here is the file's own, where
    # the one it was queued from goes by another id now (a rename is a new
    # id). The queue re-binds a slot whose file went
    # (PlaybackManager.rebind_files); this covers the moment before that
    # lands. A track the canon rewrote is the one _slots_now read.
    execute_values(
        cur,
        "INSERT INTO session_tracks "
        "(session_id, position, track_id, media_file_id, album_id, "
        " stop_seconds) "
        "SELECT v.session_id, v.position, t.id, mf.id, COALESCE(al.id, av.album_id), v.stop "
        "FROM (VALUES %s) AS v(session_id, position, track_id, "
        "                      media_file_id, album_id, stop) "
        "JOIN tracks t ON t.id = v.track_id "
        "LEFT JOIN media_files mf ON mf.id = v.media_file_id "
        "LEFT JOIN albums al ON al.id = v.album_id "
        "LEFT JOIN album_variants av ON av.id = mf.album_variant_id",
        [(active["id"], i, tid, mid, aid,
          stop_at[1] if stop_at is not None and stop_at[0] == i else None)
         for i, (tid, mid, aid) in enumerate(snapshot)],
        template="(%s::uuid, %s, %s::uuid, %s::int, %s::uuid, %s::numeric)",
    )
    card_title, subtitle, cover_id, cover_url = _compute_session_card(cur, active, snapshot)
    cur.execute(
        "UPDATE listening_sessions SET track_count = %s, title = %s, subtitle = %s, "
        "cover_id = %s::uuid, cover_url = %s"
        + (", ended_at = now(), live_spans = live_spans * tstzmultirange(tstzrange(NULL, now(), '[]'))"
           if ends else "")
        + " WHERE id = %s::uuid",
        (len(snapshot), card_title, subtitle, cover_id, cover_url, active["id"]),
    )


def grown_snapshot(kept: list, live: list, heard: tuple[bool, Optional[tuple[int, float]]]
                   ) -> tuple[list, Optional[tuple[int, float]]]:
    """The snapshot of a session a Play from Listening history went on with
    (B-503), grown by a queue that played it. `kept`: the session's slots in
    order, (track_id, media_file_id, album_id, stop_seconds); `live`: the
    queue's as the archive read them, (track_id, media_file_id, album_id),
    track_id None for one that is no track any more.

    The kept slots stay as they were, where they were: one the queue lacks
    (left out of the replay — nothing plays it here now —, or removed from
    the queue) is still the session's. Each of the queue's slots takes a
    kept slot of its track, the first one free, in order (a track held
    twice is two slots); what the queue gained besides — a radio's batches,
    a track queued, wherever in the queue — follows them, in the queue's
    order. A queue that holds none of the session's tracks is not its own
    (replaced behind the node's back) and adds nothing. So a queue the
    session holds whole adds nothing: the life merge's union of one session
    two machines went on with, merged twice, is merged once.

    Returns the slots, (track_id, media_file_id, album_id), and the stop,
    (index into them, second): where the queue's listen stopped (`heard`,
    tracker.heard_in over the queue); none when the queue was heard to its
    end; the session's own when nothing of the queue sounded (a Play that
    went no further than its start keeps the place to resume from)."""
    sounded, stop = heard
    free: dict = {}
    for i, k in enumerate(kept):
        free.setdefault(k[0], deque()).append(i)
    slots = [k[:3] for k in kept]
    placed: dict = {}         # live index → slot index
    gained = []
    for j, slot in enumerate(live):
        if slot[0] is None:
            continue
        if free.get(slot[0]):
            placed[j] = free[slot[0]].popleft()
        else:
            gained.append(j)
    own_stop = next(((i, float(k[3])) for i, k in enumerate(kept) if k[3] is not None), None)
    if not placed:
        return slots, own_stop
    for j in gained:
        placed[j] = len(slots)
        slots.append(live[j])
    if stop is not None:
        return slots, ((placed[stop[0]], stop[1]) if stop[0] in placed else None)
    return slots, (None if sounded else own_stop)


def grow_session(cur, session_id: str, live: list, heard: tuple[bool, Optional[tuple[int, float]]]) -> None:
    """A stored session grown by `live` slots (grown_snapshot) and its card
    with it — the life merge's union of a session both machines hold, which
    a Play from Listening history went on with on either (B-503). `cur`: a
    RealDictCursor in the caller's transaction."""
    cur.execute(f"SELECT {_HEADER} FROM listening_sessions WHERE id = %s::uuid FOR UPDATE", (session_id,))
    active = cur.fetchone()
    snapshot, stop_at = grown_snapshot(_kept_slots(cur, session_id), live, heard)
    _write_snapshot(cur, active, snapshot, stop_at, ends=False)


def _slots_now(cur, slots: list[tuple[str, Optional[int], Optional[str]]]
               ) -> list[tuple[Optional[str], Optional[int], Optional[str]]]:
    """`slots` with each one's track as the track it is of now
    (play_stats.listen_track_sql: its file's, else where the canon's rewrites
    took its uuid — a streamed slot keeps the uuid its outputs know its stream
    by, B-276), or None where neither is a track any more: the snapshot then
    leaves the slot out, as the track's delete would have taken its row."""
    if not slots:
        return slots
    cur.execute(f"SELECT {listen_track_sql('v.mf', 'v.tid')}::text AS tid "
                "FROM unnest(%s::uuid[], %s::int[]) WITH ORDINALITY AS v(tid, mf, n) ORDER BY v.n",
                ([tid for tid, _mf, _aid in slots], [mf for _tid, mf, _aid in slots]))
    return [(r["tid"], mf, aid) for r, (_tid, mf, aid) in zip(cur.fetchall(), slots)]


def _snapshot_slots_for(cur, active: dict,
                        old_slots: list[tuple[str, Optional[int], Optional[str]]]
                        ) -> list[tuple[str, Optional[int], Optional[str]]]:
    """Resolve which (track_id, media_file_id, album_id) slots to snapshot
    into the archived session.

    For album/track sessions the content is deterministic from the origin, so
    guard against the live queue being replaced out-of-band (e.g. the player
    reopened with a different album, leaving a foreign queue): if the captured
    queue no longer overlaps the origin's own tracks, snapshot the origin's
    tracks so the card's cover/tracks match its title. A queue that still
    overlaps is trusted — it reflects in-app edits (queued/removed tracks).
    radio/mix content is dynamic (similar picks / an explicit list) with no
    origin reference, so the captured queue is the only source.

    An owned album's tracks are its copy's files, in their order (a copy here
    before one that is away); an album with no copy here is MusicBrainz's
    tracklist, its tracks with media_file_id None (CARRY-BY-ID-1: a copy's
    tags write no tracklist row). Either fallback's slots belong to the
    origin album by construction."""
    origin = active["origin"]
    old_tids = {tid for tid, _mid, _aid in old_slots}
    album_id = active["origin_album_id"]

    if origin == "album" and album_id:
        # an artist's loose tracks in their page's order, A–Z (SINGLES-1)
        cur.execute(f"""
            SELECT track_id, media_file_id FROM (
                SELECT DISTINCT ON ({song_place('mf')}) mf.track_id::text AS track_id, mf.id AS media_file_id,
                       mf.disc, mf.disc_number, mf.track_number
                  FROM album_variants av JOIN media_files mf ON mf.album_variant_id = av.id
                 WHERE av.album_id = %(al)s::uuid
                 ORDER BY {song_place('mf')}, (COALESCE(mf.absent_since, av.absent_since) IS NOT NULL), mf.id) f
             JOIN tracks t ON t.id = f.track_id::uuid
             ORDER BY {song_order('f', 't.title', '(SELECT loose FROM albums WHERE id = %(al)s::uuid)')}, track_id
            """, {"al": album_id})
        rows = cur.fetchall()
        if not rows:
            cur.execute("SELECT atk.track_id::text AS track_id, NULL::int AS media_file_id "
                        "FROM album_tracks atk WHERE atk.album_id = %s::uuid "
                        "ORDER BY atk.disc, atk.position", (album_id,))
            rows = cur.fetchall()
        album_slots = [(r["track_id"], r["media_file_id"], album_id) for r in rows]
        album_tids = {tid for tid, _mid, _aid in album_slots}
        if album_tids and not (old_tids & album_tids):
            return album_slots
        return old_slots

    if origin == "track" and active["seed_track_id"]:
        # A single-track session is exactly its seed; don't let an out-of-band
        # queue swap put a foreign track in it.
        if active["seed_track_id"] not in old_tids:
            return [(active["seed_track_id"], active.get("seed_media_file_id"), album_id)]
        return old_slots

    return old_slots


def _cover_for_track(cur, track_id: Optional[str], media_file_id: Optional[int],
                     album_id: Optional[str] = None
                     ) -> tuple[Optional[str], Optional[str]]:
    """(cover_id, cover_url) for a snapshot track — owned art is a covers(id)
    via media_files; a phantom track's art is its album's CAA cover_url. The
    session card renders cover_id (owned) OR cover_url (phantom). `album_id`
    is the session's origin album: a phantom track sits on every album that
    lists it, so its art is that album's, not the first cover-bearing one."""
    if media_file_id is not None:
        cur.execute(f"SELECT ({shown_cover()})::text AS c FROM media_files mf "
                    "JOIN album_variants av ON av.id = mf.album_variant_id WHERE mf.id = %s",
                    (media_file_id,))
        r = cur.fetchone()
        if r and r["c"]:
            return (r["c"], None)
    if track_id is not None:
        cur.execute(
            "SELECT al.cover_url FROM album_tracks atk "
            "JOIN albums al ON al.id = atk.album_id "
            "WHERE atk.track_id = %s::uuid AND al.cover_url IS NOT NULL "
            "ORDER BY (al.id = %s::uuid) DESC NULLS LAST, al.id LIMIT 1",
            (track_id, album_id))
        r = cur.fetchone()
        if r:
            return (None, r["cover_url"])
    return (None, None)


def _compute_session_card(cur, active: dict,
                          snapshot: list[tuple[str, Optional[int], Optional[str]]]):
    """Title / subtitle / (cover_id, cover_url) for an archived session, derived
    from its origin (NOT the snapshot's first row — album/track/radio titles
    come from the stored origin columns; a mix takes its artists from the
    snapshot). Cover is source-agnostic via _cover_for_track, always with the
    album the slot was queued from. Uses the cursor already inside the archive
    transaction."""
    origin = active["origin"]
    first = snapshot[0] if snapshot else (None, None, None)

    if origin == "album" and active["origin_album_id"]:
        # Source-agnostic primary artist: owned via owned_files, phantom via the
        # canonical album_tracks list (COALESCE picks whichever the album has).
        cur.execute("""
            SELECT al.title,
                   COALESCE(
                     (SELECT a.name FROM artists a
                      JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
                      JOIN tracks t ON t.id = ta.track_id
                      JOIN owned_files mf ON mf.track_id = t.id
                      JOIN album_variants av ON av.id = mf.album_variant_id
                      WHERE av.album_id = al.id
                      GROUP BY a.id, a.name ORDER BY COUNT(*) DESC LIMIT 1),
                     (SELECT a.name FROM artists a
                      JOIN track_artists ta ON ta.artist_id = a.id AND ta.role = 'primary'
                      JOIN album_tracks atk ON atk.track_id = ta.track_id
                      WHERE atk.album_id = al.id
                      GROUP BY a.id, a.name ORDER BY COUNT(*) DESC LIMIT 1)
                   ) AS artist
            FROM albums al WHERE al.id = %s::uuid
        """, (active["origin_album_id"],))
        r = cur.fetchone()
        cover_id, cover_url = _cover_for_track(cur, first[0], first[1],
                                               active["origin_album_id"])
        return (
            r["title"] if r else "Album",
            r["artist"] if r else None,
            cover_id, cover_url,
        )

    if origin in ("track", "radio") and active["seed_track_id"]:
        cur.execute("""
            SELECT t.title, a.name AS artist
            FROM tracks t
            LEFT JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            LEFT JOIN artists a ON a.id = ta.artist_id
            WHERE t.id = %s::uuid
            LIMIT 1
        """, (active["seed_track_id"],))
        r = cur.fetchone()
        title = r["title"] if r else "Track"
        subtitle = "Radio" if origin == "radio" else (r["artist"] if r else None)
        cover_id, cover_url = _cover_for_track(
            cur, active["seed_track_id"], active.get("seed_media_file_id"),
            active["origin_album_id"])
        if not cover_id and not cover_url:   # seed missing → fall back to the first row
            cover_id, cover_url = _cover_for_track(cur, first[0], first[1], first[2])
        return (title, subtitle, cover_id, cover_url)

    # mix — or album/track/radio with a NULL seed (degrade gracefully). The
    # title is the one the session was opened with (a replay keeps its
    # name), else the AI's to fill in (_schedule_mix_title); the line under
    # it names the artists, the way an album card names its artist.
    cur.execute(_ARTIST_LINE_SQL, (active["id"],))
    r = cur.fetchone()
    n = len(snapshot)
    subtitle = (r["line"] if r and r["line"] else None) or f"{n} track{'s' if n != 1 else ''}"
    cover_id, cover_url = _cover_for_track(cur, first[0], first[1], first[2])
    return (active["title"] or "Mix", subtitle, cover_id, cover_url)


def _schedule_mix_title(session_id: str) -> None:
    """Generate an AI title for an archived mix in a background daemon thread
    (the codebase's background-work idiom — chat-stream-worker, status poller).
    It runs on the provider the owner picked and on none other: with no pick
    ("no AI") or a pick that is gone the card stays 'Mix'. Text in, text out
    (routers.chat.generate_title → providers.complete_text)."""
    def _worker():
        try:
            from routers.chat import generate_title, picked_provider
            provider = picked_provider()
            if provider is None:
                return

            rows = _db_query("""
                SELECT a.name AS artist, t.title AS title
                FROM session_tracks st
                JOIN tracks t ON t.id = st.track_id
                JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
                JOIN artists a ON a.id = ta.artist_id
                WHERE st.session_id = %(sid)s::uuid
                ORDER BY st.position
                LIMIT 30
            """, {"sid": str(session_id)})
            if not rows:
                return

            lines = "\n".join(f"{r['artist']} — {r['title']}" for r in rows)
            title = generate_title(provider, (
                "Between the <tracks> tags is a playlist, one 'artist — title' "
                "per line. Produce a short, evocative playlist name — 2-4 words, "
                "max 6 — in the same language as the track titles. No quotes, no "
                "trailing punctuation, do not use the words 'playlist' or 'mix'. "
                "Output ONLY the name.\n\n<tracks>\n" + lines + "\n</tracks>"
            ))
            if title:
                # Only overwrite the placeholder — a later user edit wins.
                _db_execute(
                    "UPDATE listening_sessions SET title = %(t)s "
                    "WHERE id = %(id)s::uuid AND title = 'Mix'",
                    {"t": title, "id": str(session_id)},
                )
        except Exception as e:
            logger.warning(f"mix title generation failed for {session_id}: {e}")

    threading.Thread(target=_worker, daemon=True, name="mix-title-worker").start()


# --------------------------------------------------------------------------
# Cards from imported listens (the Last.fm and ListenBrainz histories)
# --------------------------------------------------------------------------

# A listen that starts more than this after the previous one ended begins a
# new sitting; three consecutive listens off one album make it an album card.
_RUN_GAP_MIN = 30
_ALBUM_BLOCK = 3
_IMPORTED_WINDOW_DAYS = 30


def imported_sittings(cur, source: str):
    """The sittings of the imported listens (their 30-minute runs, as the
    cards cut them) that hold a listen of `source` and lie where a generated
    card does — read before that source's listens are removed: the cards a
    removal has to re-derive, and no others."""
    cur.execute(f"""
        WITH x AS (
            SELECT started_at, ended_at, source,
                   sum(gap) OVER (ORDER BY started_at) AS sitting
              FROM (SELECT started_at, ended_at, source,
                           CASE WHEN started_at - lag(ended_at) OVER (ORDER BY started_at)
                                     > interval '{_RUN_GAP_MIN} minutes' THEN 1 ELSE 0 END AS gap
                      FROM listening_history WHERE source <> 'sautium') g),
        s AS (SELECT min(started_at) AS lo, max(ended_at) AS hi FROM x
               GROUP BY sitting HAVING bool_or(source = %s::listen_source))
        SELECT lo, hi FROM s
         WHERE EXISTS (SELECT 1 FROM listening_sessions ls
                        WHERE ls.source <> 'sautium' AND ls.started_at BETWEEN s.lo AND s.hi)
         ORDER BY lo""", (source,))
    return [(r[0], r[1]) for r in cur.fetchall()]


def rebuild_imported_sessions(cur, touched=None, spans=None) -> int:
    """The Listening-history cards of the imported listens, rebuilt with them —
    a projection of every imported `listening_history` row (either source: a
    sitting may mix them; a card takes its first listen's source),
    re-derivable like local_play_stats, so replacing them removes nothing the
    owner did. Covers the 30 days before the newest imported listen (an
    account that went quiet still yields cards); older generated cards stay as
    they were. `spans` — (start, end) pairs of whole sittings — covers those
    sittings instead, wherever they lie: a removal of one source re-derives
    the sittings its listens were in (imported_sittings), and nothing else.

    A sitting is a run of listens with no gap over 30 minutes. Inside it,
    three or more consecutive listens sharing an album become that album's
    card (the owned edition, else the smallest album listing them all — the
    record, not a compilation); the rest become a mix, or a track card when
    alone. Card fields come from _compute_session_card; a mix is titled
    "Mix" (no model call per imported card). `cur` is a RealDictCursor inside
    the caller's transaction, which holds the listens lock. `touched` is the
    latest start among the listens that just changed: listens older than the
    window leave its cards as they are — an import walks back through years
    while the window stays at its newest month. Returns the cards written."""
    import uuid
    from uuid_utils import NAMESPACE
    cur.execute("SELECT max(started_at) AS newest, min(started_at) AS oldest FROM listening_history "
                "WHERE source <> 'sautium'")
    bounds = cur.fetchone()
    newest = bounds["newest"]
    if newest is None:
        cur.execute("DELETE FROM listening_sessions WHERE source <> 'sautium'")
        return 0
    if spans is not None:
        lows, highs = [s[0] for s in spans], [s[1] for s in spans]
        scope = ("EXISTS (SELECT 1 FROM unnest(%(lo)s::timestamptz[], %(hi)s::timestamptz[]) sp(lo, hi) "
                 "WHERE {col} BETWEEN sp.lo AND sp.hi)")
        params = {"lo": lows, "hi": highs}
    else:
        since = newest - timedelta(days=_IMPORTED_WINDOW_DAYS)
        if touched is not None and touched < since:
            return 0
        scope, params = "{col} >= %(since)s", {"since": since}
    cur.execute("DELETE FROM listening_sessions WHERE source <> 'sautium' AND "
                + scope.format(col="started_at"), params)
    cur.execute(f"""
        SELECT track_id, media_file_id, started_at, ended_at, source, albums,
               sum(gap) OVER (ORDER BY started_at) AS sitting
          FROM (SELECT lh.track_id::text AS track_id, lh.media_file_id, lh.started_at, lh.ended_at,
                       lh.source::text AS source,
                       CASE WHEN lh.started_at - lag(lh.ended_at) OVER (ORDER BY lh.started_at)
                                 > interval '{_RUN_GAP_MIN} minutes' THEN 1 ELSE 0 END AS gap,
                       ARRAY(SELECT at.album_id::text FROM album_tracks at
                              WHERE at.track_id = lh.track_id
                             UNION
                             SELECT av.album_id::text FROM owned_files mf
                               JOIN album_variants av ON av.id = mf.album_variant_id
                              WHERE mf.track_id = lh.track_id) AS albums
                  FROM listening_history lh
                 WHERE lh.source <> 'sautium' AND {scope.format(col="lh.started_at")}) x
         ORDER BY started_at""", params)
    listens = cur.fetchall()
    album_ids = sorted({a for l in listens for a in l["albums"]})
    cur.execute("""
        SELECT al.id::text AS id,
               EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id) AS owned,
               (SELECT count(*) FROM album_tracks at WHERE at.album_id = al.id) AS slots
          FROM albums al WHERE al.id = ANY(CAST(%s AS uuid[]))""", (album_ids,))
    rank = {r["id"]: (not r["owned"], r["slots"], r["id"]) for r in cur.fetchall()}

    def best(albums) -> Optional[str]:
        return min(albums, key=lambda a: rank.get(a, (True, 0, a))) if albums else None

    cards = []
    for _, sitting in groupby(listens, key=lambda l: l["sitting"]):
        sitting, loose = list(sitting), []
        i = 0
        while i < len(sitting):
            shared, j = set(sitting[i]["albums"]), i + 1
            while j < len(sitting) and shared & set(sitting[j]["albums"]):
                shared &= set(sitting[j]["albums"])
                j += 1
            if j - i >= _ALBUM_BLOCK:
                if loose:
                    cards.append(("mix", None, loose))
                    loose = []
                cards.append(("album", best(shared), sitting[i:j]))
                i = j
            else:
                loose.append(sitting[i])
                i += 1
        if loose:
            cards.append(("mix", None, loose))

    for origin, album_id, block in cards:
        if origin == "mix" and len(block) == 1:
            origin = "track"
        first = block[0]
        # The key predates the second source; it stays, so a rebuild keeps
        # every card's id
        sid = str(uuid.uuid5(NAMESPACE, f"listening_session:lastfm:{int(first['started_at'].timestamp())}"))
        snapshot = [(l["track_id"], l["media_file_id"], album_id or best(l["albums"])) for l in block]
        active = {"id": sid, "origin": origin, "origin_album_id": album_id,
                  "seed_track_id": first["track_id"], "seed_media_file_id": first["media_file_id"],
                  "title": "Mix" if origin == "mix" else None}
        cur.execute("""
            INSERT INTO listening_sessions (id, origin, origin_album_id, seed_track_id,
                                            seed_media_file_id, track_count, started_at,
                                            ended_at, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::listen_source)""",
            (sid, origin, album_id, first["track_id"], first["media_file_id"], len(block),
             first["started_at"], block[-1]["ended_at"], first["source"]))
        execute_values(cur, """INSERT INTO session_tracks (session_id, position, track_id,
                                                           media_file_id, album_id) VALUES %s""",
                       [(sid, n, t, mf, a) for n, (t, mf, a) in enumerate(snapshot)],
                       template="(%s::uuid, %s, %s::uuid, %s, %s::uuid)")
        title, subtitle, cover_id, cover_url = _compute_session_card(cur, active, snapshot)
        cur.execute("""UPDATE listening_sessions
                          SET title = %s, subtitle = %s, cover_id = %s, cover_url = %s
                        WHERE id = %s""", (title, subtitle, cover_id, cover_url, sid))
    return len(cards)
