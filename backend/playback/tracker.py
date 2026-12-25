"""
Play-event tracking: listening_history + local_play_stats + Last.fm +
ListenBrainz.

Consolidated into the status poller (was a separate playback_tracker.py
daemon resolving the playing track by file_path → media_files.id, which
silently dropped phantom http previews). The poller reads player status
every tick and resolves the playing row's SOURCE-AGNOSTIC identity from
the playlist payload — every row carries a `track_id` UUID (owned AND
phantom), with `media_files.id` as the optional physical file. Keying
play events on that UUID makes streamed phantom plays first-class: they
land in listening_history / local_play_stats and scrobble exactly like
owned files, with no per-source code.

This is the single tracking point above the output-backend abstraction
(HARDWARE-TIERS §2.6) — it consumes status ticks, never a specific player.
"""

import logging
import threading
from datetime import datetime, timezone
from typing import Callable, Optional, Union

from psycopg2.extras import RealDictCursor

from db_pool import run_on_lane, transaction as _transaction
from desktop.p2p import diag_events
from play_stats import PLAY_STATS_SQL, TRACK_LISTEN_LOCK_SQL, listen_track_sql

logger = logging.getLogger(__name__)

_SCROBBLE_MIN_SECONDS = 240  # Last.fm: scrobble after >50% OR >4 min, whichever first

_play_session: "Optional[_PlaySession]" = None
# Whether this process knows the node's first listen is noted
# (first_run_milestones): until then each listen that opens hands the
# writer its note (_first_play), a statement that takes nothing again
_first_play_said = False
# A status tick and a re-key of the playing item's track (follow) never
# interleave: a tick reads the item's uuid and the session's as of one moment
_lock = threading.Lock()
# The listen in progress goes on on the output a switch went to, until that
# output plays (carry_listen)
_carried = False
# Listens the ticks ended, oldest first, until each is written: taken off the
# open listen under the lock and handed to the one writer of finished listens
# (_write_ended) — the tick returns at once. A write waits out a rewrite of
# its track (B-146) on the writer's thread, never on the thread that sent the
# tick (B-275: for DLNA the loop a person's Next or Stop waits on); and what
# reads the open listen under the lock (an output switch, the Last.fm
# import's stop, the canon's word) never waits on a write. In the same line,
# in the order they were handed over: the listening sessions' archive and
# rotation (playback.sessions — B-283: a play route's under the queue lock,
# the end of the queue's on the output's thread), each a write of its own
_saving: "list[Union[_PlaySession, Callable[[], None]]]" = []
# The writer, while a write waits for it: started by the hand-over that
# finds none, gone with the last it wrote — no thread waits between writes
_writer: "Optional[threading.Thread]" = None
# Told as the writer goes: everything handed to it is written (written)
_settled = threading.Condition(_lock)
# The last queue item that sounded, the second it was at and its length —
# kept across a Stop, a pause and the listen's end: where a listen stopped
# (stop_in) is what was last heard, not where the output rests after it. The
# start's restore of the persisted queue sets it on its slot (heard_before)
_last_heard: "Optional[tuple]" = None
# Whether the latest tick sounded a slot of ours (playing — not another
# controller's sound, not an entry that is not ours). The stop settles where
# a stretch of sound ends — the tick after the last that sounded, the output
# falling silent with no tick (silenced) — and where another slot sounds (a
# listen's end): the moments the manager keeps it with the persisted queue
# (B-353), never a tick in between
_sounding = False
# Told where a stretch of sound ends (_sounding falls): the machine's
# turn-off waits on it for the Stop it sent to settle (silent)
_fell_silent = threading.Condition(_lock)
# Whether the stop is kept while an output that plays on with no node
# (HQPlayer — `plays_on`) still sounds or may: through its listen (a listen's
# start, a queue edit's write mid-play), gone mid-play (unreachable) or let go
# untouched (the node's stop) — not where it fell silent by its own word (a
# pause, a Stop, the queue's end, another controller taking it) or was
# stopped by the node (a person's switch away, a job's hold). HQPlayer may
# play past such a stop: kept with the queue as open, the start judges it by
# the first word of the HQPlayer it attaches, and HQPlayer's return from out
# of reach by its first word (track_play_event, B-356). A stop on any other
# output is never open
_heard_open = False
# An open stop not judged yet, and what it is owed for: "start" — the start's
# (heard_before), by the output the start attached alone (stop_stands) — or
# "away" — one kept as HQPlayer went out of reach (silenced(away=True)), by
# its return (B-356); None when nothing is owed. Only a return's judgment
# takes HQPlayer's word that it restarted (`afresh`)
_heard_owed: Optional[str] = None
# The words that say whether an output sounds: an open stop owed a judgment
# is judged by the first of them
_DECISIVE = ("playing", "paused", "stopped")
# A stop this close to its track's end is that track heard out: the stop is
# the next slot's start
_STOP_NEAR_END = 10.0


