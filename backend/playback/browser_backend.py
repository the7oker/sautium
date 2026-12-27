"""
Browser output ("this device"): the web-UI tab that selected it becomes
the renderer (HARDWARE-TIERS §2.6).

Fully event-driven in both directions. Down: transport directives ride a
per-tab SSE command channel (GET /api/player/browser/channel — opened by
the renderer tab; one a person picked displaces the one before, which receives
a `released` directive, and so does one that only comes back to an output
another tab holds). Up: the tab POSTs its <audio> element events
(playing/paused/ended/timeupdate/error — element callbacks, not polling)
to /api/player/browser/event, and those become the PlaybackStatus feed.

Media rides the SAME origin as the app (plain HTTP on the LAN) via short-lived signed URLs
(media_urls) — audio elements can't set HMAC headers, and an https page
can't fetch the plain-http LAN proxy (mixed content).

Tab lifetime: a closed tab drops its SSE stream, and so does a phone in a
pocket whose music goes on: the node cannot tell the two apart, and no timer
says a tab is gone. A few seconds after it was last heard — its channel down
and no event of it either — it is out of hearing: the output says `stopped` at
the last second heard and holds that spot (`resume`), as after an output
switch, and the listen is held with it (`away`: tracker.track_play_event). The
tab heard again goes on with both; a Play in another tab, or on another output,
takes them over; a start elsewhere or a Stop ends the listen where it was last
heard. The queue survives all the same.

The tab's own <audio> is the truth of what sounds: a Pause, a resume or a
Seek made in that tab happens there at the tap and is told here by its
event. A node restarted under a playing tab learns the rest as the channel
opens again: the tab says what it holds (attach_tab), and is handed what
other pages asked meanwhile (_say). A Play, a Pause or a Stop of theirs has a
number and is owed until the tab says it has come so far (`took`): its channel
brings it, and so does the answer to any event of a tab that has not, whose
channel may be dead with nobody knowing. The tab passes over a number it has
come to, so none takes hold twice, the second time over a newer word.

A start may wait — for its slot's stream, or for the tab's channel — while
the tab plays the track before it. The node holds both: what will start is
its slot, second and state (`loading`), what sounds now is `_plays_out`, and
the tab's events speak of that one alone (_hear). Nothing else follows it.

With nothing sounding, the tab waits for the stream itself: a slot whose
stream is still to come has an address too (`queued`, media_urls), whose
request the node holds until the stream lands (stream_of), and the tab's
element opens it as any other — by a start's directive, or by its own list as
the track before ends. So the music goes on by itself when the stream lands,
in a phone in a pocket too, whose channel hears no word of the landing; the
slot is `loading` until the tab says it plays (`_coming`), and an element whose
request brought nothing says so (`failed`): the answer starts it again, or the
next slot that opens.
"""

import asyncio
import logging
import threading
from typing import Callable, Optional

import media_urls

from playback.base import (Capabilities, PlaybackStatus, PlayerBackend, Sounding, new_id,
                           not_opened, stream_quality)
from playback.queue import CanonicalQueue, QueueItem

logger = logging.getLogger(__name__)

# How long after the last word of a tab whose channel is down it is out of
# hearing: a page loaded again is back sooner
_DISCONNECT_GRACE_S = 5.0

# What a tab's event says of its element. `loading`, `failed`: of one that waits
# at the address of a stream still to come, and of one whose wait brought nothing
_STANDS = {"playing": "playing", "timeupdate": "playing", "paused": "paused", "loading": "loading",
           "error": "stopped", "failed": "stopped"}

# What each word to the tab makes void of the words kept for it (_say). A
# start ("load") is of another slot, or of this one from a second of its own;
# one held paused ("held") leaves the Pause it is held by
_VOIDS = {"pause": {"pause", "play"}, "play": {"pause", "play"}, "seek": {"seek"},
          "volume": {"volume"}, "stop": {"pause", "play", "seek", "stop"},
          "load": {"pause", "play", "seek", "stop"}, "held": {"play", "seek", "stop"}}
# The words owed until the tab has come to their number, whether a channel is there or none
_NUMBERED = {"play", "pause", "stop"}


