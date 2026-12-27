"""
PlayerBackend contract (HARDWARE-TIERS §2.6).

A backend owns one playback output (HQPlayer / local device / DLNA /
browser): transport commands, `capabilities()`, and STATUS ACQUISITION —
each backend pushes `PlaybackStatus` events into the manager via the
`emit` callback it was constructed with (every tick names its backend —
the manager hears the active one only). No active backend ⇒ no status
loop at all.

The canonical queue lives in the manager (`playback.queue`). Backends
whose player holds its own playlist (HQPlayer) mirror canonical-queue
mutations through the `queue_*` hooks; backends that render straight
from the canonical queue (local engine, browser) keep the no-op
defaults.
"""

import logging
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, ContextManager, NamedTuple, Optional

import psycopg2

if TYPE_CHECKING:
    from playback.queue import QueueItem

logger = logging.getLogger(__name__)

_id_lock = threading.Lock()
_last_id = 0
_stream_quality = "lossless"        # as this process last read it (stream_quality)

# Why an output that opens files and streams alone (the browser, a renderer)
# holds no slot whose way in is a copy only an HQPlayer opens: one in an
# HQPlayer's own library, a file outside the library it was playing
HQP_HELD = "held in an HQPlayer's library"
HQP_ONLY = "only an HQPlayer opens it"


def not_opened(src: dict) -> str:
    """Why such an output does not hold a slot whose way in `src` is neither
    a file, a stream nor a stream still on its way: the lane's verdict
    (`unplayable`), else a copy only an HQPlayer opens (B-471)."""
    if src["kind"] == "unplayable":
        return src["reason"]
    return HQP_HELD if src["kind"] == "hqp" else HQP_ONLY


class WalkedPast:
    """The tracks in a row an output could not play and went on past: one
    rule for every output that does, and what the page is told of them, once
    (`event`: its id and its words, on the status as `skipped`; None of
    none). An album left playing survives an odd file; an output none of them
    play on is not led through the whole queue."""
    LIMIT = 5

    def __init__(self):
        self._items: "list[QueueItem]" = []
        self.event: Optional[dict] = None

    def add(self, item: "QueueItem") -> bool:
        """`item` did not play: whether to stop there."""
        self._items.append(item)
        self.event = {"id": new_id(), "text": self._words()}
        return len(self._items) >= self.LIMIT

    def _words(self) -> str:
        if len(self._items) >= self.LIMIT:
            return "too many unplayable tracks"
        if len(self._items) > 1:
            return f"{len(self._items)} tracks don't play here — skipped"
        return f"“{self._items[0].title}” doesn't play here — skipped"


def new_id() -> int:
    """An id for what an output says of itself once — a play attempt
    (playback.hqp_diagnostics), an event another controller caused or a sound
    card that went (`output_event`), tracks walked past (`skipped`): the
    clock's milliseconds, never the same twice in a process, a later one
    larger. A page tells an event by it, whichever output said it."""
    global _last_id
    with _id_lock:
        _last_id = max(_last_id + 1, int(time.time() * 1000))
        return _last_id


def stream_quality() -> str:
    """The quality the owner chose for what a renderer or a tab is handed
    (output.stream_quality), read as each track is: a change of his is heard
    from the next one. Where the database does not answer, as last read: the
    track goes out, and the music waits for no setting."""
    global _stream_quality
    from routers.settings import _read
    try:
        _stream_quality = _read("output.stream_quality") or "lossless"
    except psycopg2.Error as e:
        logger.warning("the stream quality was not read, %s as last read: %s", _stream_quality, e)
    return _stream_quality


class Sounding(NamedTuple):
    """What an output sounds while its status names a start that waits."""
    item: "QueueItem"
    state: str                          # playing|paused, or stopped once out of hearing
    position: float
    length: float