class _PlaySession:
    """One listening session for the currently-playing track, keyed on the
    track UUID (source-agnostic). `media_file_id` is the optional physical file
    (owned only; None for phantom previews)."""

    def __init__(self, ident: dict, started_at: datetime, track_length: float):
        self.track_id = ident["track_id"]
        self.media_file_id = ident.get("media_file_id")
        self.artist = ident.get("artist") or ""
        self.title = ident.get("title") or ""
        self.album = ident.get("album") or None
        self.duration = ident.get("duration")
        self.started_at = started_at
        # When it was last heard: a listen ends there, not at the word that
        # closes it — the next play may come a day after a pause, or after a
        # tab that was never heard again
        self.ended_at = started_at
        self.track_length = track_length
        self.max_position = 0.0
        # The furthest second on the output's own timeline since the listen
        # began or its position was last corrected: falling back to the top
        # from past 30 s of it is a play from the top
        self.reached = 0.0
        self.scrobbled = False
        # Handed to the ListenBrainz outbox (listenbrainz_submit) — at the
        # same point as the scrobble, apart from it: Last.fm's switch and
        # cooldown are not ListenBrainz's
        self.submitted = False
        # The queue item this listen is of, as its latest playing tick named
        # it: the listen follows that very item when its track's uuid is
        # rewritten under it (follow)
        self.item = None
        # The output restarted under it (HQPlayer's own restart, a crash):
        # held as a switch's carried listen, and ended by no one's judgment —
        # never a skip (B-286). A play of its track again goes on with it.
        self.cut = False
        # Its output is out of hearing, and may play on (a browser tab whose
        # channel dropped — `away`): held until the output is heard again or
        # another word ends it, and kept with the queue's stop meanwhile
        # (heard_to_keep). Ended so, it is no one's judgment either — no skip
        self.lost = False

    @property
    def percent_listened(self) -> float:
        if self.track_length > 0:
            return min(100.0, (self.max_position / self.track_length) * 100)
        return 0.0

    @property
    def scrobble_ready(self) -> bool:
        if self.max_position < 30:
            return False
        return (self.percent_listened >= 50
                or self.max_position >= _SCROBBLE_MIN_SECONDS)

    @property
    def completed(self) -> bool:
        return self.scrobble_ready or (
            self.track_length > 0 and self.max_position >= self.track_length - 5)

    def update_position(self, position: float) -> None:
        self.max_position = max(self.max_position, position)
        self.reached = max(self.reached, position)
        self.ended_at = datetime.now(timezone.utc)

    def corrected_to(self, position: float) -> None:
        """The output set its clock to where it plays (a Seek of the node's
        that did not land): the listen keeps what it counted, and its
        timeline goes on from here — a correction near the top is no play
        from it."""
        self.reached = position

    def update(self, position: float, length: float) -> None:
        """A tick of this very track. A listen opened before the player knew
        the length takes the first one a tick brings — a length frozen at 0
        made a listen under 240 s a 0 % skip (live, 2026-10-04) — and keeps
        it: a boundary tick carrying the next track's length is not this
        track's."""
        self.update_position(position)
        if self.track_length <= 0 < length:
            self.track_length = length


def _lastfm_report(method: str, *, track_id: Optional[str], **kwargs) -> bool:
    """The one way a listen reaches Last.fm: a "scrobble" into the durable
    outbox (lastfm_scrobbles.queue, which reads the Scrobbling switch in the
    statement that queues), an "update_now_playing" off this thread where
    the person turned it on (lastfm_scrobbles.playing_now). False when the
    switch held the scrobble back — the caller keeps the listen unscrobbled,
    and a switch turned on before the listen's end still scrobbles it. A node
    no Last.fm account was connected on has nothing to report and reads no
    switch. `track_id`: the listen's track, for this seam's observers."""
    import lastfm_auth
    if not lastfm_auth.username():
        return True
    import lastfm_scrobbles
    if method == "scrobble":
        return lastfm_scrobbles.queue(started_at=kwargs["started_at"], artist=kwargs["artist"],
                                      title=kwargs["title"], album=kwargs.get("album"),
                                      duration=kwargs.get("duration"))
    lastfm_scrobbles.playing_now(artist=kwargs["artist"], title=kwargs["title"],
                                 album=kwargs.get("album"), duration=kwargs.get("duration"))
    return True