class BrowserBackend(PlayerBackend):
    id = "browser"
    label = "This device (browser)"

    def __init__(self, emit, queue: CanonicalQueue):
        super().__init__(emit)
        self._queue = queue
        self._lock = threading.Lock()
        # Two tabs that open their channels at once are taken one after the
        # other, each whole (attach_tab)
        self._attaching = threading.Lock()
        # The single active renderer tab: its id and its SSE feed
        # (asyncio.Queue + the loop it lives on, for thread-safe pushes).
        self._tab: Optional[str] = None
        self._channel: Optional[asyncio.Queue] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._grace_timer: Optional[threading.Timer] = None
        # No tab is heard over the spot the output holds: its own is out of
        # hearing (_grace_expired), or none has come yet (resume_at)
        self._away = False
        # ...and it played as it was last heard: what it says as it is heard
        # again is of music that went on (_heard_on)
        self._played_on = False

        self._index = 0                # 1-based canonical slot
        # That slot's item: an edit renumbers the queue, never its items
        self._current: Optional[QueueItem] = None
        # The track the tab holds — its item and the identity the tab names it
        # by — or None: a new queue takes its slot away and leaves it sounding
        # under the queue's own first start
        self._given: Optional[QueueItem] = None
        self._given_media: Optional[str] = None
        # The tab holds the address of its slot's stream and has not begun it
        self._coming = False
        # The output is this tab's by a person's word to this process — a pick
        # of the tab, a start made here; else the tab only came back first
        # after a restart, and one that sounds is the truer renderer
        self._settled = False
        # The requests held at such addresses (stream_of), each its loop and
        # the event that has it look again
        self._held_requests: set[tuple] = set()
        self._let_go = False
        self._unplayable: Optional[str] = None   # why the last start found nothing to play
        self._state = "stopped"
        self._position = 0.0
        self._length = 0.0
        self._volume = 100.0
        # That level is a word of this process's, or a tab's: a node just
        # restarted has none, and takes the tab's (attach_tab)
        self._volume_known = False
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
        # The person's words to the tab, in order: a Play, a Pause or a Stop
        # until the tab says it has come to its number (_over_locked), a Seek or
        # a volume said while no tab held the channel until one does (attach_tab)
        self._owed: list[dict] = []
        self._said = 0                  # the number of the last one said
        # ...and of the last one told in an answer: a page loaded before the
        # words had numbers says none, and has taken what it was answered
        self._told = 0
        # A play intent that arrived while NO renderer tab was attached
        # (e.g. the previous renderer closed): honored the moment a tab
        # claims the output, instead of silently playing into the void.
        self._pending_play_index: Optional[int] = None
        # The slot a start waits on here for its stream (playback.substitute),
        # over a track that sounds or for a tab: a queue edit meanwhile moves
        # the wait with it, by identity
        self._waiting_on: Optional[QueueItem] = None
        # What the tab sounds meanwhile: the track before that start
        self._plays_out: Optional[Sounding] = None
        # The start's id, which the tab is told: a Pause it made knowing of
        # that very start drops it, however late the node hears
        self._start_id = 0
        # That intent is an output switch's (play_on): the tab that chose
        # this output claims it a moment later — no "no playback device".
        self._handover = False
        # The slot and second an output switch carried over (resume_at), or a
        # tab out of hearing was last heard at (_grace_expired), are held
        # until something plays there, the person stops, or a start goes
        # elsewhere: stopped on them, the status says so (`resume`), as any
        # output holding a spot does — the listen goes on, and a switch away
        # carries the spot on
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
        with self._lock:
            self._let_go = True
            self._push_locked({"cmd": "released"})
        self._cancel_grace()
        self._look_again()
        logger.info("browser output detached")

    def capabilities(self) -> Capabilities:
        return Capabilities(volume=True, volume_kind="percent", seek=True,
                            gapless=False)

    def resume_at(self, index: int, position: float = 0.0) -> None:
        item = self._queue.item_at(index)
        if item is None:
            return
        self._index, self._current = index, item
        self._length = item.duration_seconds or 0.0
        # The tab that claims the output is primed there (attach_tab), and
        # the play press starts there
        self._position = position
        self._holds_spot, self._away, self._played_on = True, self._channel is None, False
        self._emit_now()

    def slot_ready(self, index: int, item=None) -> None:
        """The stream for a slot landed, or will not (playback.substitute): a
        play parked on that slot starts now; a tab whose element waits at its
        address is answered there. `item`, the slot's own item: where the wait
        stands now, whatever the index said. One further on is told in the
        tab's list, which fetches ahead what has landed."""
        if item is not None and item is self._waiting_on:
            index = self._queue.index_of(item) or index
        self._look_again()
        since = self._epoch
        if self._pending_play_index == index and self._index == index:
            self._go(index, self._position, since)
        elif self._index == index and self._state != "playing":
            self._emit_now()
        elif self._index < index < self._index + self._QUEUE_TAIL_LIMIT:
            self._push(self._list())

    # -- a stream still to come (called from the media route) ----------------

    async def stream_of(self, track_id: str) -> Optional[str]:
        """The address of what the queued track `track_id` plays, once its
        stream has landed: the request a tab's element made for it is held
        here until then, by the lane's word, every edit's and the person's
        (_look_again) — and past it under a Pause the tab has not been heard to
        have taken. None where none comes: it failed, its slot left the queue,
        a Stop, a start or another tab took the wait's place, or this output is
        let go of; the tab says it (`failed`) and hears what stands."""
        look = asyncio.Event()
        held = (asyncio.get_running_loop(), look)
        with self._lock:
            self._held_requests.add(held)
            tab, epoch = self._tab, self._epoch
        try:
            while not self._let_go:
                untaken = self._untaken()
                if (tab not in (None, self._tab) or epoch not in (0, self._epoch)
                        or "stop" in untaken):
                    return None
                # The queue's lock is held over a read of the database as files
                # come back (CanonicalQueue.reread)
                item = await asyncio.to_thread(self._queued, track_id)
                if item is None:
                    return None
                if self._to_come(item):
                    if self._start_waits():
                        return None
                elif not ("pause" in untaken and self._coming):
                    return await asyncio.to_thread(self._media_url, item)
                await look.wait()
                look.clear()
            return None
        finally:
            with self._lock:
                self._held_requests.discard(held)

    def _queued(self, track_id: str) -> Optional[QueueItem]:
        return self._queue.item_at(self._queue.slot_of(self._index, track_id))

    def _look_again(self) -> None:
        with self._lock:
            held = list(self._held_requests)
        for loop, look in held:
            loop.call_soon_threadsafe(look.set)

    # -- renderer-tab channel (called from the SSE endpoint) -----------------

    def attach_tab(self, tab: str, channel: asyncio.Queue,
                   loop: asyncio.AbstractEventLoop, holds: Optional[dict] = None, *,
                   claims: bool = False, volume: Optional[float] = None,
                   took: Optional[int] = None) -> None:
        """A tab opened the command channel. Takeover rule: the tab a person
        picked last holds the output (`claims`: this channel is that pick — a
        tap on This device, a Play where no tab held it), and the previous one
        is told to release its <audio>. A tab that only comes back — its
        channel dropped, the node restarted, its page loaded again — takes no
        output another tab was given since, whose channel may be down with its
        music on (a phone in a pocket): it is the one told so, or a paused tab's
        reconnect stopped the music a Play had started elsewhere meanwhile.
        After a restart nobody was given it: of the tabs that come back, one
        that sounds goes before one that does not.

        `holds`: what the tab says it holds as it opens the channel — an
        event of its own (_hear's arguments), whether the person paused it
        there (`said`) and the start it knows to wait (`waits`); None for a
        tab with no track, a page just loaded. A tab whose word stands goes on
        as it is, playing or paused: the node takes its slot and second from
        it — a node just restarted knew neither — and hands it the words said
        while no tab was here; one whose wait for a stream broke off
        (`failed`) is given its start again. Any other tab is primed with the
        node's slot, paused, or goes on with the start the tab before it
        waited in.

        `took`: the number of the last Play, Pause or Stop it has come to.

        `volume`: what the tab's element plays at. A node with no word of its
        own takes it; else the tab is told the node's — a page loaded again
        plays at full volume until it is.

        On a thread, never on the channel's own loop: a start that waited goes
        here, and an address asks the database for the stream's quality."""
        with self._attaching:
            self._attach(tab, channel, loop, holds, claims, volume, took)

    def _attach(self, tab: str, channel: asyncio.Queue, loop: asyncio.AbstractEventLoop,
                holds: Optional[dict], claims: bool, volume: Optional[float], took: Optional[int]) -> None:
        with self._lock:
            if self._let_go:            # another output was picked while this tab waited its turn
                loop.call_soon_threadsafe(channel.put_nowait, {"cmd": "released"})
                return
            if self._tab is not None and self._tab != tab:
                sounds = holds is not None and holds["event"] in ("timeupdate", "loading")
                if not claims and (self._settled or not sounds or self._state in ("playing", "loading")):
                    logger.info("browser renderer %s came back: %s holds the output", tab[:8], self._tab[:8])
                    loop.call_soon_threadsafe(channel.put_nowait, {"cmd": "released"})
                    return
                if not self._settled:
                    self._epoch = 0         # known from the other tab's word alone (_hear)
                self._push_locked({"cmd": "released"})
                logger.info("browser renderer takeover: %s → %s", self._tab, tab)
            self._settled = self._settled or claims
            back = self._tab == tab and self._state in ("playing", "loading")
            self._tab = tab
            self._channel = channel
            self._loop = loop
            self._seq = self._told = 0      # a page counts its events from its load
            if took is not None and took > self._said:
                self._said = took       # of the node before this one, whose clock was ahead: none of these
            else:
                self._over_locked(took)
            owed, self._owed = self._owed, []
        self._cancel_grace()
        self._look_again()
        words = [d["cmd"] for d in owed]
        logger.info("browser renderer attached: tab %s (holds: %s, pending play: %s, said meanwhile: %s)",
                    tab[:8], holds and holds["event"], self._pending_play_index, words)
        if volume is not None and "volume" not in words:
            if not self._volume_known:
                self._volume, self._volume_known = volume, True
                self._emit_now()
            elif round(volume) != round(self._volume):
                self._push({"cmd": "volume", "level": self._volume})
        parked, position = self._pending_play_index, self._position
        if "play" in words and holds is not None:
            # The start parked is a bare Play: the tab goes on from its own
            # second. Any other is newer than what the tab holds, which plays
            # out under it
            self._pending_play_index = self._waiting_on = None
            self._handover = False
        said, knows = (holds.pop("said", None), holds.pop("waits", None)) if holds else (None, None)
        stands = holds is not None and self._hear(**holds, opens=True)
        if stands and said == "pause" and knows and knows == self._start_id and self._start_waits():
            self._end_wait()            # paused there while the node was not heard, over this very start
            knows = None
        self._away = False
        if not stands:
            # Told on a channel that was dead already: a start (it holds a track of
            # before, or, once stopped, none), or a Play. A page loaded again has
            # come to no word, and is primed
            lost = back and said != "pause" and (holds["epoch"] != self._epoch if holds else bool(took))
            if parked is None and (lost or "play" in words or self._coming and self._state == "loading"):
                parked = self._index        # ...or the tab before this one waited for the stream itself
            self._given = self._given_media = self._plays_out = None
            self._coming = False
            if holds is not None:
                self._push({"cmd": "stop"})     # what it holds is of no list here: what follows is none of its epoch
        elif self._pending_play_index is None:
            # The queue's edits the tab missed; after a restart, the addresses
            # of this process, for those of the one before open nothing here
            self._push(self._list())
            if knows:
                self._push({"cmd": "waits", "id": 0})       # that start is over, or went with its node
            if holds["event"] == "failed" and not {"pause", "stop"} & set(words):
                sought = next((d["position"] for d in owed if d["cmd"] == "seek"), self._position)
                self._begin(self._index, sought, say=self._push)
                owed = [d for d in owed if d["cmd"] == "volume"]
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
        address = self._address(item) if item is not None else None
        if address is None or address.get("coming"):
            # Its stream is not here yet: nothing to prime the tab with, but
            # the list. The slot and its second stand, and the play press
            # starts them
            self._push(self._list())
            if item is None:
                return
            if self._state != "stopped" or self._position > 0:
                self._state, self._holds_spot = "stopped", True
                self._emit_now()
            return
        self._given, self._given_media = item, address["media"]
        self._push(self._load_directive(self._index, item, address, self._mark(), play=False,
                                        position=self._position))
        if self._state in ("playing", "loading") or (self._state == "stopped" and self._position > 0):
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
        None."""
        at = self._queue.item_at(number)
        if media is None or (at is not None and self._goes_by(at, media)):
            return number, at
        if media == self._given_media:
            return self._queue.index_of(self._given), self._given
        slot = self._nearest(media, number or 0)
        return slot, self._queue.item_at(slot)

    def _nearest(self, media: str, index: int) -> Optional[int]:
        """The slot nearest `index` that holds the track `media` names."""
        slots = [i for i, it in enumerate(self._queue.snapshot(), start=1)
                 if self._goes_by(it, media)]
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
        """The tab's SSE stream ended (closed tab / navigation, a phone's
        screen gone dark). After a short grace (reloads reconnect quickly) it
        is out of hearing (_grace_expired).
        Only the connection that holds the output lets it go: a tab that
        reconnects after a drop opens its new channel before the node learns
        the old socket is gone, and the old stream's end, minutes later, is
        no news about the new one."""
        with self._lock:
            if self._tab != tab or self._channel is not channel:
                return
            self._channel = None
            self._loop = None
        self._start_grace()

    def _start_grace(self) -> None:
        self._cancel_grace()
        timer = threading.Timer(_DISCONNECT_GRACE_S, self._grace_expired)
        timer.daemon = True
        self._grace_timer = timer
        timer.start()

    def _grace_expired(self) -> None:
        """Nothing heard of the tab since its channel went: it is closed, or
        plays on where the node does not hear it. What it held stands where it
        was last heard, stopped, until the next word of a tab or a person's."""
        with self._lock:
            if self._channel is not None or self._away:
                return   # reconnected in time
            out = self._plays_out
            if out is None and self._state == "stopped":
                return
            self._played_on = (self._state if out is None else out.state) == "playing"
            if out is not None:
                self._plays_out = out._replace(state="stopped")
            else:
                self._holds_spot = True
            self._state, self._away = "stopped", True
        self._emit_now()
        logger.info("browser renderer out of hearing — its spot is held (slot %d)", self._index)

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
        the music it was about does not go on past it. A channel can be dead
        with no word to the node: a Play, a Pause and a Stop are kept beside
        one, too, until the tab has come to their number."""
        with self._lock:
            cmd = directive["cmd"]
            self._void_locked(cmd)
            if cmd == "pause" and "stop" in self._untaken():
                return              # nothing is left to pause once the tab takes the Stop
            if cmd in _NUMBERED:
                self._said = max(new_id(), self._said + 1)
                directive = {**directive, "n": self._said}
            if cmd in _NUMBERED or self._channel is None:
                self._owed.append(directive)
            self._push_locked(directive)

    def _void_locked(self, cmd: str) -> None:
        self._owed = [d for d in self._owed if d["cmd"] not in _VOIDS[cmd]]

    def _untaken(self) -> list[str]:
        """The Play, Pause or Stop the tab has not come to: one at most, but
        for a Play over a Stop."""
        return [d["cmd"] for d in self._owed if d["cmd"] in _NUMBERED]

    def _over_locked(self, took: Optional[int]) -> bool:
        """The tab has come to the word numbered `took`: it and those before it
        are owed no more, and a bare Play parked for the channel (play) goes
        with its word. Whether any was."""
        took = self._told if took is None else took
        left = [d for d in self._owed if d.get("n", took + 1) > took]
        if len(left) == len(self._owed):
            return False
        bare = self._pending_play_index is not None and not self._start_waits()
        self._owed = left
        if bare and self._start_waits():
            self._pending_play_index = None
        return True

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
                        said: Optional[str] = None, took: Optional[int] = None) -> Optional[dict]:
        """Returns an optional payload for the POST response — the only
        downlink that provably works from a frozen background tab (its SSE
        channel is dead exactly when radio refills matter). `said`: the
        person's word in that tab the event is of (pause|play|seek) — newer
        than any kept for it, and a Pause drops a start that waits, as the
        route's does. `took`: the number of the last Play, Pause or Stop the
        tab has come to; one said since is told in this answer."""
        if tab != self._tab:
            # A displaced tab still flushing events — or, after a restart, the
            # tab that plays on: its channel opens again at this very answer
            # (auth.js `sautium:reached`) and says it all (attach_tab)
            logger.info("renderer event ignored (%s %s): %s",
                        "displaced tab" if self._tab else "not attached yet: tab", tab[:8], event)
            return None
        if self._channel is None:
            self._start_grace()     # heard, though its channel is down: a phone in a pocket
        with self._lock:
            over = self._over_locked(took)
            owed = bool(self._untaken())
            if said == "play":      # newer than all of them, whatever becomes of this event
                over = self._over_locked(self._said) or over
        if over:
            self._look_again()
        answer = self._heard(event, position, duration, queue_index, epoch, seq, media, said) or {}
        with self._lock:
            word = next((d for d in reversed(self._owed) if d["cmd"] in _NUMBERED), None)
            if "directive" not in answer:
                if word is not None:
                    self._told = word["n"]
                    answer["directive"] = word
                elif owed and said in ("pause", "play"):
                    answer["n"] = self._said        # a slow channel may bring what this press is newer than
        return answer or None

    def _heard(self, event: str, position: Optional[float], duration: Optional[float],
               queue_index: Optional[int], epoch: Optional[int], seq: Optional[int],
               media: Optional[str], said: Optional[str]) -> Optional[dict]:
        """What a tab's event says of its track, taken (_hear), and the answer
        that follows of it."""
        waits = self._start_waits()
        stands = self._hear(event, position, duration, queue_index, epoch, seq, media)
        untaken = self._untaken()
        if "play" in untaken and ("stop" in untaken or stands and event in ("error", "failed")):
            return self._begin(self._index, self._position)     # it holds nothing that a Play alone starts
        if not stands:
            if epoch == self._epoch:
                # An advance a later event overtook still wants its list
                return self._goes_on() if event == "advanced" and not untaken else None
            # It is of a track of before: the start since was told on a channel
            # that may not have reached it
            return self._standing(played=said == "play")
        if said in _VOIDS:
            with self._lock:
                self._void_locked(said)
                if said in ("pause", "play") and not waits:
                    self._pending_play_index = None     # a bare Play kept for the channel: answered, or withdrawn
            if said == "pause" and waits:
                self._end_wait()
        if event != "timeupdate":
            self._look_again()      # a Pause taken, a Play: a request held for them goes on
        if event in ("error", "failed"):
            logger.warning("browser renderer: %s on slot %s", event, queue_index)
        over = event in ("ended", "error", "failed") or (event == "advanced" and self._to_wait(media))
        if waits and over and self._start_waits():
            # What sounded is over: the start is the tab's to wait for now, at
            # the address this answer gives it — it reaches a phone in a pocket,
            # which may open no channel for long
            return self._begin(self._index, self._position, since=epoch)
        if event == "ended":
            self._holds_spot = False
            return self._begin(self._index + 1, since=epoch)
        if event == "failed" and "pause" not in untaken:
            return self._begin(self._index, self._position, since=epoch)
        if waits and event == "advanced" and self._channel is None:
            # ...and one that has landed goes at once
            item = self._queue.item_at(self._index)
            if item is not None and not self._to_come(item):
                return self._begin(self._index, self._position, since=epoch)
        self._emit_now()
        return self._goes_on() if event == "advanced" else None

    def _goes_past(self, event: str) -> bool:
        """Whether a tab's `event` is of before the word it has not come to:
        any is, of a Stop, and of a Pause one that says it goes on."""
        untaken = self._untaken()
        return "stop" in untaken or "pause" in untaken and (
            event == "advanced" or _STANDS.get(event) in ("playing", "loading"))

    def _goes_on(self) -> dict:
        """The answer to a tab that advanced by itself: a fresh list (new
        signed URLs + anything appended since the last load — radio refills
        land here one advance after they trigger), and whether anything of it
        may follow."""
        return {**self._list(), "waits": self._start_id if self._start_waits() else 0}

    def _standing(self, played: bool = False) -> Optional[dict]:
        """The answer to a tab that has not heard the load that stands: that
        load again, as a Pause or a Play since has left it — or the person's own
        Play in the tab (`played`; their Pause there the tab holds it by itself).
        One it has heard meanwhile it knows by its epoch."""
        with self._lock:
            index, item, position, mark = self._index, self._current, self._position, self._mark()
            play = played or self._state in ("playing", "loading") or "play" in self._untaken()
            stands = item is not None and self._given is item and (play or self._state == "paused")
        address = self._address(item) if stands else None
        if address is None:
            return None
        return {"directive": self._load_directive(index, item, address, mark, play=play, position=position)}

    def _start_waits(self) -> bool:
        """A start waits while the tab may play the track before it. Not a
        bare Play kept for the tab's channel: that one is of the tab's own
        track (play)."""
        return (self._pending_play_index is not None
                and all(d["cmd"] != "play" for d in self._owed))

    def _hear(self, event: str, position: Optional[float], duration: Optional[float],
              queue_index: Optional[int] = None, epoch: Optional[int] = None,
              seq: Optional[int] = None, media: Optional[str] = None, *, opens: bool = False) -> bool:
        """The tab's word on what it holds — its track's slot, second and
        state — taken over the node's own; while a start waits it is of the
        track that plays out, and moves nothing of the start. False for a word
        that says nothing any more: it raced a newer load directive, a later
        one of the tab's overtook it, its track has left the queue, or it is of
        before a Pause or a Stop the tab has not come to (_goes_past) — heard
        as playing, a stopped track was a second listen, a paused one played on
        every page. `opens`: said as its channel opens, which tells it that
        word next."""
        stands, on = self._take_word(event, position, duration, queue_index, epoch, seq, media, opens)
        if on is not None:
            self._emit_now(**on)
        return stands

    def _take_word(self, event: str, position: Optional[float], duration: Optional[float],
                   queue_index: Optional[int], epoch: Optional[int], seq: Optional[int],
                   media: Optional[str], opens: bool) -> tuple[bool, Optional[dict]]:
        """_hear's word taken; and, of a tab out of hearing till now that played
        on (_heard_on), what is to be said of it first (_emit_now)."""
        adopted, on = False, None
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
                adopted = True
            else:
                logger.info("renderer event ignored (stale epoch %s != %s): %s",
                            epoch, self._epoch, event)
                return False, None
        if event != "timeupdate":
            # The renderer is a black box on the other side of an SSE
            # channel: without this line a track that quietly refuses to
            # play is indistinguishable from one that played and was
            # skipped. timeupdate is excluded — it fires every second.
            logger.info("renderer event: %s at %.1fs (slot %s, state %s)",
                        event, position or 0.0, queue_index, self._state)
        slot, item = self._held(media, self._index if queue_index is None else int(queue_index))
        state = _STANDS.get(event)
        if event == "advanced":
            state = "loading" if self._to_wait(media) else "playing"
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return False, None        # a start went between (_load)
            if not opens and self._goes_past(event):
                return False, None
            # A Pause made in the tab is this word alone: a tick posted just
            # before it and landing after must not say "playing" for good
            if seq is not None:
                if seq < self._seq and state is not None:
                    return False, None
                self._seq = max(self._seq, seq)
            if self._start_waits():
                out = self._plays_out
                if out is not None and self._heard_on(event, position, item, out.item, out.position):
                    on = {"sounding": Sounding(item, "playing", float(position),
                                               float(duration or 0.0) or out.length)}
                self._away = False
                if item is None or state not in ("playing", "paused"):
                    self._plays_out = None          # over: its end, its error
                else:
                    # A tab that advanced by its own list before it heard that
                    # nothing follows is heard too: the start is still the next
                    self._given, self._given_media = item, media or self._item_ident(item)
                    self._plays_out = Sounding(
                        item, state, float(position or 0.0),
                        float(duration or 0.0) or item.duration_seconds or 0.0)
                return True, on
            if slot is None:
                logger.info("renderer event ignored (its track left the queue): %s", event)
                return False, None
            if slot != self._index:
                # The renderer advanced locally (mobile background path — see
                # _queue_tail). Within an epoch its slot is the truth; every
                # event carries it, so a lost `advanced` POST self-heals here.
                self._index = slot
                self._coming = self._to_wait(media)
                self._length = (item.duration_seconds or 0.0) if item else 0.0
                self._position = 0.0
                if not adopted:
                    self._owed = [d for d in self._owed if d["cmd"] != "seek"]   # of the track before
            if self._heard_on(event, position, item, self._current, self._position):
                on = {"state": "playing"}
            self._away = False
            self._given, self._given_media = item, media or (self._item_ident(item) if item else None)
            self._current = item
            self._waiting_on = None         # the tab holds this slot's track
            if state in ("playing", "loading"):
                self._coming = state == "loading"
            elif event == "failed":
                self._coming = False        # its request is over: a Play asks anew
            if position is not None:
                self._position = float(position)
            if duration:
                self._length = float(duration)
            if state == "playing":
                self._holds_spot = False        # it plays: a spot held is spent
            # A timeupdate is posted only while the element plays: as good a
            # word of it as `playing`
            self._state = state or self._state
        return True, on

    def _heard_on(self, event: str, position: Optional[float], item: Optional[QueueItem],
                  held: Optional[QueueItem], last: float) -> bool:
        """Whether a tab out of hearing till now played on, past `last` of the
        track it `held` then: its listen is told the second it came to before
        anything else is said — a Pause there or kept for the tab, its end, the
        start that waited. One paused when last heard played nothing, unless it
        says it came to the end."""
        return (self._away and item is not None and item is held and not self._coming
                and (self._played_on or event == "ended") and float(position or 0.0) > last)

    def _begin(self, index: int, position: float = 0.0, *, since: Optional[int] = None,
               say: Optional[Callable[[dict], None]] = None) -> Optional[dict]:
        """The start of `index`, or of the next slot that opens, for a tab
        whose element is over with what it held — told by `say`, else in the
        answer returned here to the event it posted, which reaches a tab whose
        channel is dead. `since`: the epoch of that event; a start that went
        meanwhile stands."""
        answer: list[dict] = []
        with self._lock:
            if since is None:
                since = self._epoch
            gone = since != self._epoch
            if not gone:
                halted = "pause" in self._untaken()
                self._void_locked("load")
                self._pending_play_index = self._waiting_on = self._plays_out = None
                self._given = self._given_media = None
                self._coming = False
                self._state, self._position = "stopped", 0.0
        if gone:
            return self._standing()
        # The end of the queue — or a Pause the tab never heard, which its end
        # has carried out: the play press starts the last track over, never at
        # its last second
        if halted or not self._start_at(index, play=True, position=position,
                                        say=say or answer.append, since=since):
            self._emit_now()
            return None
        return {"directive": answer[0]} if answer else None if say else self._standing()

    # -- directives ------------------------------------------------------------------

    @staticmethod
    def _to_come(item: QueueItem) -> bool:
        """The slot's stream is still on its way (playback.substitute)."""
        return item.opener().get("kind") == "pending"

    @classmethod
    def _media_url(cls, item: QueueItem, q: Optional[str] = None) -> Optional[str]:
        # What THIS output opens (QueueItem.play, playback.substitute): a rip
        # here, or the stream standing in for a copy held elsewhere. The
        # quality rides the signed URL: the media route transcodes to Opus
        # for the bandwidth tiers
        q = q or stream_quality()
        src = item.opener()
        if src["kind"] == "file":
            return media_urls.signed_media_url(
                "file", str(src.get("media_file_id", item.media_file_id)), q)
        if src["kind"] == "proxy":
            return media_urls.signed_media_url("preview", src["token"], q)
        return None

    @classmethod
    def _address(cls, item: QueueItem, q: Optional[str] = None) -> Optional[dict]:
        """What the tab opens the slot by and names it by: its media, or —
        `coming` — the address of a stream still on its way, whose request
        waits for it (stream_of). None for a slot this device does not open."""
        if cls._to_come(item):
            return {"url": media_urls.signed_media_url("queued", item.track_id),
                    "media": f"q{item.track_id}", "coming": True}
        url = cls._media_url(item, q)
        return None if url is None else {"url": url, "media": cls._item_ident(item)}

    @staticmethod
    def _item_meta(item: QueueItem) -> dict:
        return {
            "title": item.title,
            "artist": item.artist,
            "album": item.album,
            "media_file_id": item.media_file_id,
            "cover_id": item.cover_id,
            "cover_url": item.cover_url,
        }

    @staticmethod
    def _item_ident(item: QueueItem) -> Optional[str]:
        """Stable media identity for the renderer's blob cache — queue
        indexes shift on replace/reorder, so slot numbers alone would let a
        stale blob impersonate a different track. A stream's names its track
        too: its token is this process's own."""
        src = item.opener()
        if src.get("kind") == "file" and (src.get("media_file_id") or item.media_file_id):
            return f"f{src.get('media_file_id') or item.media_file_id}"
        if src.get("kind") == "proxy":
            return f"p{src.get('token')}.{item.track_id}"
        return None

    @staticmethod
    def _to_wait(media: Optional[str]) -> bool:
        """A tab that names its track so holds the address of a stream that
        was still to come (_address)."""
        return media is not None and media.startswith("q")

    @classmethod
    def _goes_by(cls, item: QueueItem, media: str) -> bool:
        """Whether the slot holds the track `media` names: that very file, or
        — of a stream — that track, whatever token it has here now."""
        track = media[1:] if cls._to_wait(media) else media.partition(".")[2]
        return media == cls._item_ident(item) or bool(track) and track == item.track_id

    # Mobile browsers freeze background tabs: the SSE channel is dead while
    # the screen is off, so track advancement must NOT round-trip through
    # the server. Every load ships the queue tail (signed URLs + metadata);
    # the tab advances locally inside its `ended` handler and notifies via
    # POST — the backend only resynchronizes. A slot whose stream is still to
    # come is in the tail by its address, and the tab waits there: left out, it
    # was walked past, or ended the music where the tail did. The limit keeps
    # the deepest tail entry comfortably inside the signed-URL TTL (40 tracks
    # ≈ 3 h vs 4 h), and every `advanced` refreshes the tail anyway.
    _QUEUE_TAIL_LIMIT = 40

    def _queue_tail(self, from_index: int) -> list:
        tail = []
        rows = self._queue.snapshot()[from_index - 1:][:self._QUEUE_TAIL_LIMIT] if from_index >= 1 else []
        q = stream_quality() if rows else None
        for index, item in enumerate(rows, start=from_index):
            address = self._address(item, q)
            if address is not None:
                tail.append({"queue_index": index, **address, "meta": self._item_meta(item)})
        return tail

    def _tail(self) -> list:
        """The list the tab may go on by itself from: after the track it
        holds, which a start that waits has not replaced yet."""
        at = self._queue.index_of(self._given) if self._start_waits() and self._given is not None else None
        return self._queue_tail(at or self._index)

    def _list(self) -> dict:
        """That list as the tab is told it: with the slot (`at`) of the track
        it holds (`holds`, as it names it), which an edit renumbers under it."""
        return {"cmd": "queue", "queue": self._tail(), "holds": self._given_media,
                "at": self._queue.index_of(self._given) if self._given is not None else None}

    def _mark(self) -> dict:
        """What a load is told apart by, read with what it is of: its epoch, and
        the number of the last word said by then, which it is newer than, or has
        in it."""
        return {"epoch": self._epoch, "n": self._said}

    def _load_directive(self, index: int, item: QueueItem, address: dict, mark: dict, *, play: bool,
                        position: float = 0.0) -> dict:
        return {
            "cmd": "load",
            **address,
            "play": play,
            "position": position,
            "queue_index": index,
            **mark,
            "meta": self._item_meta(item),
            "queue": self._queue_tail(index),
        }

    def _load(self, index: int, item: QueueItem, address: dict, *, play: bool, position: float = 0.0,
              since: Optional[int] = None) -> Optional[dict]:
        """The directive that gives the tab `item`, the slot `index`, at its
        `address`: whatever waited or played out before it is over. None for a
        start decided `since` an epoch that is over: another went between, and
        stands."""
        with self._lock:
            if since is not None and since != self._epoch:
                return None
            self._epoch += 1            # with the rest: an event of the track before finds both (_hear)
            self._coming = address.get("coming", False)
            # A spot held is spent once something plays
            self._holds_spot = self._holds_spot and self._coming and (self._index, self._position) == (index, position)
            self._index = index
            self._settled = True
            self._void_locked("load" if play else "held")
            mark = self._mark()
            self._unplayable = self._waiting_on = self._pending_play_index = self._plays_out = None
            self._given = self._current = item
            self._given_media = address["media"]
            self._position, self._length = position, item.duration_seconds or 0.0
            if play:
                self._state = "loading" if self._coming else "playing"
        self._look_again()              # as in _start_at
        directive = self._load_directive(index, item, address, mark, play=play, position=position)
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

    def _start_at(self, index: int, *, play: bool, position: float = 0.0, bare: bool = False,
                  say: Optional[Callable[[dict], None]] = None, since: Optional[int] = None) -> bool:
        """`bare`: a Play with no tab on the channel, of whatever the tab that
        comes back holds (play) — parked here for one that holds nothing.
        `say`: how the tab is told, where not on its channel (_begin). `since`:
        the epoch the start was decided in (_load)."""
        out = None
        if not bare:
            with self._lock:
                self._void_locked("load" if play else "held")
            out = self._plays_out
            if (self._pending_play_index is None and self._given is not None and not self._coming
                    and (self._state in ("playing", "paused") or self._away)):
                out = Sounding(self._given, self._state, self._position, self._length)
        first = index
        held = (self._index, self._position) if self._holds_spot else None
        while True:
            item = self._queue.item_at(index)
            if item is None:
                # Running off the end having skipped everything is not the
                # end of the queue: say why (status extra.error).
                if index > first:
                    why = self._unplayable_reason(first, index - first)
                    if since is None or since == self._epoch:
                        self._unplayable = why
                        self._emit_now()
                return False
            address = self._address(item)
            if address is not None:
                break
            logger.warning("browser output: skipping unreachable slot %d (%s)", index, self.gap(item))
            index += 1
        if index != first:
            position = 0.0      # the second asked for was the first slot's
        coming = address.get("coming", False)
        with self._lock:
            tab = say is not None or self._channel is not None
            waits = coming and not (play and tab and out is None)
            if waits or not tab:
                if since is not None and since != self._epoch:
                    return True
                self._index, self._current = index, item
                self._unplayable, self._waiting_on = None, item if waits else None
                self._position, self._length = position, item.duration_seconds or 0.0
                # A spot held stays held while the start waits on it
                self._holds_spot = held == (index, position)
                self._pending_play_index = index if play else None
                self._plays_out, self._start_id = (out, new_id()) if play else (None, 0)
                self._state = "loading" if waits and play else "stopped"
                self._settled = self._settled or play
        self._look_again()              # a request of the wait before is over
        if waits:
            # Its stream is on its way (playback.substitute), and something
            # sounds, or no tab is here to wait for it: stand on the slot and
            # say so; slot_ready starts it
            logger.info("browser output: slot %d waits for its stream", index)
            if self._plays_out is not None:
                # It plays out, and nothing of the tab's list follows it
                self._push({"cmd": "waits", "id": self._start_id})
            if play and not self._to_come(item):
                # It landed, or failed, as the start was made: the lane's word
                # of it met no wait
                self._go(index, position, self._epoch)
                return True
        elif tab:
            logger.info("renderer directive: load slot %d play=%s%s", index, play,
                        ", its stream to come" if coming else "")
            # A start parked before this one goes with its wait (_load): kept,
            # it began over what plays at the tab's next reconnect (attach_tab)
            directive = self._load(index, item, address, play=play, position=position, since=since)
            if directive is not None:
                (say or self._push)(directive)
            return True
        elif play:
            # No renderer tab: don't pretend to play — park the intent (the
            # next tab to claim the output starts here) and report honestly.
            # A tab whose channel dropped plays out what it has
            logger.info("play intent parked — no renderer tab yet (slot %d)", index)
        self._emit_now()
        return True

    def _go(self, index: int, position: float, since: Optional[int] = None) -> None:
        """The start that waited goes, at `index` or past what does not open
        from there — or comes to nothing, and what stands is said: a start
        made meanwhile, where there is one."""
        since = self._epoch if since is None else since
        start = self._start_id
        bare = self._pending_play_index is not None and not self._start_waits()
        if (not self._start_at(index, play=True, position=position, bare=bare, since=since)
                and (self._epoch, self._start_id) == (since, start)):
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
            self._coming = False
            self._state = "stopped"
            return
        self._index, self._current = at, out.item
        self._state, self._position, self._length = out.state, out.position, out.length
        self._holds_spot = self._away
        self._waiting_on = None
        self._push({"cmd": "waits", "id": 0})

    def gap(self, item: QueueItem) -> Optional[str]:
        """Why this device does not hold the slot — what its start walks past
        (_start_at): no way in it opens (_address), a stream still on its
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
        if (self._channel is not None and self._waiting_on is None
                and (self._state in ("playing", "paused") or self._coming and self._state == "loading")):
            # Resume / ensure-playing — never reload the current slot. A jump
            # is select()+play(): reloading here would restart the track and
            # bump the epoch a second time, orphaning in-flight tab events.
            self._say({"cmd": "play"})
            self._look_again()
            if self._coming and self._state == "paused":
                self._state = "loading"     # its element says so only as it plays
                self._emit_now()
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
            if self._state in ("playing", "paused"):
                # Said stopped until a tab takes it: at the tab's own spot
                self._played_on = self._state == "playing"
                self._holds_spot = self._away = True
        return self._start_at(self._index if self._index >= 1 else 1, play=True,
                              position=self._position, bare=bare)

    def pause(self) -> bool:
        waits, parked = self._start_waits(), self._pending_play_index is not None
        loading = self._state == "loading"
        # First, as in stop, and whatever the node takes the tab to do: one out
        # of hearing may play on
        self._say({"cmd": "pause"})
        if waits:
            # A start waiting — for a tab, or for its slot's stream — ends:
            # paused on the track that played out under it, or, with none, at
            # its own second, where the play press starts it
            self._end_wait()
        self._pending_play_index, self._handover = None, False
        if loading and self._state in ("loading", "stopped"):
            self._state = "paused"
            parked = True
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
        self._say({"cmd": "stop"})      # first: no event of a tab that plays on is heard past it
        self._pending_play_index, self._handover = None, False
        self._holds_spot = self._away = self._coming = False
        self._plays_out = self._given = self._given_media = None
        self._look_again()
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
        self._volume, self._volume_known = max(0.0, min(100.0, float(level))), True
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
        self._look_again()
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
        # Re-locate the current slot by ITS ITEM, not by number —
        # removing/reordering a track before the playing one shifts every
        # index — and not by its media: a stream's token is a process's own,
        # and a node restarted under the tab found the track it plays nowhere
        # in the queue, and started it over.
        snapshot = self._queue.snapshot()
        if self._pending_play_index is not None and self._waiting_on is not None:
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
            self._push(self._list())
            return
        at = self._queue.index_of(self._current) if self._current is not None else None
        if at is not None:
            if at != self._index:
                if self._pending_play_index == self._index:
                    self._pending_play_index = at        # a start parked for a tab moves too
                self._index = at
                self._emit_now()
            # Keep the renderer's local tail in step with mutations (its
            # entries carry the new numbering, and where the tab's own track
            # stands in it).
            self._push(self._list())
            return
        # The playing item itself is gone from the queue: a removal takes none
        # that plays (SlotPlays), but the tab may move on to the one it takes
        # between its look and its commit.
        if self._state != "stopped":
            if snapshot:
                self._start_at(min(self._index, len(snapshot)),
                               play=self._state in ("playing", "loading"))
            else:
                self.stop()
            return
        if self._current is not None:
            # Play starts what took its place, a spot gone with its track
            self._holds_spot = self._away = False
            self._index = min(self._index, len(snapshot))
            self._current = self._queue.item_at(self._index)
            self._position = 0.0
            self._length = (self._current.duration_seconds or 0.0) if self._current is not None else 0.0
            if self._pending_play_index is not None:
                self._pending_play_index = self._index or None
            self._emit_now()
        self._push(self._list())

    # -- status --------------------------------------------------------------------------

    def _emit_now(self, state: Optional[str] = None, sounding: Optional[Sounding] = None) -> None:
        state = state or self._state
        extra = {}
        if (self._channel is None and not self._handover
                and self._pending_play_index is not None
                and state not in ("playing", "paused")):
            # Said of a start alone: a tab whose channel dropped may play on
            extra["error"] = ("no playback device — open Sautium on the "
                              "device that should play and press play")
        elif self._unplayable:
            extra["error"] = self._unplayable
        if self._away:
            extra["away"] = True
        if state == "stopped" and self._holds_spot and self._index >= 1:
            # its item: the manager reads its slot off the queue it reads the
            # status's version from (B-470)
            extra["resume"] = {"index": self._index, "position": self._position,
                               "item": self._queue.item_at(self._index)}
        self._emit(PlaybackStatus(
            state=state,
            position=self._position,
            length=self._length,
            queue_index=self._index if self._index >= 1 else 0,
            volume=self._volume,
            extra=extra,
            sounding=sounding or (self._plays_out if self._start_waits() else None),
        ))
