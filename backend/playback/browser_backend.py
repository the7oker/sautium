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
"""

import asyncio
import logging
import threading
from typing import Optional

import media_urls

from playback.base import Capabilities, PlaybackStatus, PlayerBackend, not_opened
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
            self._pending_play_index = None
            self._start_at(index, play=True, position=self._position)
        elif self._index == index and self._state != "playing":
            self._emit_now()

    # -- renderer-tab channel (called from the SSE endpoint) -----------------

    def attach_tab(self, tab: str, channel: asyncio.Queue,
                   loop: asyncio.AbstractEventLoop, holds: Optional[dict] = None) -> None:
        """A tab opened the command channel. Takeover rule: the newest tab
        wins; the previous one is told to release its <audio>.

        `holds`: what the tab says it holds as it opens the channel — an
        event of its own (_hear's arguments) and its track's identity
        (`media`); None for a tab with no track, a page just loaded. A tab
        whose word stands goes on as it is, playing or paused: the node takes
        its slot and second from it — a node just restarted knew neither —
        and hands it the words said while no tab was here. Any other tab is
        primed with the node's slot, paused."""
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
        said = [d["cmd"] for d in owed]
        logger.info("browser renderer attached: tab %s (holds: %s, pending play: %s, said meanwhile: %s)",
                    tab[:8], holds and holds["event"], self._pending_play_index, said)
        parked, position = self._pending_play_index, self._position
        restarted = self._epoch == 0
        # A parked start is newer than what the tab holds — but a bare Play
        # ("play" among the words): the tab goes on from its own second
        if (holds is not None and (parked is None or "play" in said)
                and self._hear(**self._at_its_slot(**holds))):
            self._pending_play_index, self._handover = None, False
            if not restarted:
                # The queue's edits the tab missed. A node just restarted has
                # no better list than the tab's own, whose streams it holds
                self._push({"cmd": "queue", "queue": self._queue_tail(self._index)})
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
            self._start_at(parked, play=True, position=position)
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

    def _at_its_slot(self, *, media: Optional[str] = None, queue_index: Optional[int] = None,
                     **said) -> dict:
        """What a tab says it holds, at the slot that holds its track now: the
        queue may have been edited while the tab was away, under the number it
        knew. A stream has another identity after a restart — there the number
        stands."""
        if media is not None and queue_index is not None:
            queue_index = self._nearest(media, queue_index) or queue_index
        return {**said, "queue_index": queue_index}

    def _nearest(self, ident: str, index: int) -> Optional[int]:
        """The slot nearest `index` that holds the media `ident`."""
        slots = [i for i, it in enumerate(self._queue.snapshot(), start=1)
                 if self._item_ident(it) == ident]
        return min(slots, key=lambda i: abs(i - index), default=None)

    def _hand_over(self, owed: list[dict]) -> None:
        """The words said while no tab held the channel, to the tab that holds
        it now — as if said now."""
        for d in owed:
            self._push(d)
            if d["cmd"] == "pause" and self._state == "playing":
                self._state = "paused"
            elif d["cmd"] == "stop":
                self._state, self._position = "stopped", 0.0
            elif d["cmd"] == "seek":
                self._position = float(d["position"])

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
                        seq: Optional[int] = None) -> Optional[dict]:
        """Returns an optional payload for the POST response — the only
        downlink that provably works from a frozen background tab (its SSE
        channel is dead exactly when radio refills matter)."""
        if tab != self._tab:
            # A displaced tab still flushing events — or, after a restart, the
            # tab that plays on: its channel opens again at this very answer
            # (auth.js `sautium:reached`) and says it all (attach_tab)
            logger.info("renderer event ignored (%s %s): %s",
                        "displaced tab" if self._tab else "not attached yet: tab", tab[:8], event)
            return None
        if self._channel is None and self._pending_play_index is not None:
            logger.info("renderer event ignored (a start waits for the tab's channel): %s", event)
            return None
        if not self._hear(event, position, duration, queue_index, epoch, seq):
            return None
        if event == "ended":
            return self._advance()
        if event == "error":
            logger.warning("browser renderer error on slot %d", self._index)
        self._emit_now()
        if event == "advanced":
            # Fresh tail (new signed URLs + anything appended since the last
            # load — radio refills land here one advance after they trigger).
            return {"queue": self._queue_tail(self._index)}
        return None

    def _hear(self, event: str, position: Optional[float], duration: Optional[float],
              queue_index: Optional[int] = None, epoch: Optional[int] = None,
              seq: Optional[int] = None) -> bool:
        """The tab's word on what it holds — its slot, second and state —
        taken over the node's own. False for a word that says nothing any
        more: it raced a newer load directive, or a later one of the tab's
        overtook it."""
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
        moved = queue_index is not None and int(queue_index) != self._index
        item = self._queue.item_at(int(queue_index)) if moved else None
        with self._lock:
            # A Pause made in the tab is this word alone: a tick posted just
            # before it and landing after must not say "playing" for good
            if seq is not None:
                if seq < self._seq and event in _STANDS:
                    return False
                self._seq = max(self._seq, seq)
            if moved:
                # The renderer advanced locally (mobile background path — see
                # _queue_tail). Within an epoch its slot is the truth; every
                # event carries it, so a lost `advanced` POST self-heals here.
                self._index = int(queue_index)
                self._current_ident = self._item_ident(item) if item else None
                self._length = (item.duration_seconds or 0.0) if item else 0.0
                self._position = 0.0
            if position is not None:
                self._position = float(position)
            if duration:
                self._length = float(duration)
            if event in ("advanced", "playing", "timeupdate"):
                self._holds_spot = False        # it plays: a spot held is spent
            # A timeupdate is posted only while the element plays: as good a
            # word of it as `playing`
            self._state = "playing" if event == "advanced" else _STANDS.get(event, self._state)
        return True

    def _advance(self) -> Optional[dict]:
        """Tab-driven advance past its local tail. The load directive rides
        the POST response, not the SSE push — `ended` means the tab's list
        ran dry, and if it is frozen in the background the response is the
        only way to hand it the next track."""
        nxt_index = self._index + 1
        item = self._queue.item_at(nxt_index)
        self._holds_spot = False
        if item is None:
            # The end of the queue: the play press starts the last track
            # over, never at its last second
            self._state = "stopped"
            self._position = 0.0
            self._emit_now()
            return None
        self._index = nxt_index
        self._current_ident = self._item_ident(item)
        self._position = 0.0
        self._length = item.duration_seconds or 0.0
        self._epoch += 1
        directive = self._load_directive(nxt_index, item, play=True)
        self._state = "playing"
        self._emit_now()
        return {"directive": directive}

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

    def _unplayable_reason(self, first: int, skipped: int) -> str:
        """Why slots ``first`` .. ``first + skipped - 1`` had nothing this
        device could play. A file in an HQPlayer's own library
        (hqp_library.sync) is the one kind a queue can hold that no output
        but that HQPlayer opens; it stays in the queue across an output
        switch, so the stop must say so instead of looking like the end."""
        held = sum(1 for i in range(skipped)
                   if (self._queue.item_at(first + i).opener() or {}).get("kind")
                   in ("hqp", "unplayable"))
        if held == skipped:
            return (f"{held} queued track(s) live in the HQPlayer's own library "
                    "— only that HQPlayer can play them. Pick it as the output, "
                    "or play the album again to stream it here.")
        return (f"None of the {skipped} queued item(s) can be played on this "
                f"device ({held} live in the HQPlayer's own library).")

    def _start_at(self, index: int, *, play: bool, position: float = 0.0) -> bool:
        with self._lock:
            self._void_locked("load")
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
                self._unplayable = None
                self._index = index
                self._waiting_on = item
                self._current_ident = None
                self._position = position if index == first else 0.0
                self._length = item.duration_seconds or 0.0
                self._pending_play_index = index if play else None
                self._holds_spot = held == (self._index, self._position)
                self._state = "loading" if play else "stopped"
                logger.info("browser output: slot %d waits for its stream", index)
                self._emit_now()
                return True
            break
        if index != first:
            position = 0.0      # the second asked for was the first slot's
        self._unplayable = None
        # A start parked before this one goes with its wait: kept, it began
        # over what plays at the tab's next reconnect (attach_tab)
        self._waiting_on = self._pending_play_index = None
        self._index = index
        self._current_ident = self._item_ident(item)
        self._position = position
        self._length = item.duration_seconds or 0.0
        if self._channel is None:
            # No renderer tab: don't pretend to play — park the intent (the
            # next tab to claim the output starts here) and report honestly.
            # A spot held stays held while the start waits on it.
            self._holds_spot = held == (self._index, self._position)
            if play:
                logger.info("play intent parked — no renderer tab yet (slot %d)", index)
                self._pending_play_index = index
            self._state = "stopped"
            self._emit_now()
            return True
        self._epoch += 1
        self._holds_spot = False
        logger.info("renderer directive: load slot %d play=%s", index, play)
        self._push(self._load_directive(index, item, play=play, position=position))
        if play:
            self._state = "playing"
        self._emit_now()
        return True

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
        if self._state in ("playing", "paused") and self._channel is not None:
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
        # (attach_tab) — unless a Stop is owed it, which lets that track go
        with self._lock:
            sought = [d for d in self._owed if d["cmd"] == "seek"]
            goes_on = self._channel is None and all(d["cmd"] != "stop" for d in self._owed)
        started = self._start_at(self._index if self._index >= 1 else 1, play=True,
                                 position=self._position)
        if started and goes_on:
            for d in (*sought, {"cmd": "play"}):
                self._say(d)
        return started

    def pause(self) -> bool:
        self._say({"cmd": "pause"})
        if self._pending_play_index is not None:
            # A start waiting — for a tab, or for its slot's stream — ends:
            # paused at its second, the play press starts it there
            self._pending_play_index, self._handover = None, False
            if self._state == "loading":
                self._state = "paused"
                self._emit_now()
        if self._state == "playing":
            # Optimistic: pausing an already-paused element fires no event,
            # so waiting for one can leave a stale "playing" forever. The
            # tab's own events correct us if reality disagrees.
            self._state = "paused"
            self._emit_now()
        return True

    def stop(self) -> bool:
        self._pending_play_index, self._handover = None, False
        self._holds_spot = False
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
            at = self._queue.index_of(self._waiting_on) if self._waiting_on is not None else None
            if at is None:
                self._pending_play_index = None
                if snapshot:
                    self._start_at(min(self._index, len(snapshot)), play=True)
                else:
                    self.stop()
                return
            if at != self._index:
                self._index = self._pending_play_index = at
                self._emit_now()
            if self._waiting_on.opener().get("kind") != "pending":
                # it landed as the edit went: the lane's word named its old slot
                self._pending_play_index = None
                self._start_at(at, play=True, position=self._position)
                return
            self._push({"cmd": "queue", "queue": self._queue_tail(self._index)})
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
            self._push({"cmd": "queue", "queue": self._queue_tail(self._index)})
            return
        # The playing item itself is gone from the queue.
        if self._state != "stopped":
            if snapshot:
                self._start_at(min(self._index, len(snapshot)),
                               play=self._state == "playing")
            else:
                self.stop()
            return
        self._push({"cmd": "queue", "queue": self._queue_tail(self._index)})

    # -- status --------------------------------------------------------------------------

    def _emit_now(self) -> None:
        extra = {}
        if (self._channel is None and not self._handover
                and self._pending_play_index is not None):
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
        ))