def _submit(s: "_PlaySession") -> None:
    """The listen to the ListenBrainz outbox, once — where an account is
    connected (no database read where none is) and the person's switch is on
    (listenbrainz_submit.queue reads it)."""
    import listenbrainz_auth
    if s.submitted or not listenbrainz_auth.held():
        return
    try:
        import listenbrainz_submit
        s.submitted = listenbrainz_submit.queue(
            track_id=s.track_id, media_file_id=s.media_file_id, started_at=s.started_at,
            artist=s.artist, title=s.title, album=s.album, duration=s.duration)
    except Exception as e:
        logger.error("ListenBrainz: the listen was not queued: %s", e)


def carry_listen(carried: bool) -> None:
    """An output switch keeps the track and the second it was at
    (`carried`), and the new output plays on there or holds it: the listen
    in progress is one listen on both outputs. Until the new output plays,
    what it says as it attaches (no track yet) and while it holds the
    track's spot (paused, or stopped there with its play press resuming it
    — `resume`), or loads it, ends nothing; its first word playing goes on
    with the listen (the same track at its second) or ends it (any other),
    and any other word ends it — a Stop on the new output among them. A
    switch with nowhere to resume carries nothing. Under the lock a tick
    holds: the listen it reads is the one a tick ending it leaves — never a
    listen a tick closed meanwhile, its carry then landing on the next."""
    global _carried
    with _lock:
        _carried = carried and _play_session is not None


def open_listen_started_at() -> Optional[datetime]:
    """When the listen in progress began — or the earliest a tick ended and
    the writer has not written yet — or None. Its scrobble may already be on
    Last.fm (scrobbled mid-listen) while its history row is written only
    when it ends — an import of the Last.fm history stops short of it. Under
    the lock a tick holds: a listen is open, or waiting for its write, or its
    row is written."""
    with _lock:
        return min((s.started_at for s in (_play_session, *_saving) if isinstance(s, _PlaySession)),
                   default=None)


def follow(item, track_id: str) -> None:
    """`item`'s track is another uuid now — the canon rewrote it (a rename,
    a merge), or the item's file belongs to another track — written onto the
    item here, in one step with the listen in progress of that very item: a
    listen is one listen across a rewrite of its track's uuid. Nothing is
    saved and nothing reopened — no second now-playing, no second scrobble —
    and what is saved at its end goes against the uuid that exists."""
    with _lock:
        item.track_id = track_id
        s = _play_session
        if s is not None and s.item is item:
            s.track_id = track_id


def stop_in(items: list) -> Optional[tuple[int, float]]:
    """Where the listen of `items` stopped: the 0-based index of the item
    last heard among them (by identity — a track queued twice is two slots)
    and its second; one heard within its last 10 s is the next item at 0
    (none past the last: the list was heard out). None when nothing of
    `items` sounded — a queue never played, or one the last sound was not
    of."""
    return heard_in(items)[1]


def heard_in(items: list) -> tuple[bool, Optional[tuple[int, float]]]:
    """Whether the last sound was of one of `items`, and where their listen
    stopped (stop_in), in one reading: heard with no stop is a list heard
    out, not heard is a list nothing of which sounded — what a session a
    Play continues tells apart (sessions.grown_snapshot): the first clears its stop,
    the second keeps the one it had."""
    with _lock:
        heard = _last_heard
    if heard is None:
        return False, None
    item, second, length = heard
    at = next((i for i, it in enumerate(items) if it is item), None)
    if at is None:
        return False, None
    length = length or item.duration_seconds or 0.0
    if length > 0 and second >= length - _STOP_NEAR_END:
        return True, ((at + 1, 0.0) if at + 1 < len(items) else None)
    return True, (at, round(float(second), 2))


