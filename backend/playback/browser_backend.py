"""
Browser output ("this device"): the web-UI tab that selected it becomes
the renderer (HARDWARE-TIERS §2.6).

Fully event-driven in both directions. Down: transport directives ride a
per-tab SSE command channel (GET /api/player/browser/channel — opened by
the renderer tab; a NEW subscriber displaces the old one, which receives
a `released` directive). Up: the tab POSTs its <audio> element events
(playing/paused/ended/timeupdate/error — element callbacks, not polling)
to /api/player/browser/event, and those become the PlaybackStatus feed.

Media rides the SAME origin as the app (plain HTTP on the LAN) via short-lived signed URLs
(media_urls) — audio elements can't set HMAC headers, and an https page
can't fetch the plain-http LAN proxy (mixed content).

Tab lifetime: a closed tab drops its SSE stream; after a grace period
with no reconnect the backend reports `stopped` — the queue survives, any
tab (or output) can pick it up.

The tab's own <audio> is the truth of what sounds: a Pause, a resume or a
Seek made in that tab happens there at the tap and is told here by its
event. A node restarted under a playing tab learns the rest as the channel
opens again: the tab says what it holds (attach_tab), and is handed what
other pages asked meanwhile (_say).

A start may wait — for its slot's stream, or for the tab's channel — while
the tab plays the track before it. The node holds both: what will start is
its slot, second and state (`loading`), what sounds now is `_plays_out`, and
the tab's events speak of that one alone (_hear). Nothing else follows it.
"""

import asyncio
import logging
import threading
from typing import Optional

import media_urls

from playback.base import (Capabilities, PlaybackStatus, PlayerBackend, Sounding, new_id,
                           not_opened)
from playback.queue import CanonicalQueue, QueueItem

logger = logging.getLogger(__name__)

_DISCONNECT_GRACE_S = 5.0

# What a tab's event says of its element
_STANDS = {"playing": "playing", "timeupdate": "playing", "paused": "paused", "error": "stopped"}

# What each word to the tab makes void of the words kept for it (_say). A
# start ("load") is of another slot, or of this one from a second of its own
_VOIDS = {"pause": {"pause", "play"}, "play": {"pause", "play"}, "seek": {"seek"},
          "volume": {"volume"}, "stop": {"pause", "play", "seek", "stop"},
          "load": {"pause", "play", "seek", "stop"}}


