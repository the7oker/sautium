"""The library's counted figures — Settings › Library's counts and coverage,
the Beyond your library screen's footprint, This machine's text-embedding rows
— counted again when what they count moved, never at a page's wake
(BG-ROWS-1, UI-READS-1).

A page reads them at every Library wake, and the Library wakes several times
a second during a scan or an analysis run; on the master's copy one count is
1.3 s (Library) and 2.8 s (Beyond your library) warm, 9 s cold (QUERY-AUDIT-1
§ 3.6). So the figures are state, and the library's own word that they moved
is the only thing that counts them again:

- CHANNELS, NOTIFYed by any process: a scan's end (every exit of the scan
  queue, an HQPlayer library's import that added files), files removed (the
  media_files and hqp_library_files delete triggers, a copy set aside, a
  track's id the canon rewrote), records an import landed (a pull, a push, a
  share file, the seed's files), a sync's end, a pass that minted artists,
  album credits set or changed (an owned artist's rule reads them), a listen
  written (the Last.fm row's population is the listened and owned artists),
  a CLI command's end (FIGURES_MOVED: its passes and lyrics); and each (re)connect of the listener, which sweeps what was said while
  nobody listened;
- moved(), called in this process where the moving write commits: the
  scan's import every 100 files and the scan queue's end, each batch of the
  analysis run's sonic and instrument passes and its end, the background
  pass's end, an artist's discography sync, the algorithmic canon letting
  go, each batch of an AI canon run, the canon after an MB dump's load, the
  albums' MusicBrainz genres derived again, album credits derived again, an
  HQPlayer library job's end, an artist page's Last.fm ask, lyrics fetched
  for a track, each batch of Beyond your library's removal, a preview's
  analysis, the owner's switch for re-analysing synced audio.

A word marks the screens' figures (`Counted`) moved and wakes the pages; a
page's read serves the figures counted last at once and starts the count
— only the process's first read, with none counted, waits for it — whose
end wakes the pages again, which read the new figures. Nothing is counted
for a screen nobody has open: on the master the background's passes and a
sync's imports say their word every few seconds while they drain, and a
count is seconds there. One count runs at a time; a word heard while it
runs is counted at the read its end wakes. The text half's coverage
(background_enrichment.recount, ~0.2 s) is counted at its own words — a
scan's end, files removed — while its loop runs (`subscribe`).
"""

import logging
import threading
from typing import Any, Callable, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# What another process wrote that the figures count, said where no NOTIFY of
# its tables says it: the CLI's passes and lyrics (cli.py, at a command's end)
FIGURES_MOVED = "sautium_figures_moved"
# What a scan under way has saved so far, said by the import with the save that
# makes it visible (scanner.import_metadata): at the first save, then each time
# the count of new files has doubled. An open screen reads its albums again at
# each word, so a library of 35 000 files costs it nine reads and not 350
FILES_ADDED = "sautium_files_added"
CHANNELS = ("sautium_scan_done", "sautium_files_removed", FILES_ADDED, "sautium_library", "sautium_sync_done",
            "sautium_enrich_done", "sautium_album_credits", "sautium_listens", FIGURES_MOVED)
# The library's own word that the owner's files changed: a scan's end (every
# exit of the scan queue — an import, a prune, a copy set aside as away — and
# an HQPlayer library's import that added files) and files removed (the
# media_files and hqp_library_files delete triggers, a copy set aside, a
# track's id the canon rewrote); with each (re)connect's sweep of what was
# said while nobody listened. What follows his files subscribes to it.
OWNED_CHANGED = ("sautium_scan_done", "sautium_files_removed")


def files_word(notify) -> bool:
    """A word of the files themselves: any but the canon's on their channel —
    "track <old> <new>", a track's uuid rewritten
    (canon.identity._update_track_uuid), which the queue and the counts
    follow but which changes no file of his. A background pass folding
    phantom tracklists says it at each commit."""
    return not notify.payload.startswith("track ")