def heard_to_keep() -> Optional[tuple]:
    """The stop as the manager keeps it with the queue: what sounded last —
    (item, second, length) — whether it is open (_heard_open), and the listen
    that stands there with its output out of hearing (_PlaySession.lost) as
    what it had come to, else None; None when nothing sounded."""
    with _lock:
        if _last_heard is None:
            return None
        s, listen = _held(), None
        if s is not None and s.item is _last_heard[0]:
            listen = {"started_at": s.started_at.isoformat(), "ended_at": s.ended_at.isoformat(),
                      "second": s.max_position, "reached": s.reached, "length": s.track_length,
                      "scrobbled": s.scrobbled, "submitted": s.submitted}
        return (*_last_heard, _heard_open, listen)


def heard_before(item, second: float, length: float, open_: bool, listen: Optional[dict] = None) -> None:
    """The stop the persisted queue kept, on its slot as the start restored
    it (PlaybackManager._restore_persisted_queue): what sounded last before
    this process, read by stop_in — the resting queue's status, the archive
    — as a stop heard here is, until something sounds (B-353). One kept
    open is judged by the output's first word (track_play_event). `listen`:
    the one held at that stop, held on: the tab that comes back goes on with
    it, any other word ends it where it was last heard."""
    global _last_heard, _heard_open, _heard_owed, _play_session
    s = _play_session
    if listen is not None:
        s = _PlaySession(_play_identity(item), datetime.fromisoformat(listen["started_at"]), listen["length"])
        s.ended_at = datetime.fromisoformat(listen["ended_at"])
        s.max_position, s.reached = listen["second"], listen["reached"]
        s.scrobbled, s.submitted = listen["scrobbled"], listen["submitted"]
        s.item, s.lost = item, True
    with _lock:
        _play_session = s
        _last_heard = (item, second, length)
        _heard_open = open_
        _heard_owed = "start" if open_ else None


def silenced(*, plays_on: bool, away: bool = False, unheard: bool = False) -> bool:
    """The output fell silent with no tick of the tracker's to say so: it
    went away (`disconnected`, which ends no listen), or was let go (an
    output switch, a hold, the node's stop). Whether a stretch of sound was
    going on — its stop settled here, open where the output may sound on
    unheard (`plays_on`: an HQPlayer gone, or let go with no Stop of the
    node's or its job's). `away`: gone out of reach, still the output — the
    stop kept open here is owed a judgment by its return's first word, as a
    start's is (B-356). `unheard`: a tab the node lets go of as it stops, which
    keeps its track: the listen is held as one out of hearing, and kept over
    the start (heard_to_keep)."""
    global _sounding, _heard_open, _heard_owed
    with _lock:
        was, _sounding = _sounding, False
        if was:
            _heard_open = plays_on
            _heard_owed = _heard_owed or ("away" if plays_on and away else None)
            _fell_silent.notify_all()
        if unheard and _play_session is not None:
            _play_session.lost = was = True
    return was


def sounding() -> bool:
    """Whether the latest tick sounded a slot of ours."""
    with _lock:
        return _sounding


def silent(within: float) -> bool:
    """Wait for the stretch of sound to end — the tick that says the output
    fell silent settles its stop (track_play_event) — at most `within`
    seconds: whether it ended. Its event, never a look on a timer."""
    with _lock:
        return _fell_silent.wait_for(lambda: not _sounding, timeout=within)


def stop_stands() -> None:
    """The output that owed the open stop its judgment — the one the start
    attached, or the HQPlayer gone out of reach — was let go before its
    word, or none was attached: the open stop stands; another output's word
    says nothing of where that one went (heard_before, silenced)."""
    global _heard_owed
    with _lock:
        _heard_owed = None


def _play_identity(item) -> Optional[dict]:
    """Source-agnostic identity for the playing QueueItem: its track UUID
    (owned AND phantom carry it) + optional media_file_id. None when the item
    is not a known Sautium track (a foreign / out-of-library URI in the queue)."""
    if item is None or not item.track_id:
        return None
    return {
        "track_id": item.track_id,
        "media_file_id": item.media_file_id,
        "artist": item.artist,
        "title": item.title,
        "album": item.album or None,
        "duration": item.duration_seconds,
    }


