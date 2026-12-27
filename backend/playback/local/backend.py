"""
LocalBackend — the built-in player output (PlayerBackend over Engine).

The canonical queue IS this backend's playlist: there is nothing to
mirror, so the queue_* hooks only nudge the engine to resynchronise its
bookkeeping (current-slot index by item identity, un-closing the ring
when items are appended past a finished tail). Status is fully
event-driven — the engine emits on every transition and once per second
while playing, from its own frame counters.

Audio decoded into the ring ahead of time is taken back when an edit puts
another track right after the playing one (Engine._take_back, since
2026-12-25): only what the card has begun to read plays on.
"""

import logging
from contextlib import nullcontext
from typing import Callable, ContextManager, Optional

from playback.base import Capabilities, PlayerBackend
from playback.local import devices
from playback.local.engine import Engine
from playback.queue import CanonicalQueue

logger = logging.getLogger(__name__)


class LocalBackend(PlayerBackend):
    id = "local"

    def __init__(self, emit, queue: CanonicalQueue,
                 device_id: Optional[str], exclusive: bool):
        super().__init__(emit)
        self._queue = queue
        self.label = devices.label(device_id)
        self._device_id = device_id
        self._engine = Engine(queue, self._emit, device_id, exclusive)
        self._exclusive = exclusive

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._engine.start()
        logger.info("local playback engine started (device=%s, exclusive=%s)",
                    self.label, self._exclusive)

    def shutdown(self) -> None:
        self._engine.shutdown()
        logger.info("local playback engine stopped")

    def capabilities(self) -> Capabilities:
        return Capabilities(volume=True, volume_kind="percent", seek=True,
                            gapless=True, exclusive_mode=True)

    def reachable(self, waiting: Callable[[], ContextManager] = nullcontext) -> bool:
        return devices.present(self._device_id)

    # -- transport ---------------------------------------------------------

    def resume_at(self, index: int, position: float = 0.0) -> None:
        item = self._queue.item_at(index)
        if item is None:
            return
        # Pre-play seed, in the engine's own order: its play command starts
        # the slot, at the second
        self._engine.post("seed", index=index, item=item, seconds=position)

    def slot_ready(self, index: int, item=None) -> None:
        self._engine.post("slot_ready", item=item)

    def play(self) -> bool:
        if len(self._queue) == 0:
            return False
        self._engine.post("play")
        return True

    def pause(self) -> bool:
        self._engine.post("pause")
        return True

    def stop(self) -> bool:
        self._engine.post("stop")
        return True

    def next(self) -> Optional[bool]:
        if self.beside(self._queue.snapshot(), self._engine_index(), 1) is None:
            return None             # the queue's end: what plays plays on (B-464)
        return self.select(self._engine_index() + 1) or None

    def previous(self) -> Optional[bool]:
        return self.select(max(1, self._engine_index() - 1)) or None    # none in an empty queue

    def select(self, index: int, track_id: Optional[str] = None) -> bool:
        item = self._queue.item_at(index)
        if item is None:
            return False
        self._engine.post("select", item=item)
        return True

    def seek(self, seconds: int) -> bool:
        self._engine.post("seek", seconds=float(seconds))
        return True

    def set_volume(self, level: float) -> bool:
        self._engine.post("volume", level=float(level))
        return True

    def volume_up(self) -> bool:
        return self.set_volume(min(100.0, self._engine.volume + 5.0))

    def volume_down(self) -> bool:
        return self.set_volume(max(0.0, self._engine.volume - 5.0))

    def start_slot(self) -> Optional[int]:
        opens = self._engine.opens
        return self._queue.index_of(opens) if opens is not None else None

    def _engine_index(self) -> int:
        # By its track: the engine's number is of the queue as its loop last
        # saw it, and the loop may be busy opening a file. Racy reads — good
        # enough for next/prev intent.
        return self._queue.index_of(self._engine._current) or self._engine._index or 0

    # -- canonical-queue hooks --------------------------------------------------
    # The pre-commit mirror hooks are pure accepts (nothing to mirror — the
    # engine renders the canonical queue). All engine nudges happen in
    # queue_changed, AFTER the canonical commit, so the engine never acts on
    # the pre-mutation queue.

    def queue_changed(self, kind: str, *, play: bool = False,
                      start: Optional[tuple] = None) -> None:
        if kind == "replace":
            item, second = start or (self._queue.item_at(1), 0.0)
            if play and item is not None:
                self._engine.post("select", item=item, seconds=second)
            else:
                self._engine.post("stop")
                self._engine.post("resync")     # Play starts this queue at its head
        else:
            self._engine.post("resync")