class Counted:
    """One screen's figures: `count()` run again after moved(), at the next
    read(). read() returns the figures counted last — waiting only while
    none were ever counted — and starts a count when they moved since; the
    count's end wakes the pages (notify_library_subscribers). A count that
    fails keeps the figures it would have replaced, says so, and is made
    again at the next read; with none to keep, the read raises."""

    def __init__(self, name: str, count: Callable[[], Any]) -> None:
        self.name = name
        self._count = count
        self._cond = threading.Condition()
        self._value: Any = None
        self._moved = True          # nothing counted yet
        self._counting = False
        self._failed: Optional[BaseException] = None

    def moved(self) -> None:
        with self._cond:
            self._moved = True

    def read(self) -> Any:
        with self._cond:
            if self._moved and not self._counting:
                self._moved, self._counting = False, True
                threading.Thread(target=self._run, daemon=True, name=f"count-{self.name}").start()
            while self._value is None and self._counting:
                self._cond.wait()
            if self._value is None:
                raise RuntimeError(f"the {self.name} figures were not counted") from self._failed
            return self._value

    def _run(self) -> None:
        """One count. A word heard meanwhile is counted by the read the
        count's end wakes — only while a page that shows the figures is
        open to make it."""
        try:
            value = self._count()
        except Exception as e:
            logger.error(f"Counting the {self.name} figures failed: {e}", exc_info=True)
            with self._cond:
                self._failed = e
                self._moved = True      # made again at the next read
                self._counting = False
                self._cond.notify_all()
            return
        with self._cond:
            self._value, self._failed = value, None
            self._counting = False
            self._cond.notify_all()
        from routers.settings import notify_library_subscribers
        notify_library_subscribers()


_counted: List[Counted] = []
_subscribers: List[Tuple[Callable[[], None], frozenset, Optional[Callable[[Any], bool]]]] = []
_lock = threading.Lock()


def counted(name: str, count: Callable[[], Any]) -> Counted:
    """A screen's figures, marked moved by every word of the library's."""
    c = Counted(name, count)
    with _lock:
        _counted.append(c)
    return c


def moved() -> None:
    """The word: the screens' figures are counted again at their next read,
    and the pages are woken to make it — moved first, so no page reads the
    word's figures as unmoved. A process with no figures has no pages to
    wake: the CLI says its word to the node's at its command's end
    (FIGURES_MOVED)."""
    with _lock:
        counts = list(_counted)
    if not counts:
        return
    for c in counts:
        c.moved()
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def subscribe(fn: Callable[[], None], channels: Iterable[str],
              picks: Optional[Callable[[Any], bool]] = None) -> None:
    """`fn` counts when the listener hears one of `channels` (of CHANNELS)
    and at its connect's sweep, on the listener's thread, after the pages'
    wake; with `picks`, only a notification of theirs it picks (files_word).
    A failure of `fn` is its own to log: one that reached the
    listener would end the channel for every screen (db_pool.Listener).
    A function is subscribed once: the loop's start and a launcher's
    attach of the models both say they arrived (background_enrichment)."""
    with _lock:
        if not any(f == fn for f, _, _ in _subscribers):        # a bound method is a new object at each read
            _subscribers.append((fn, frozenset(channels), picks))


def unsubscribe(fn: Callable[[], None]) -> None:
    with _lock:
        _subscribers[:] = [s for s in _subscribers if s[0] != fn]


def _heard(notifies: Optional[list] = None) -> None:
    """A word heard: moved() — every channel's page wake is its, the sync's
    and an import's included, so nothing wakes a page ahead of it — then the
    subscribers."""
    moved()
    with _lock:
        fns = [fn for fn, channels, picks in _subscribers
               if notifies is None or any(n.channel in channels and (picks is None or picks(n))
                                          for n in notifies)]
    for fn in fns:
        fn()


_listener = None


def start() -> None:
    global _listener
    if _listener is not None:
        return
    from db_pool import Listener
    _listener = Listener("library-counts", CHANNELS, on_notify=_heard, on_connect=_heard)
    _listener.start()


def stop() -> None:
    global _listener
    listener, _listener = _listener, None
    if listener is not None:
        listener.stop()