def _save_play_session(s: "_PlaySession") -> None:
    """Persist a finished session to listening_history, re-derive the track's
    local_play_stats row from its history (play_stats.PLAY_STATS_SQL — the
    stats are a function of the history, never counters of their own) and
    scrobble. Source-agnostic: keys on the track UUID, so phantom plays persist
    exactly like owned (media_file_id is NULL for phantoms)."""
    try:
        completed = s.completed
        skipped = not s.scrobble_ready and not s.cut and not s.lost
        # Both ends from the one clock the start came from: an end stamped by
        # PostgreSQL's now() landed up to ~2 s before its own start on the master.
        _write_listen({"mf": s.media_file_id, "tid": s.track_id, "start": s.started_at,
                       "end": s.ended_at,
                       "dur": s.max_position, "pct": s.percent_listened,
                       "comp": completed, "skip": skipped})
        if completed:
            _submit(s)
            if not s.scrobbled and _lastfm_report(
                    "scrobble", track_id=s.track_id, artist=s.artist, title=s.title,
                    started_at=s.started_at, album=s.album, duration=s.duration):
                s.scrobbled = True
            logger.debug("play: %s — %s (%.0f%%) track=%s",
                         s.artist, s.title, s.percent_listened, s.track_id)
        else:
            logger.debug("skip: %s — %s (%.0f%%) track=%s",
                         s.artist, s.title, s.percent_listened, s.track_id)
    except Exception as e:
        logger.error("save play session failed: %s", e)


def _first_play(started_at: datetime) -> None:
    """A listen opened (a write handed to the one writer): the node's first
    is its first track played, for support (diag_events.reached), at the
    listen's start — any output, a stream's too; not its end, which a quit
    mid-track never writes. Once the row stands this process hands over no
    more. The write says its own failure: the writer goes on."""
    global _first_play_said
    try:
        with _transaction() as cur:
            diag_events.reached(cur.connection, "first_play", ts=started_at)
    except Exception as e:
        logger.error("the node's first listen was not noted for support: %s", e, exc_info=True)
        return
    with _lock:
        _first_play_said = True


_LISTEN_TRACK = listen_track_sql("%(mf)s", "%(tid)s::uuid")

# The references as their foreign keys keep them — the row is written when the
# listen ends, after the fact: a file that left the library meanwhile is NULL
# (ON DELETE SET NULL), a track that did takes the listen with it (ON DELETE
# CASCADE); against the track whose row the save holds
_INSERT_LISTEN = (
    "INSERT INTO listening_history "
    "(media_file_id, track_id, started_at, ended_at, "
    " duration_listened, percent_listened, completed, skipped) "
    "SELECT (SELECT mf.id FROM media_files mf WHERE mf.id = %(mf)s), t.id, "
    "       %(start)s, %(end)s, %(dur)s, %(pct)s, %(comp)s, %(skip)s "
    "FROM tracks t WHERE t.id = CAST(%(track)s AS uuid) "
    # Once: a power cut between this row and the queue's next write leaves
    # the listen kept there (heard_to_keep), closed again after the start
    "AND NOT EXISTS (SELECT 1 FROM listening_history h WHERE h.track_id = t.id AND h.started_at = %(start)s) "
    "RETURNING track_id::text AS track_id")


def _write_listen(p: dict) -> None:
    """A finished listen's row and its track's stats, in one transaction
    that first waits out a rewrite of that track in flight — its row locked
    (play_stats.TRACK_LISTEN_LOCK_SQL, B-146): the row is written before
    the canon's rewrite, which then carries it, or after it — the track read
    again once the row is held, against what the rewrite left — and after
    another save of the track, whose listen its stats then count."""
    with _transaction(cursor_factory=RealDictCursor) as cur:
        # The file's row before the track's, as a removal of files takes them
        # (the file, then its orphaned track): the other way round, a removal
        # that has the file and waits for the track waits on the save as the
        # save waits on it
        cur.execute("SELECT 1 FROM media_files WHERE id = %(mf)s FOR KEY SHARE", p)
        held = None
        cur.execute("SAVEPOINT hop")
        while True:
            cur.execute(f"SELECT {_LISTEN_TRACK}::text AS t", p)
            track = cur.fetchone()["t"]
            if track == held:
                break
            # A rewrite that committed between the read and the lock moved the
            # listen on (a row renamed or merged away is no longer there to
            # lock), to a track whose next rewrite only that track's row
            # holds off: its row too, until the read stands under the row
            # held. The row of a track the read left is let go (the hop's
            # savepoint rolled back): held, a rewrite that locks the next one
            # first and then it would wait on the save as the save waits on it
            if held is not None:
                cur.execute("ROLLBACK TO SAVEPOINT hop")
            cur.execute(TRACK_LISTEN_LOCK_SQL, {"t": track})
            held = track
        cur.execute(_INSERT_LISTEN, dict(p, track=held))
        row = cur.fetchone()
        cur.execute(PLAY_STATS_SQL, {"ids": [row["track_id"] if row else p["tid"]]})