@dataclass
class PlaybackStatus:
    """One status tick from the active backend. `extra` carries
    backend-specific display fields (HQP: artist/album/song/genre from its
    own metadata, process_speed) that the manager folds into the SSE
    payload; backends without authoritative metadata leave it empty and
    the queue item supplies the fields."""
    state: str                          # stopped|paused|playing|stopping|loading|unknown|disconnected
    position: float = 0.0
    length: float = 0.0
    queue_index: Optional[int] = None   # 1-based slot in the canonical queue
    volume: Optional[float] = None
    extra: dict = field(default_factory=dict)
    # The queue item a backend identified as playing (HQPlayer names the
    # entry it reads): the manager takes it as it is and reads its slot off
    # it — a mutation may have committed between the backend's look and the
    # manager's, and an index looked up again would name another item.
    item: Optional["QueueItem"] = None
    # A slot the queue let go that plays out (`item`, at no slot — on HQPlayer
    # and on a renderer): it stands behind this many of the queue's slots,
    # where a "play next" goes, and what Next and its own end go to follows
    # (queue.place_behind); its listen goes on all the same.
    out_after: Optional[int] = None
    # A start waits for its stream (`loading`, the slot that will start) while
    # the track before it plays out: that track, as it sounds now — the
    # listen, its scrobble and the one-listen ledger are of it, the page is
    # of the start.
    sounding: Optional[Sounding] = None


class Spot(NamedTuple):
    """Where an output stands in the queue — its slot, the second in it,
    and whether it plays (PlaybackManager.spot): what the output attached
    after it resumes at (PlayerBackend.resume_at)."""
    slot: int
    position: float
    playing: bool


@dataclass
class Capabilities:
    volume: bool = False
    volume_kind: str = "percent"        # "db" | "percent"
    seek: bool = False
    gapless: bool = False
    exclusive_mode: bool = False


class OutputRefused(RuntimeError):
    """The output refused a step of what it was asked, in its own words —
    its answer, never a fault of the node's."""


class SlotPlays(RuntimeError):
    """A removal named the queue's slot that plays, is paused or is being
    started: refused, on every output alike (PlaybackManager.remove; the
    owner's rule of 2026-12-27) — nothing sent, the queue as it was."""

    def __init__(self):
        super().__init__("This track is playing. Next skips it.")


@dataclass
class ReorderPlan:
    """A validated /reorder request, precomputed by the endpoint: the
    seamless path drops/keeps around the playing slot without touching it;
    the rebuild path clears and reloads (audible ~300 ms gap). Its lists
    are the queue's items themselves — a slot by identity, never by track
    id (a track queued twice is two slots; a re-bind may clear an id)."""
    seamless: bool
    status_idx: int                     # current playing slot (1-based)
    new_status_idx: int                 # where that slot lands in the new order
    old_before: list
    new_before: list
    old_after: list
    new_after: list
    order: list                         # the queue's items in the new order
    position: int = 0                   # rebuild: the second it resumes at
    resume: bool = False                # rebuild: play on (it was playing), else the play press resumes
    # The queue's items, in order, it was planned on: applied to no other
    # order — a re-read of a slot's way in moves no slot
    items: Optional[list] = None
    # The output it was planned on — its position and `resume` are that
    # output's: applied on no other
    output: Optional["PlayerBackend"] = None