class BrowserBackend(PlayerBackend):
    id = "browser"
    label = "This device (browser)"

    def __init__(self, emit, queue: CanonicalQueue):
        super().__init__(emit)
        self._queue = queue
        self._lock = threading.Lock()
        # The single active renderer tab: its id and its SSE feed
        # (asyncio.Queue + the loop it lives on, for thread-safe pushes).
        self._tab: Optional[str] = None
        self._channel: Optional[asyncio.Queue] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._grace_timer: Optional[threading.Timer] = None

        self._index = 0                # 1-based canonical slot
        self._current_ident: Optional[str] = None   # media identity of that slot
        # The track the tab holds — its item and the identity the tab names it
        # by — or None: a new queue takes its slot away and leaves it sounding
        # under the queue's own first start
        self._given: Optional[QueueItem] = None
        self._given_media: Optional[str] = None
        # The tab's list is of the process before this one (a restart under
        # it): its streams go by tokens this process never made
        self._strange = False
        self._unplayable: Optional[str] = None   # why the last start found nothing to play
        self._state = "stopped"
        self._position = 0.0
        self._length = 0.0
        self._volume = 100.0
        # Bumped on every server-initiated track start; events stamped with
        # an older epoch are stale (they raced a newer load directive) and
        # must not resync the index or position. 0 means THIS process has
        # issued no directive yet — nothing can be stale relative to it, so
        # the first event after a backend restart hands its epoch over (see
        # on_client_event): the tab kept playing through the restart and is
        # the only one who knows the slot and the position.
        self._epoch = 0
        # The newest of the tab's events heard, by its own count: two in
        # flight apply in the order the tab made them (_hear)
        self._seq = 0
        # The person's words said while no tab held the channel, in order,
        # for the tab that comes back still holding its track (attach_tab)
        self._owed: list[dict] = []
        # A play intent that arrived while NO renderer tab was attached
        # (e.g. the previous renderer closed): honored the moment a tab
        # claims the output, instead of silently playing into the void.
        self._pending_play_index: Optional[int] = None
        # The slot a start waits on for its stream (playback.substitute): a
        # queue edit meanwhile moves the wait with it, by identity
        self._waiting_on: Optional[QueueItem] = None
        # What the tab sounds meanwhile: the track before that start
        self._plays_out: Optional[Sounding] = None
        # The start's id, which the tab is told: a Pause it made knowing of
        # that very start drops it, however late the node hears
        self._start_id = 0
        # That intent is an output switch's (play_on): the tab that chose
        # this output claims it a moment later — no "no playback device".
        self._handover = False
        # The slot and second an output switch carried over (resume_at) are
        # held until something plays there, the person stops, or a start goes
        # elsewhere: stopped on them, the status says so (`resume`), as any
        # output holding a spot does — the listen the switch carried goes on,
        # and a switch away carries the spot on
        self._holds_spot = False

    @property
    def renderer_attached(self) -> bool:
        """A renderer tab currently holds the command channel — surfaced in
        the status payload so control surfaces can tell 'remote control'
        from 'nobody is playing'."""
        return self._channel is not None

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._emit_now()
        logger.info("browser output active — waiting for a renderer tab")

    def shutdown(self) -> None:
        self._push({"cmd": "released"})
        self._cancel_grace()
        logger.info("browser output detached")

    def capabilities(self) -> Capabilities:
        return Capabilities(volume=True, volume_kind="percent", seek=True,
                            gapless=False)

    def resume_at(self, index: int, position: float = 0.0) -> None:
        item = self._queue.item_at(index)
        if item is None:
            return
        self._index = index
        self._current_ident = self._item_ident(item)
        self._length = item.duration_seconds or 0.0
        # The tab that claims the output is primed there (attach_tab), and
        # the play press starts there
        self._position = position
        self._holds_spot = True
        self._emit_now()

    def slot_ready(self, index: int, item=None) -> None:
        """The stream for a slot landed (playback.substitute): a play parked
        on that slot starts now; a tab waiting on it with nothing to play
        learns the slot is loadable on its next status. `item`, the slot's
        own item: where the wait stands now, whatever the index said."""
        if item is not None and item is self._waiting_on:
            index = self._queue.index_of(item) or index
        if self._pending_play_index == index and self._index == index:
            self._go(index, self._position)
        elif self._index == index and self._state != "playing":
            self._emit_now()

    # -- renderer-tab channel (called from the SSE endpoint) -----------------

    def attach_tab(self, tab: str, channel: asyncio.Queue,
                   loop: asyncio.AbstractEventLoop, holds: Optional[dict] = None) -> None:
        """A tab opened the command channel. Takeover rule: the newest tab
        wins; the previous one is told to release its <audio>.

        `holds`: what the tab says it holds as it opens the channel — an
        event of its own (_hear's arguments), whether the person paused it
        there (`said`) and the start it knows to wait (`waits`); None for a
        tab with no track, a page just loaded. A tab whose word stands goes on
        as it is, playing or paused: the node takes its slot and second from
        it — a node just restarted knew neither — and hands it the words said
        while no tab was here. Any other tab is primed with the node's slot,
        paused."""
        with self._lock:
            if self._channel is not None and self._tab != tab:
                self._push_locked({"cmd": "released"})
                logger.info("browser renderer takeover: %s → %s", self._tab, tab)
            self._tab = tab
            self._channel = channel
            self._loop = loop
            self._seq = 0           # a page counts its events from its load
            owed, self._owed = self._owed, []
        self._cancel_grace()
        words = [d["cmd"] for d in owed]
        logger.info("browser renderer attached: tab %s (holds: %s, pending play: %s, said meanwhile: %s)",
                    tab[:8], holds and holds["event"], self._pending_play_index, words)
        parked, position = self._pending_play_index, self._position
        if "play" in words and holds is not None:
            # The start parked is a bare Play: the tab goes on from its own
            # second. Any other is newer than what the tab holds, which plays
            # out under it
            self._pending_play_index = self._waiting_on = None
            self._handover = False
        restarted = self._epoch == 0
        said, knows = (holds.pop("said", None), holds.pop("waits", None)) if holds else (None, None)
        stands = holds is not None and self._hear(**holds)
        if stands and said == "pause" and knows and knows == self._start_id and self._start_waits():
            self._end_wait()            # paused there while the node was not heard, over this very start
            knows = None
        if not stands:
            self._given = self._given_media = self._plays_out = None
        elif self._pending_play_index is None:
            if not restarted:
                # The queue's edits the tab missed. A node just restarted has
                # no better list than the tab's own, whose streams it holds
                self._push({"cmd": "queue", "queue": self._tail()})
            if knows:
                self._push({"cmd": "waits", "id": 0})       # that start is over, or went with its node
            self._hand_over(owed)
            self._emit_now()
            return
        # The node's own slot and second hold the words already, the volume aside
        volume = [d for d in owed if d["cmd"] == "volume"]
        if parked is not None:
            # A play intent queued up while no renderer existed — honor it
            # now on the tab that just claimed the output, from the second
            # it was asked at.
            self._handover = False
            self._go(parked, position)
            self._hand_over(volume)
            return
        self._hand_over(volume)
        # (Re)prime the tab with the current slot, paused — the user
        # presses play (that tap is also the autoplay-unlock gesture).
        # The directive carries the last known position so a reloaded page
        # resumes where the music was, not from zero.
        item = self._queue.item_at(self._index)
        if item is None:
            return
        if self._media_url(item) is None:
            # Its stream is not here yet: nothing to prime the tab with. The
            # slot and its second stand, and the play press starts them
            if self._state != "stopped" or self._position > 0:
                self._state, self._holds_spot = "stopped", True
                self._emit_now()
            return
        self._given, self._given_media, self._strange = item, self._item_ident(item), False
        self._push(self._load_directive(self._index, item, play=False,
                                        position=self._position))
        if self._state == "playing" or (self._state == "stopped" and self._position > 0):
            # A freshly primed element is paused by definition (a
            # reloaded page cannot resume without a user gesture).
            # Claiming "playing" here deadlocks the UI: the pause the
            # play/pause button then sends is a no-op on an already
            # paused element and no event ever corrects the state. A
            # spot an output switch carried over is primed paused too.
            self._state = "paused"
            self._emit_now()

    def _held(self, media: Optional[str], number: Optional[int]) -> tuple:
        """The slot and the item of the track a tab names by its identity
        (`media`) and by the number it knew: an edit may have renumbered the
        queue meanwhile, or a new queue taken its place. No slot for one the
        queue holds no more; the item then is the one the tab was given, or
        None. Streams of the process before go by their number alone."""
        at = self._queue.item_at(number)
        if media is None or (at is not None and self._item_ident(at) == media):
            return number, at
        if media == self._given_media:
            return self._queue.index_of(self._given), self._given
        slot = self._nearest(media, number or 0)
        if slot is None and self._strange and media.startswith("p"):
            slot = number
        return slot, self._queue.item_at(slot)

    def _nearest(self, ident: str, index: int) -> Optional[int]:
        """The slot nearest `index` that holds the media `ident`."""
        slots = [i for i, it in enumerate(self._queue.snapshot(), start=1)
                 if self._item_ident(it) == ident]
        return min(slots, key=lambda i: abs(i - index), default=None)

    def _hand_over(self, owed: list[dict]) -> None:
        """The words said while no tab held the channel, said now to the tab
        that holds it."""
        for d in owed:
            if d["cmd"] == "seek":
                self.seek(d["position"])
            elif d["cmd"] == "volume":
                self.set_volume(d["level"])
            else:
                {"pause": self.pause, "play": self.play, "stop": self.stop}[d["cmd"]]()

    def detach_tab(self, tab: str, channel: asyncio.Queue) -> None:
        """The tab's SSE stream ended (closed tab / navigation). After a
        short grace (reloads reconnect quickly) the output reports stopped.
        Only the connection that holds the output lets it go: a tab that
        reconnects after a drop opens its new channel before the node learns
        the old socket is gone, and the old stream's end, minutes later, is
        no news about the new one."""
        with self._lock:
            if self._tab != tab or self._channel is not channel:
                return
            self._channel = None
            self._loop = None
        self._cancel_grace()
        timer = threading.Timer(_DISCONNECT_GRACE_S, self._grace_expired)
        timer.daemon = True
        self._grace_timer = timer
        timer.start()

    def _grace_expired(self) -> None:
        with self._lock:
            if self._channel is not None:
                return   # reconnected in time
        self._plays_out = None
        if self._state != "stopped":
            self._state = "stopped"
            self._emit_now()
        logger.info("browser renderer tab gone — output stopped")

    def _cancel_grace(self) -> None:
        if self._grace_timer is not None:
            self._grace_timer.cancel()
            self._grace_timer = None

    def _push(self, directive: dict) -> None:
        with self._lock:
            self._push_locked(directive)

    def _say(self, directive: dict) -> None:
        """A person's word to the tab. With no tab on the channel — one that
        reconnects, or plays on through a restart of the node — it is kept for
        the tab that comes back (attach_tab), as a start is: it was taken, and
        the music it was about does not go on past it."""
        with self._lock:
            self._void_locked(directive["cmd"])
            if self._channel is None:
                self._owed.append(directive)
            else:
                self._push_locked(directive)

    def _void_locked(self, cmd: str) -> None:
        self._owed = [d for d in self._owed if d["cmd"] not in _VOIDS[cmd]]

    def _push_locked(self, directive: dict) -> None:
        if self._channel is None or self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._channel.put_nowait, directive)

    # -- events from the tab (called from the POST endpoint) --------------------

    def on_client_event(self, tab: str, event: str, position: Optional[float],
                        duration: Optional[float],
                        queue_index: Optional[int] = None,
                        epoch: Optional[int] = None,
                        seq: Optional[int] = None, media: Optional[str] = None,
                        said: Optional[str] = None) -> Optional[dict]:
        """Returns an optional payload for the POST response — the only
        downlink that provably works from a frozen background tab (its SSE
        channel is dead exactly when radio refills matter). `said`: the
        person's word in that tab the event is of (pause|play|seek) — newer
        than any kept for it, and a Pause drops a start that waits, as the
        route's does."""
        if tab != self._tab:
            # A displaced tab still flushing events — or, after a restart, the
            # tab that plays on: its channel opens again at this very answer
            # (auth.js `sautium:reached`) and says it all (attach_tab)
            logger.info("renderer event ignored (%s %s): %s",
                        "displaced tab" if self._tab else "not attached yet: tab", tab[:8], event)
            return None
        waits = self._start_waits()
        if not self._hear(event, position, duration, queue_index, epoch, seq, media):
            # An advance a later event overtook still wants its list
            return self._goes_on() if event == "advanced" and epoch == self._epoch else None
        if said in _VOIDS:
            with self._lock:
                self._void_locked(said)
                if said in ("pause", "play") and not waits:
                    self._pending_play_index = None     # a bare Play kept for the channel: answered, or withdrawn
            if said == "pause" and waits:
                self._end_wait()
        if event == "error":
            logger.warning("browser renderer error on slot %s", queue_index)
        if event == "ended" and not waits:
            return self._advance()
        if waits and event in ("ended", "advanced") and self._channel is None:
            # What sounded is over, and the start waits for a channel a phone
            # in a pocket may not open for long: this answer reaches it
            item = self._queue.item_at(self._index)
            if item is not None and self._media_url(item) is not None:
                return {"directive": self._load(self._index, item, play=True, position=self._position)}
        self._emit_now()
        return self._goes_on() if event == "advanced" else None

    def _goes_on(self) -> dict:
        """The answer to a tab that advanced by itself: a fresh list (new
        signed URLs + anything appended since the last load — radio refills
        land here one advance after they trigger), and whether anything of it
        may follow."""
        return {"queue": self._tail(), "waits": self._start_id if self._start_waits() else 0}

    def _start_waits(self) -> bool:
        """A start waits while the tab may play the track before it. Not a
        bare Play kept for the tab's channel: that one is of the tab's own
        track (play)."""
        return (self._pending_play_index is not None
                and all(d["cmd"] != "play" for d in self._owed))

    def _hear(self, event: str, position: Optional[float], duration: Optional[float],
              queue_index: Optional[int] = None, epoch: Optional[int] = None,
              seq: Optional[int] = None, media: Optional[str] = None) -> bool:
        """The tab's word on what it holds — its track's slot, second and
        state — taken over the node's own; while a start waits it is of the
        track that plays out, and moves nothing of the start. False for a word
        that says nothing any more: it raced a newer load directive, a later
        one of the tab's overtook it, or its track has left the queue."""
        adopted = False
        if epoch is not None and epoch != self._epoch:
            if self._epoch == 0 and epoch > 0:
                # No directive since this process started (a backend
                # restart under a playing tab): the tab's epoch is the
                # newest there is. Adopting it lets the slot/position/state
                # resync below happen instead of dropping every event and
                # reporting "stopped" over audible music.
                logger.info("renderer resynced after restart: epoch %s, slot %s, %s",
                            epoch, queue_index, event)
                self._epoch = int(epoch)
                adopted = self._strange = True
            else:
                logger.info("renderer event ignored (stale epoch %s != %s): %s",
                            epoch, self._epoch, event)
                return False
        if event != "timeupdate":
            # The renderer is a black box on the other side of an SSE
            # channel: without this line a track that quietly refuses to
            # play is indistinguishable from one that played and was
            # skipped. timeupdate is excluded — it fires every second.
            logger.info("renderer event: %s at %.1fs (slot %s, state %s)",
                        event, position or 0.0, queue_index, self._state)
        slot, item = self._held(media, self._index if queue_index is None else int(queue_index))
        state = "playing" if event == "advanced" else _STANDS.get(event)
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False        # a start went between (_load)
            # A Pause made in the tab is this word alone: a tick posted just
            # before it and landing after must not say "playing" for good
            if seq is not None:
                if seq < self._seq and state is not None:
                    return False
                self._seq = max(self._seq, seq)
            if self._start_waits():
                if item is None or state not in ("playing", "paused"):
                    self._plays_out = None          # over: its end, its error
                else:
                    # A tab that advanced by its own list before it heard that
                    # nothing follows is heard too: the start is still the next
                    self._given, self._given_media = item, media or self._item_ident(item)
                    self._plays_out = Sounding(
                        item, state, float(position or 0.0),
                        float(duration or 0.0) or item.duration_seconds or 0.0)
                return True
            if slot is None:
                logger.info("renderer event ignored (its track left the queue): %s", event)
                return False
            if slot != self._index:
                # The renderer advanced locally (mobile background path — see
                # _queue_tail). Within an epoch its slot is the truth; every
                # event carries it, so a lost `advanced` POST self-heals here.
                self._index = slot
                self._current_ident = self._item_ident(item) if item else None
                self._length = (item.duration_seconds or 0.0) if item else 0.0
                self._position = 0.0
                if not adopted:
                    self._owed = [d for d in self._owed if d["cmd"] != "seek"]   # of the track before
            self._given, self._given_media = item, media or (self._item_ident(item) if item else None)
            self._waiting_on = None         # the tab holds this slot's track
            if position is not None:
                self._position = float(position)
            if duration:
                self._length = float(duration)
            if state == "playing":
                self._holds_spot = False        # it plays: a spot held is spent
            # A timeupdate is posted only while the element plays: as good a
            # word of it as `playing`
            self._state = state or self._state
        return True

    def _advance(self) -> Optional[dict]:
        """Tab-driven advance past its local tail. The load directive rides
        the POST response, not the SSE push — `ended` means the tab's list
        ran dry, and if it is frozen in the background the response is the
        only way to hand it the next track."""
        nxt_index = self._index + 1
        item = self._queue.item_at(nxt_index)
        self._holds_spot = False
        with self._lock:
            words = [d["cmd"] for d in self._owed if d["cmd"] in ("pause", "stop", "play")]
            halted = words[-1:] in (["pause"], ["stop"])
            self._void_locked("load")
            self._pending_play_index = None
        if item is None or halted:
            # The end of the queue — or a Pause or a Stop kept for the tab's
            # channel, which its end has carried out: the play press starts
            # the last track over, never at its last second
            self._state = "stopped"
            self._position = 0.0
            self._emit_now()
            return None
        return {"directive": self._load(nxt_index, item, play=True)}

    # -- directives ------------------------------------------------------------------

    @staticmethod
    def _media_url(item: QueueItem) -> Optional[str]:
        # Snapshot the global quality setting into each track's signed URL —
        # the media route transcodes to Opus for the bandwidth tiers. Read
        # fresh per track so a mid-session change applies from the next one.
        from routers.settings import _read
        q = _read("output.stream_quality")
        # What THIS output opens (QueueItem.play, playback.substitute): a rip
        # here, or the stream standing in for a copy held elsewhere.
        src = item.opener()
        if src["kind"] == "file":
            return media_urls.signed_media_url(
                "file", str(src.get("media_file_id", item.media_file_id)), q)
        if src["kind"] == "proxy":
            return media_urls.signed_media_url("preview", src["token"], q)
        return None

    @staticmethod
    def _item_meta(item: QueueItem) -> dict:
        return {
            "title": item.title,
            "artist": item.artist,
            "album": item.album,
            "cover_id": item.cover_id,
            "cover_url": item.cover_url,
        }

    @staticmethod
    def _item_ident(item: QueueItem) -> Optional[str]:
        """Stable media identity for the renderer's blob cache — queue
        indexes shift on replace/reorder, so slot numbers alone would let a
        stale blob impersonate a different track."""
        src = item.opener()
        if src.get("kind") == "file" and (src.get("media_file_id") or item.media_file_id):
            return f"f{src.get('media_file_id') or item.media_file_id}"
        if src.get("kind") == "proxy":
            return f"p{src.get('token')}"
        return None

    # Mobile browsers freeze background tabs: the SSE channel is dead while
    # the screen is off, so track advancement must NOT round-trip through
    # the server. Every load ships the queue tail (signed URLs + metadata);
    # the tab advances locally inside its `ended` handler and notifies via
    # POST — the backend only resynchronizes. The limit keeps the deepest
    # tail entry comfortably inside the signed-URL TTL (40 tracks ≈ 3 h
    # vs 4 h), and every `advanced` refreshes the tail anyway.
    _QUEUE_TAIL_LIMIT = 40

    def _queue_tail(self, from_index: int) -> list:
        tail = []
        for offset in range(self._QUEUE_TAIL_LIMIT):
            index = from_index + offset
            item = self._queue.item_at(index)
            if item is None:
                break
            url = self._media_url(item)
            if url is None:
                continue
            tail.append({"queue_index": index, "url": url,
                         "media": self._item_ident(item),
                         "meta": self._item_meta(item)})
        return tail

    def _tail(self) -> list:
        """The list the tab may go on by itself from: after the track it
        holds, which a start that waits has not replaced yet."""
        at = self._queue.index_of(self._given) if self._start_waits() and self._given is not None else None
        return self._queue_tail(at or self._index)

    def _load_directive(self, index: int, item: QueueItem, *, play: bool,
                        position: float = 0.0) -> dict:
        return {
            "cmd": "load",
            "url": self._media_url(item),
            "play": play,
            "position": position,
            "queue_index": index,
            "media": self._item_ident(item),
            "epoch": self._epoch,
            "meta": self._item_meta(item),
            "queue": self._queue_tail(index),
        }

    def _load(self, index: int, item: QueueItem, *, play: bool, position: float = 0.0) -> dict:
        """The directive that gives the tab `item`, the slot `index`: whatever
        waited or played out before it is over."""
        with self._lock:
            self._epoch += 1            # with the rest: an event of the track before finds both (_hear)
            self._index = index
            self._void_locked("load")
            self._unplayable = self._waiting_on = self._pending_play_index = self._plays_out = None
            self._given, self._strange = item, False
            self._given_media = self._current_ident = self._item_ident(item)
            self._position, self._length = position, item.duration_seconds or 0.0
            self._holds_spot = False
            if play:
                self._state = "playing"
        directive = self._load_directive(index, item, play=play, position=position)
        self._emit_now()
        return directive

    def _unplayable_reason(self, first: int, skipped: int) -> str:
        """Why slots ``first`` .. ``first + skipped - 1`` had nothing this
        device could play. A file in an HQPlayer's own library
        (hqp_library.sync) is the one kind a queue can hold that no output
        but that HQPlayer opens; it stays in the queue across an output
        switch, so the stop must say so instead of looking like the end. A
        stream that failed says why, in the words its row has (app-shell.js
        streamLine)."""
        failed = self._queue.item_at(first).opener()
        if failed.get("kind") == "unplayable":
            return {"heard": "Heard in full — it streams once",
                    "not_here": "Its file is not here now"}.get(
                        failed.get("code"), f"Doesn't stream here — {failed['reason']}")
        held = sum(1 for i in range(skipped)
                   if (self._queue.item_at(first + i).opener() or {}).get("kind")
                   in ("hqp", "unplayable"))
        if held == skipped:
            return (f"{held} queued track(s) live in the HQPlayer's own library "
                    "— only that HQPlayer can play them. Pick it as the output, "
                    "or play the album again to stream it here.")
        return (f"None of the {skipped} queued item(s) can be played on this "
                f"device ({held} live in the HQPlayer's own library).")

    def _start_at(self, index: int, *, play: bool, position: float = 0.0, bare: bool = False) -> bool:
        """`bare`: a Play with no tab on the channel, of whatever the tab that
        comes back holds (play) — parked here for one that holds nothing."""
        out = None
        if not bare:
            with self._lock:
                self._void_locked("load")
            out = self._plays_out
            if (self._pending_play_index is None and self._given is not None
                    and self._state in ("playing", "paused")):
                out = Sounding(self._given, self._state, self._position, self._length)
        first = index
        held = (self._index, self._position) if self._holds_spot else None
        while True:
            item = self._queue.item_at(index)
            if item is None:
                # Running off the end having skipped everything is not the
                # end of the queue: say why (status extra.error).
                if index > first:
                    self._unplayable = self._unplayable_reason(first, index - first)
                    self._emit_now()
                return False
            why = self.gap(item)
            if why is not None:
                logger.warning("browser output: skipping unreachable slot %d (%s)", index, why)
                index += 1
                continue
            if self._media_url(item) is None:
                # Its stream is on its way (playback.substitute): stand
                # on the slot and say so; slot_ready starts it.
                with self._lock:
                    self._index = index
                    self._waiting_on = item
                    self._unplayable = self._current_ident = None
                    self._position = position if index == first else 0.0
                    self._length = item.duration_seconds or 0.0
                    self._holds_spot = held == (index, self._position)
                    self._pending_play_index = index if play else None
                    self._plays_out, self._start_id = (out, new_id()) if play else (None, 0)
                    self._state = "loading" if play else "stopped"
                logger.info("browser output: slot %d waits for its stream", index)
                if self._plays_out is not None:
                    # It plays out, and nothing of the tab's list follows it
                    self._push({"cmd": "waits", "id": self._start_id})
                self._emit_now()
                return True
            break
        if index != first:
            position = 0.0      # the second asked for was the first slot's
        # No renderer tab: don't pretend to play — park the intent (the
        # next tab to claim the output starts here) and report honestly.
        # A spot held stays held while the start waits on it. A tab whose
        # channel dropped plays out what it has
        with self._lock:
            parks = self._channel is None
            if parks:
                self._index = index
                self._unplayable = self._waiting_on = None
                self._current_ident = self._item_ident(item)
                self._position, self._length = position, item.duration_seconds or 0.0
                self._holds_spot = held == (index, position)
                self._pending_play_index = index if play else None
                self._plays_out, self._start_id = (out, new_id()) if play else (None, 0)
                self._state = "stopped"
        if not parks:
            logger.info("renderer directive: load slot %d play=%s", index, play)
            # A start parked before this one goes with its wait (_load): kept,
            # it began over what plays at the tab's next reconnect (attach_tab)
            self._push(self._load(index, item, play=play, position=position))
            return True
        if play:
            logger.info("play intent parked — no renderer tab yet (slot %d)", index)
        self._emit_now()
        return True

    def _go(self, index: int, position: float) -> None:
        """The start that waited goes, at `index` or past what does not open
        from there — or comes to nothing, and what stands is said."""
        bare = self._pending_play_index is not None and not self._start_waits()
        if not self._start_at(index, play=True, position=position, bare=bare):
            self._end_wait()
            self._emit_now()

    def _end_wait(self) -> None:
        """No start waits any more, and none began. What stands is the track
        that played out under it, in its slot — or, where nothing sounds, the
        slot it waited on, stopped: the play press starts it there. The tab
        lets go of a track that is over, or of the queue before: a Play in it
        went back to that one."""
        out, self._plays_out = self._plays_out, None
        self._pending_play_index, self._handover = None, False
        at = self._queue.index_of(out.item) if out is not None else None
        if at is None:
            self._push({"cmd": "stop"})
            self._given = self._given_media = None
            self._state = "stopped"
            return
        self._index, self._current_ident = at, self._item_ident(out.item)
        self._state, self._position, self._length = out.state, out.position, out.length
        self._waiting_on = None
        self._push({"cmd": "waits", "id": 0})

    def gap(self, item: QueueItem) -> Optional[str]:
        """Why this device does not hold the slot — what its start walks past
        (_start_at): no way in it opens (_media_url), a stream still on its
        way aside — or None."""
        src = item.opener()
        return None if src["kind"] in ("file", "proxy", "pending") else not_opened(src)

    # -- transport ---------------------------------------------------------------------

    def play_on(self) -> bool:
        """An output switch carries playing over to this output. The tab
        that chose it claims it a moment later — its channel opens once the
        switch has answered — so with no tab yet the start waits for that
        one, and no "no playback device" is said meanwhile: that error is a
        play press's with no tab (play)."""
        if self._channel is not None:
            return self.play()
        self._pending_play_index = self._index if self._index >= 1 else 1
        self._handover = True
        self._emit_now()
        return True

    def play(self) -> bool:
        self._handover = False
        if (self._state in ("playing", "paused") and self._channel is not None
                and self._waiting_on is None):
            # Resume / ensure-playing — never reload the current slot. A jump
            # is select()+play(): reloading here would restart the track and
            # bump the epoch a second time, orphaning in-flight tab events.
            self._push({"cmd": "play"})
            return True
        # Without a renderer this parks the intent (see _start_at) instead
        # of failing — the claiming tab will start right here, at the second
        # the slot holds (a spot carried over, a tab gone mid-track; a Stop
        # sets it back to 0). One that comes back still holding its track
        # goes on from its own second instead, or the Seek's said before
        # (attach_tab) — unless a start of another slot waits for it: this
        # Play is that one's
        bare = self._channel is None and not self._start_waits()
        if bare:
            self._say({"cmd": "play"})
        return self._start_at(self._index if self._index >= 1 else 1, play=True,
                              position=self._position, bare=bare)

    def pause(self) -> bool:
        waits, parked = self._start_waits(), self._pending_play_index is not None
        loading = self._state == "loading"
        self._say({"cmd": "pause"})
        if waits:
            # A start waiting — for a tab, or for its slot's stream — ends:
            # paused on the track that played out under it, or, with none, at
            # its own second, where the play press starts it
            self._end_wait()
        self._pending_play_index, self._handover = None, False
        if loading and self._state in ("loading", "stopped"):
            self._state = "paused"
        if self._state == "playing":
            # Optimistic: pausing an already-paused element fires no event,
            # so waiting for one can leave a stale "playing" forever. The
            # tab's own events correct us if reality disagrees.
            self._state = "paused"
            parked = True
        if parked:
            self._emit_now()
        return True

    def stop(self) -> bool:
        self._pending_play_index, self._handover = None, False
        self._holds_spot = False
        self._plays_out = self._given = self._given_media = None
        self._say({"cmd": "stop"})
        self._state = "stopped"
        self._position = 0.0
        self._emit_now()
        return True

    def next(self) -> Optional[bool]:
        if self.beside(self._queue.snapshot(), self._index, 1) is None:
            return None             # the queue's end: what plays plays on (B-464)
        return self._start_at(self._index + 1, play=True)

    def previous(self) -> bool:
        # A gap before it passed over (beside): the start walks forward past
        # one, and landed on the slot it stepped from (B-471); none before
        # it held, the head's own Previous — the slot it stands on again
        back = self.beside(self._queue.snapshot(), self._index, -1)
        return self._start_at(back if back is not None else max(1, self._index), play=True)

    def select(self, index: int, track_id: Optional[str] = None) -> bool:
        if self._queue.item_at(index) is None:
            return False
        return self._start_at(index, play=True)

    def seek(self, seconds: int) -> bool:
        # Under a start that waits for its stream it is that start's second,
        # not one of the track that plays out
        if self._pending_play_index is None or self._channel is None:
            self._say({"cmd": "seek", "position": int(seconds)})
        self._position = float(seconds)
        self._emit_now()   # reflect the new position without waiting for a timeupdate
        return True

    def set_volume(self, level: float) -> bool:
        self._volume = max(0.0, min(100.0, float(level)))
        self._say({"cmd": "volume", "level": self._volume})
        self._emit_now()
        return True

    def volume_up(self) -> bool:
        return self.set_volume(self._volume + 5.0)

    def volume_down(self) -> bool:
        return self.set_volume(self._volume - 5.0)

    # -- canonical-queue hooks -------------------------------------------------------------

    def queue_changed(self, kind: str, *, play: bool = False,
                      start: Optional[tuple] = None) -> None:
        if kind == "replace":
            if play and len(self._queue):
                if start is not None:
                    self._start_at(self._queue.index_of(start[0]), play=True,
                                   position=start[1])
                else:
                    self._start_at(1, play=True)
            else:
                self.stop()
            return
        # Re-locate the current slot by MEDIA IDENTITY, not by number —
        # removing/reordering a track before the playing one shifts every
        # index (the DLNA backend does the same by URL). Closest match wins
        # so a duplicate of the playing track elsewhere in the queue can't
        # drag the slot to the wrong copy.
        snapshot = self._queue.snapshot()
        if (self._current_ident is None and self._pending_play_index is not None
                and self._waiting_on is not None):
            # A start waiting on its slot's stream follows that slot — an
            # append, a removal before it, a new order — and still plays
            # when the stream lands; one whose slot left the queue goes on
            # from its place
            at = self._queue.index_of(self._waiting_on)
            if at is None:
                if snapshot:
                    self._go(min(self._index, len(snapshot)), 0.0)
                else:
                    self.stop()
                return
            if at != self._index:
                self._index = self._pending_play_index = at
                self._emit_now()
            if self._waiting_on.opener().get("kind") != "pending":
                # it landed as the edit went: the lane's word named its old slot
                self._go(at, self._position)
                return
            self._push({"cmd": "queue", "queue": self._tail()})
            return
        best = (self._nearest(self._current_ident, self._index)
                if self._current_ident is not None else None)
        if best is not None:
            if best != self._index:
                if self._pending_play_index == self._index:
                    self._pending_play_index = best      # a start parked for a tab moves too
                self._index = best
                self._emit_now()
            # Keep the renderer's local tail in step with mutations (its
            # entries carry the new numbering; the tab re-locates itself
            # by media identity too).
            self._push({"cmd": "queue", "queue": self._tail()})
            return
        # The playing item itself is gone from the queue.
        if self._state != "stopped":
            if snapshot:
                self._start_at(min(self._index, len(snapshot)),
                               play=self._state == "playing")
            else:
                self.stop()
            return
        self._push({"cmd": "queue", "queue": self._tail()})

    # -- status --------------------------------------------------------------------------

    def _emit_now(self) -> None:
        extra = {}
        if (self._channel is None and not self._handover
                and self._pending_play_index is not None
                and self._state not in ("playing", "paused")):
            # Said of a start alone: a tab whose channel dropped may play on
            extra["error"] = ("no playback device — open Sautium on the "
                              "device that should play and press play")
        elif self._unplayable:
            extra["error"] = self._unplayable
        if self._state == "stopped" and self._holds_spot and self._index >= 1:
            # its item: the manager reads its slot off the queue it reads the
            # status's version from (B-470)
            extra["resume"] = {"index": self._index, "position": self._position,
                               "item": self._queue.item_at(self._index)}
        self._emit(PlaybackStatus(
            state=self._state,
            position=self._position,
            length=self._length,
            queue_index=self._index if self._index >= 1 else 0,
            volume=self._volume,
            extra=extra,
            sounding=self._plays_out if self._start_waits() else None,
        ))