def track_play_event(state_name: str, position: float, length: float,
                     item, *, external: bool = False, holds: bool = False,
                     corrected: bool = False, taken: bool = False, restart: bool = False,
                     away: bool = False,
                     plays_on: bool = False, afresh: bool = False, again: bool = False) -> bool:
    """Advance listening-history / scrobble state from one status tick. Mirrors
    the retired daemon's _handle_event, but resolves identity from the
    canonical queue item (source-agnostic) — so phantom previews are tracked
    too. Runs on the active output's thread that says the status (for DLNA
    the loop a person's Next or Stop waits on), outside its locks; a listen
    it ends is handed to the one writer of finished listens (_write_ended)
    and the tick returns — the write may wait out a rewrite of the listen's
    track (B-275) — Last.fm calls are fired async.

    Sessions are keyed on the item's track UUID, NOT its queue slot: queue
    mutations shift every slot (a removal ahead of the playing track moves it
    down one) while the LISTEN doesn't change — slot-keyed sessions were
    closed+reopened on every shift, spraying a phantom play + scrobble per
    removal. A tick whose slot resolves to no item (mid-mutation, the
    backend's index momentarily stale) carries no identity: it only advances
    the current session and must never close it. A tick the backend reports
    as `external` is no such gap — the output reads an entry that is not
    ours — so the listen before it ends there. The same track re-starting
    from the top (repeat-one, a duplicate slot, a deliberate replay) IS a new
    listen — detected by the position falling back to the start: a play from
    the top the node asked for, or the output's own. `corrected`: the output
    set its clock to where it plays, a Seek of the node's having not taken
    it there — that fall is no restart, and never splits the listen (N-19:
    a switch's start the renderer played from the top while the clock ran
    on from the switch's second; corrected under 5 s, the next play would
    have counted as a second listen). An output switch carries the listen over
    (carry_listen); `holds`: the output holds the slot's spot, stopped
    there, and its play press resumes it — or has begun to: the start under
    way that took the spot, read before the output took the start. `taken`: another controller took
    the output from this listen — or stopped it under the listen, the
    output's verdict on it still to come — and the output holds where it was
    cut: a takeover is a pause for the listen (ROON-COEX F6). It is held as
    it was, none of the other controller's seconds counted; taken back at its
    spot the same listen goes on — one history row, one scrobble at the
    usual line, no second now-playing — and another track started instead
    ends it at its own seconds. `restart`: the output restarted under the
    listen (HQPlayer's own restart, a crash), its statuses so marked until it
    holds the queue again — no judgment of the track (B-286). The listen is
    held as a switch's carried one and is a skip no more: its track played
    again — from where it was or from the top — goes on with it, and
    whatever else ends it, as a carried listen ends, at its own seconds. `away`:
    the output is out of hearing and may play the track on (a browser tab whose
    channel dropped), or its sound card went under the track (the node's own
    output), or its renderer did: stopped, its spot held. The listen is held
    — closed and opened again, one play was two listens and two scrobbles —
    until the output is heard again, or another word ends it: another track, a
    Stop. The playing item's track rewritten under the listen (follow) is the
    same listen: the tick reads the item's uuid and the session's under one
    lock with that re-key. A listen the tick ends is handed over under it
    (_saving).

    Returns whether the stop settled at this tick (_sounding): it ended a
    stretch of sound — a pause, a Stop, the output taken, an entry not ours,
    a seek's load — or another slot sounded, a listen's end; and whether the
    listen kept with the queue (heard_to_keep) began to be, or is no more. A tick with no
    slot (mid-mutation) sounds on: the stretch goes on. `plays_on`: the
    output plays on with no node (HQPlayer) — its stop is open while it
    sounds, and an open stop owed a judgment — the start's, or one kept as
    HQPlayer went out of reach — is judged by its first word: a slot of
    ours sounding keeps it (its ticks replace it); a slot of ours paused is
    the stop, at its second, standing (B-355); any other word drops it — it
    went on past the stop, or stopped where no word of it was heard (B-353)
    — unless, judging a return, that word is HQPlayer's own that it
    restarted while away (`afresh`: its take counted afresh, said on the
    first status after the return) and holds no one else's play: cut where
    it was last heard, the stop stands (B-356). A start's judgment takes no
    such word: what HQPlayer did before the node started is not known. A sounding tick with no slot judges nothing: the word
    that names one does; nor does a status said `again` over a silence —
    the last answer, not one HQPlayer gave since."""
    global _sounding, _heard_open, _heard_owed, _last_heard
    with _lock:
        before, held = _last_heard, _held()
        ended = _track_play_event(state_name, position, length, item, external=external,
                                  holds=holds, corrected=corrected, taken=taken, restart=restart, away=away)
        sounds = state_name == "playing" and not external and not taken
        moved = _last_heard is not before and (before is None or before[0] is not _last_heard[0])
        settled = moved or (_sounding and not sounds) or held is not _held()
        if sounds or settled:
            _heard_open = sounds and plays_on
        fell, _sounding = _sounding and not sounds, sounds
        if fell:
            _fell_silent.notify_all()
        if _heard_owed and state_name in _DECISIVE and not again and not (sounds and item is None):
            owed, _heard_owed = _heard_owed, None
            ours = not (external or taken)
            if plays_on and not sounds:
                settled = True
                if state_name == "paused" and item is not None and ours:
                    _last_heard = (item, position, length)
                    _heard_open = False
                elif afresh and ours and owed == "away":
                    _heard_open = False
                else:
                    _last_heard = None
        if ended is not None:
            _hand_over(ended)
    return settled