class PlayerBackend(ABC):
    id: str = ""
    label: str = ""
    # Holds a person's play intents while a queue mutation hands it its
    # playlist, and finds a tap's track among what it is handed (HQPlayer):
    # the jump route hands it the row's index as the sheet sent it then
    holds_words: bool = False

    def __init__(self, emit: Callable[["PlayerBackend", PlaybackStatus], None]):
        # Every tick names the backend it came from: the manager listens to
        # the ACTIVE backend only, so one being detached — its stop during
        # an output switch, a poll or GENA tick landing after unsubscribe —
        # cannot write over the output that replaced it.
        self._emit = lambda s: emit(self, s)

    # -- lifecycle -------------------------------------------------------
    @abstractmethod
    def start(self) -> None:
        """Begin status acquisition (poller / engine / event subscription)."""

    @abstractmethod
    def shutdown(self) -> None:
        """Stop status acquisition and release the output."""

    def resume_at(self, index: int, position: float = 0.0) -> None:
        """Seed the current queue slot right after attach, WITHOUT starting
        playback — an output switch keeps the queue AND the position in it:
        the play press on the new output continues from the track that was
        active on the old one, not from slot 1, and from `position` seconds
        into it where the output can start there."""

    def healthy(self) -> bool:
        """Is the attached device still believed reachable? Backends whose
        devices come and go (a dozing DLNA DAP) override this; the manager's
        play-intent gate re-attaches an unhealthy output before starting a
        session. Default True — HQPlayer's poller and the browser channel
        self-heal on their own."""
        return True

    def reachable(self, waiting: Callable[[], ContextManager] = nullcontext) -> bool:
        """Fast, synchronous liveness probe at play-intent time. Overridden
        by outputs that can be physically off (DLNA renderers) so a powered-
        off device fails in ~2s with a clear message instead of stacked
        command/attach timeouts. `waiting`: what the probe holds while it
        waits on the device after it was found elsewhere — the manager's
        "connecting". Default True — no cheap probe, trust it."""
        return True

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    # -- transport (False = command rejected) ------------------------------
    @abstractmethod
    def play(self) -> bool: ...

    def play_on(self) -> bool:
        """The play press that carries playing over an output switch
        (routers.settings.put_output_prefs). Default: a play press."""
        return self.play()

    @abstractmethod
    def pause(self) -> bool: ...

    @abstractmethod
    def stop(self) -> bool: ...

    def release(self) -> Optional[str]:
        """The output is switched away from — a person's switch to another
        output: stop what it plays. Returns what the person is told when the
        stop is left for later — HQPlayer, building a setting or answering
        nothing, stops once it answers; the switch does not wait for it. A
        backend that believes its device off the network sends no stop: it
        would fail exactly as the last command did and burn the command
        timeout on a ghost (the switch away from a vanished phone renderer
        waited out its whole Stop + unsubscribe budget)."""
        if not self.healthy():
            logger.info("%s believed off the network — switched away without a stop", self.id)
            return None
        self.stop()
        return None

    def refusal(self) -> str:
        """Why the last command this thread sent was not taken, in the
        device's own words when it gave any — what the assistant quotes."""
        return ""

    def refused_attempt(self) -> Optional[int]:
        """The play attempt whose step that refused command was, when the
        output's own diagnosis of the attempt says the same refusal to every
        tab: the tab that asked says it once, as either comes first. None
        when no attempt watched it."""
        return None

    def pressing(self) -> Optional[dict]:
        """While a play intent goes on behind its answer — HQPlayer taking
        the queue again, or a queue mutation it is held for — the track it
        will start ({"index", "track_id", "position"}), or {} when it will
        start none; None otherwise. Default: none — every other output starts
        before it answers."""
        return None

    def start_slot(self) -> Optional[int]:
        """The queue's slot a start on its way goes to — asked for, and not
        read playing yet: the status may still name the one before it. What
        is queued next goes behind it, and a radio keeps it. None with no
        such start. Default: none — an output whose status names a start as
        it begins."""
        return None

    def live_start(self) -> Optional[int]:
        """start_slot, while that start still runs: what no removal takes.
        None once it came to nothing or a Stop came after it, though the
        output may be making it still. Default: start_slot — an output that
        names none then."""
        return self.start_slot()

    @abstractmethod
    def next(self) -> Optional[bool]:
        """True once said, False refused (refusal), None at the queue's end
        (beside): nothing sent, nothing refused, what plays plays on (B-464).
        Previous likewise, where an output's own does nothing at the head."""

    @abstractmethod
    def previous(self) -> Optional[bool]: ...

    @abstractmethod
    def select(self, index: int, track_id: Optional[str] = None) -> bool:
        """Play queue slot `index` (1-based): load it and start it in ONE
        step. Every backend owns that atomically — a caller-side play()
        after select() raced the DLNA load and resumed the previous track
        while the new one buffered. `index` holds the track the person saw
        (the jump route finds it, CanonicalQueue.slot_of); `track_id` is
        that track — an output that holds play intents while a queue
        mutation is in flight (mutation) plays it wherever the mutation puts
        it."""

    def seek(self, seconds: int) -> bool:
        return False

    def set_volume(self, level: float) -> bool:
        return False

    def volume_up(self) -> bool:
        return False

    def volume_down(self) -> bool:
        return False

    # -- canonical-queue mirror hooks --------------------------------------
    # Two-step protocol. The queue_* hooks run BEFORE the canonical queue
    # mutates (mirror-first): the return value is how much the backend
    # actually applied (HQPlayer can short-add on a dropped control socket —
    # the manager commits only that prefix). `queue_changed` runs AFTER the
    # canonical commit — backends that render the canonical queue directly
    # (local engine) act here, when the queue is already in its new shape.
    # Both run under the queue lock; `queue_start` runs once it is let go:
    # a start the mirror left (HQPlayer may build it for minutes).

    def queue_changed(self, kind: str, *, play: bool = False,
                      start: Optional[tuple] = None) -> None:
        """Post-commit notification: kind ∈ replace|append|insert_next|
        remove|reorder|clear. A replace that plays starts at `start` — (an
        item of the new queue, its second) — or at the first slot from 0
        (None). Default: nothing to do (HQPlayer acted in the mirror
        hooks)."""

    def queue_start(self) -> Optional[str]:
        """After a mutation, outside the queue lock: the start its mirror
        left on this thread — a replace that plays, a rebuild that plays on —
        and the play intents held meanwhile, carried out whether the queue
        committed or not (mutation). Returns what of them could not go, in
        words — said with the refusal of a mutation that did not commit —
        or None. Default: nothing (a renderer starts in queue_changed)."""
        return None

    @contextmanager
    def mutation(self):
        """A queue mutation this output follows — a replace, a reorder, a
        re-bind, a radio start — on this thread, until the queue commits it
        or gives it up: a play intent made while the output takes it is the
        output's to hold and carry out once the queue lock is let go, on the
        queue as it then stands (queue_start). Default: nothing to hold."""
        yield

    def slot_ready(self, index: int, item=None) -> None:
        """A slot this output could not open when it was reached now can —
        a stream substitute landed on it — or never will: it was found
        unplayable here (playback.substitute). Default: nothing; an output
        that parked a play there starts it, or walks past it."""

    def stream_arriving(self, item) -> None:
        """The fetch lane is about to make a stream (or an owned file's
        preparation) the way in of `item`, which was pending until now. An
        output that holds the queue only as it was handed it marks one it
        does not hold before any reader can count it (HQPlayer). Default:
        nothing."""

    def stream_landed(self, token: str, reshaped: bool) -> None:
        """The bytes of the media proxy's stream `token` landed — `reshaped`:
        in another size or type than the proxy told its consumers before.
        Default: nothing; an output that parks a start on a stream's bytes,
        or holds its entry with its length (HQPlayer), acts on it."""

    def stream_failed(self, token: str) -> None:
        """The media proxy's fetch of the stream `token` ended with no audio.
        Default: nothing; an output that parked a start on its bytes lets it
        go."""

    def gap(self, item) -> Optional[str]:
        """Why this output does not hold the queue's slot `item` — it stays
        in the queue, named with this — or None: the very slots the output's
        own start walks past, so its step, the status's `at_end` and the
        queue's rows hold one judgement (B-471). Default: every slot is
        held; HQPlayer's playlist leaves out what it cannot open, the browser
        and a renderer what they cannot be handed (not_opened)."""
        return None

    def beside(self, items: list, slot: int, by: int) -> Optional[int]:
        """The slot of `items` (the queue) that Next (`by` 1) or Previous (-1)
        goes to from `slot`: the nearest one this output holds or will hold,
        a gap passed over — or None at that end of the queue, where the step
        stays and nothing is sent (B-464). One judgement: every output's own
        step and the status the page draws its Next by (`at_end`)."""
        s = slot + by
        while 1 <= s <= len(items):
            if self.gap(items[s - 1]) is None:
                return s
            s += by
        return None

    # The three take what the output took of `items` into the queue — all of
    # them here and on HQPlayer, which has a gap for what it did not open;
    # nothing when HQPlayer refused them whole (mirror-first). A play next
    # also names the slot it went behind — HQPlayer's, read as the insert
    # goes, when it moved on past the anchor — and the queue puts the tracks
    # there too.

    def queue_replace(self, items: list, *, play: bool, start: Optional[tuple] = None) -> list:
        """`start`: where a replace that plays starts — (an item of `items`,
        its second) — None for the first slot at 0; an output that starts
        after the commit reads it in queue_changed."""
        return list(items)

    def queue_append(self, items: list) -> list:
        return list(items)

    def queue_insert_next(self, items: list, anchor_index: Optional[int]) -> tuple:
        return list(items), anchor_index

    def lose_mirror(self, why: str) -> None:
        """Background work could not hand the output what the queue took (a
        filler whose wait gave up). Default: nothing — only HQPlayer keeps a
        mirror of the queue."""

    def queue_remove(self, index: int) -> bool:
        return True

    def queue_reorder(self, plan: ReorderPlan) -> dict:
        return {"removed": 0, "added": 0, "interrupted": False}

    def queue_clear_after_current(self, archive: Callable[[], None], at: Optional[int]) -> tuple:
        """Radio start: everything around the playing slot goes — `at`, as
        the last status names it. `archive` (the session rotation, handed to
        the writer) runs first. Returns whether it went and the slot that
        stays: `at`, or the one the output is at by then (start_slot)."""
        archive()
        return True, at