def _held() -> "Optional[_PlaySession]":
    """The listen whose output is out of hearing, under the lock."""
    return _play_session if _play_session is not None and _play_session.lost else None


def hand_over(write: Callable[[], None]) -> None:
    """`write` to the one writer, behind everything handed to it before:
    a listening session's archive or rotation (playback.sessions), which may
    wait out a rewrite of a track it names as a listen's write does. The
    caller returns at once; `write` says its own failure."""
    with _lock:
        _hand_over(write)


def behind_writes(fn: Callable[[], None]) -> None:
    """`fn` once everything handed to the writer so far is written: last in
    the writer's line while a write waits, at once on the caller's thread
    when none does — never a writer started for it. For what must follow the
    write of a listen a tick ended and costs nothing to run: the Last.fm
    scrobbles' flush (lastfm_scrobbles.flush), on every pause."""
    with _lock:
        if _saving:
            _saving.append(fn)
            return
    fn()


def _hand_over(write: "Union[_PlaySession, Callable[[], None]]") -> None:
    global _writer
    _saving.append(write)
    if _writer is None:
        # On a lane of its own (db_pool, since 2026-12-23): where every
        # connection of the shared pool was in use the listen was lost, and
        # a listen waits for no page now
        _writer = threading.Thread(target=run_on_lane, args=("listen", _write_ended), name="listen-writer", daemon=True)
        _writer.start()


def _write_ended() -> None:
    """The one writer of finished listens and of the listening sessions'
    writes: what was handed over, in that order, each in a transaction of its
    own (_save_play_session, a session's write), taken off `_saving` once
    written; gone with the last — the next hand-over starts it again."""
    global _writer
    while True:
        with _lock:
            if not _saving:
                _writer = None
                _settled.notify_all()
                return
            s = _saving[0]
        if isinstance(s, _PlaySession):
            _save_play_session(s)
        else:
            s()
        with _lock:
            _saving.pop(0)


def written(timeout: Optional[float] = None) -> bool:
    """Everything handed to the writer so far is written — waited for
    (`timeout` at most); False if it ran out first."""
    with _settled:
        return _settled.wait_for(lambda: _writer is None, timeout)


def stop(timeout: float) -> None:
    """At the backend's stop, once its output says no more: the listens the
    last ticks ended, and the sessions' writes, are written before the
    connections close — `timeout` at most (what is left of the stop's bound).
    A write held past it (a rewrite of its track still in flight) is written
    only if that rewrite ends before the connections close, said."""
    if not written(timeout):
        with _lock:
            listens = sum(isinstance(s, _PlaySession) for s in _saving)
            others = len(_saving) - listens
        logger.error("%d finished listen(s) and %d other write(s) (listening sessions, the first listen's "
                     "note) not written within the stop's bound (%.1f s left of it): lost unless written "
                     "before the connections close",
                     listens, others, timeout)


def _track_play_event(state_name: str, position: float, length: float, item, *,
                      external: bool, holds: bool, corrected: bool, taken: bool,
                      restart: bool, away: bool) -> "Optional[_PlaySession]":
    """The tick's step under the lock; returns the listen it ended, to be
    written."""
    global _play_session, _carried, _last_heard

    if restart and _play_session is not None:
        # Whatever ends the listen from here, the restart did: no skip
        _play_session.cut = True
    if taken and _play_session is not None and (external or state_name != "playing"):
        return None
    if external:
        # HQPlayer's playlist edited in its own window, another controller:
        # nothing of this is a listen, and carrying the open one on would
        # credit its seconds to the track before it.
        _carried = False
        ended, _play_session = _play_session, None
        return ended

    ident = _play_identity(item)
    same_track = (_play_session is not None and ident is not None
                  and ident["track_id"] == _play_session.track_id)
    if corrected and _play_session is not None and (same_track or ident is None):
        # A tick with no identity (mid-mutation) is still this listen's
        _play_session.corrected_to(position)
    if restart and _play_session is not None and state_name != "playing":
        # Held as a switch's carried listen: until its track plays again, or
        # another word ends it (carry_listen)
        _carried = True
        return None
    if same_track or (away and ident is None and _play_session is not None):
        # Once out of hearing, what became of it is not known until it plays
        # again: another tab that takes over its spot is no word of it
        _play_session.lost = away or (_play_session.lost and state_name != "playing")
        if away and state_name != "playing":
            # ...and carried on by an output heard again that holds its spot
            _carried = True
            return None
    if state_name != "playing":
        if _play_session is not None and (
                state_name == "paused"
                or (state_name == "loading" and same_track)
                or (_carried and (ident is None or (same_track and holds)))):
            # Interruptions, not the end of the listen: a pause, a seek
            # that reloads the same track (Opus streams re-encode from the
            # offset), the output a switch went to attaching (it names no
            # track yet) or holding the track's spot. Closing the session
            # here wrote a "skipped" history row and a skip_count per pause,
            # and the resume re-opened one that re-counted the prefix and
            # re-sent Last.fm now-playing with the resume as its start time.
            # Anything else ends it: a Stop on the new output among it.
            return None
        _carried = False
        ended, _play_session = _play_session, None
        return ended
    _carried = False

    if item is not None and not taken:
        _last_heard = (item, position, length)

    if ident is None:
        if _play_session is not None:
            _play_session.update_position(position)
        return None

    if same_track and _play_session.cut:
        # Its track again after the output's restart: the same listen, its
        # timeline going on from here — a start from the top is no replay
        _play_session.cut = False
        _play_session.corrected_to(position)
    ended = None
    restarted = (same_track and position < 5.0
                 and _play_session.reached > 30.0)
    if not same_track or restarted:
        ended = _play_session
        # Aware UTC: a naive local clock written through the UTC session put
        # every launcher listen hours off (play_stats.repaired_start).
        _play_session = _PlaySession(ident, datetime.now(timezone.utc), length)
        if not _first_play_said:
            # The node's first listen, at its start: by the one writer, never
            # on the tick's thread
            _hand_over(lambda started=_play_session.started_at: _first_play(started))
        try:
            _lastfm_report(
                "update_now_playing", track_id=ident["track_id"], artist=ident["artist"] or "",
                title=ident["title"] or "", album=ident.get("album"), duration=ident.get("duration"))
        except Exception as e:
            # Never the status push's end: the listen goes on being tracked
            logger.error("Last.fm: now-playing not sent: %s", e)
        try:
            import listenbrainz_submit
            listenbrainz_submit.playing_now(artist=ident["artist"] or "", title=ident["title"] or "",
                                            album=ident.get("album"), duration=ident.get("duration"))
        except Exception as e:
            # Never the status push's end: the listen goes on being tracked
            logger.error("ListenBrainz: now-playing not sent: %s", e)

    _play_session.item = item
    _play_session.update(position, length)
    if _play_session.scrobble_ready:
        _submit(_play_session)
    if not _play_session.scrobbled and _play_session.scrobble_ready:
        try:
            _play_session.scrobbled = _lastfm_report(
                "scrobble", track_id=_play_session.track_id,
                artist=_play_session.artist, title=_play_session.title,
                started_at=_play_session.started_at, album=_play_session.album,
                duration=_play_session.duration)
        except Exception as e:
            # Never the status push's end: the listen goes on being tracked,
            # and the next tick, or its end, queues it
            logger.error("Last.fm: the listen was not queued: %s", e)
    return ended
