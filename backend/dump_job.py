"""One background job per dump family — the MusicBrainz subset
(``mb_dump_load``) and the ListenBrainz statistics (``lb_dump_load``) — with
the in-memory progress the Library payload shows and the SSE wake that
animates it. Two instances of one class, because the state machine, the
phase-to-text mapping, the disk gate, the auto-update check and the delete
guard are family-agnostic; only the loader module, the settings prefix and
the post-load hook differ.

Jobs run ONE AT A TIME on a single worker thread: the wizard can tick both
downloads, and two bulk loads on one volume (index builds fighting for
maintenance memory) is the failure mode, not a feature.
The second job waits in the queue and the Library block says "Queued…".

The automatic update runs at night (DUMP-NIGHT-1, B-205): one window for
both families, a start hour and a length in the person's time zone
(``Window``), and one thread (``NightlyCheck``) that sleeps to the window's
start — the time the person chose is the event — asks each family's mirror
once, and queues what is newer. A queued job begins only inside its window;
one running at the window's end goes on. Every job gives way to the music
and to the quiet hours at its item boundaries (``Music``, LISTEN-YIELD-1's
switch, QUIET-PI-1's second reason), so on a node that keeps them a job begins
only outside them; where the person never set the window it opens at their
end (``NightlyCheck.window``).

A person's Cancel (``DumpJob.cancel``) makes the cut the node's end would:
the loader is left at the next boundary it asks its hold at, or its session is
ended in the server as the node's stop ends one, and what the cut leaves is put
right at once by what the next start would do it with (``mend``). It is their
word on the family until they press Download or Update: neither the night's
check nor a start takes the download up again.

Settings access and the wake are injected (``read``/``write``/``notify``)
because this module is imported by routers/settings, which owns them.
"""

import importlib
import logging
import queue
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

import dump_common
from desktop.node_backup import BACKUP_WAIT
from desktop.p2p.load_meter import Window

logger = logging.getLogger("dump_job")

# The window's settings, one for both families (routers/settings._DEFAULTS:
# four hours from 03:00 — from the quiet hours' end on a node that keeps them
# —, the zone the person's browser named when they last set it — none yet:
# the machine's own)
WINDOW_START = "dumps.window_start"
WINDOW_HOURS = "dumps.window_hours"
WINDOW_ZONE = "dumps.window_zone"
# Where the person never set the window and the node keeps no quiet hours
WINDOW_DEFAULT_START = 3
# The longest a window is (routers/settings.DumpWindow): what failed less than
# this before one's end failed in it, or just before
_ONE_NIGHT_S = 12 * 3600.0


class DumpBusy(RuntimeError):
    """A job of this family is already queued or running."""


class StillCancelling(RuntimeError):
    """A download asked for while the last one's Cancel is being done."""

    def __init__(self):
        super().__init__("The last one is still being cancelled. Try again in a moment.")


class InsufficientDisk(RuntimeError):
    """The loader's disk budget refused the job before anything was fetched."""


# What the row says while a mirror does not answer (DumpJob._offline)
OFFLINE_WAIT = "Waiting for the network · resumes when the server answers"
# The network is there (network_answers): the job that waits for its mirror
# asks it again now. Kept until the next wait, for it may come as a try is out
_word = threading.Event()


def network_answers() -> None:
    """A word that the internet answers (seed_import.internet_answers)."""
    _word.set()


# Which disk is short: the archive and the database may lie on two (dump_common.disk_budget)
_ON_ITS_DISK = {"archive": "where it is downloaded", "database": "where the database is kept"}


# Whose the room is that a load is not given (dump_common.disk_budget)
_KEPT_FOR = {"models": "the AI models", "musicbrainz": "the music catalogue",
             "listenbrainz": "the listening statistics"}


def _short_of_disk(budget: Dict[str, Any]) -> str:
    whose = budget.get("kept_for")
    return (f"Not enough room {_ON_ITS_DISK.get(budget.get('where'), 'on the disk')}: this needs about "
            f"{budget['required_gb']} GB, and {budget['free_gb']} GB are free"
            + (f" once {' and '.join(_KEPT_FOR[w] for w in whose)} "
               f"{'has its' if whose == ['musicbrainz'] else 'have their'} room" if whose else "") + ".")


# The jobs queued and the one that runs, in the order they do
_line: List["DumpJob"] = []
# One job at a time asks for its room and stands in the line: of two asked for
# together the later counts the earlier
_asks = threading.Lock()
_queue: "queue.Queue" = queue.Queue()
_worker_lock = threading.Lock()
_worker: Optional[threading.Thread] = None


def _drain() -> None:
    while True:
        job, force, load = _queue.get()
        try:
            if job.begins(load):            # else a Cancel took it out of the line
                try:
                    job.run(force)
                finally:
                    _line.remove(job)
        finally:
            _queue.task_done()


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_drain, name="dump-jobs", daemon=True)
            _worker.start()


class _Load:
    """One job from the queue to its end. A Cancel is of the one in hand, so
    none that comes late reaches the next."""

    def __init__(self):
        self.begun = False                  # the worker has it
        self.cancelled = False
        self.over = False                   # it ends well, whatever is asked (Hold.finishing)
        self.end: Optional[Callable[[], None]] = None   # Hold.ended_by's, under `ending`
        self.ending = threading.Lock()


class Music(dump_common.Hold):
    """A job's hold on the music and the quiet hours: HQPlayer playing here,
    or the hours beginning (load_meter.listening, `quiet`), holds the load at
    its next item boundary, and the job's row says so. A person's Cancel ends
    the load there, and a wait there too."""

    def __init__(self, job: "DumpJob"):
        self._job = job

    def due(self) -> bool:
        from desktop.p2p import load_meter
        self.cancelled()
        return load_meter.listening.holds(quiet=True)

    def __call__(self) -> bool:
        from desktop.p2p import load_meter
        self.cancelled()
        waited = load_meter.listening.hold(stop=lambda: self._job.in_hand.cancelled, on_wait=self._job._paused,
                                           on_line=self._job._said, quiet=True)
        self.cancelled()
        return waited

    def cancelled(self) -> None:
        if self._job.in_hand.cancelled:
            raise dump_common.Cancelled()

    def finishing(self) -> None:
        with self._job.lock:
            self.cancelled()
            self._job.in_hand.over = True
        self._job._notify()                 # the row's button goes

    @contextmanager
    def ended_by(self, end: Callable[[], None]):
        load = self._job.in_hand
        with load.ending:
            load.end = end
        try:
            self.cancelled()                # taken before `end` was there to be called
            yield
            self.before_commit()            # ended, perhaps, behind the block's last word
        except Exception as e:
            if load.cancelled and not isinstance(e, dump_common.Cancelled):
                raise dump_common.Cancelled() from e
            raise
        finally:
            with load.ending:               # `end` is not called for what comes after the block
                load.end = None

    def before_commit(self) -> None:
        load = self._job.in_hand
        with load.ending:
            in_block, load.end = load.end is not None, None
        if in_block:
            self.cancelled()

    def offline(self, seconds: float) -> bool:
        return self._job._offline(seconds)


class DumpJob:
    """The loader module must expose ``download_and_load(progress_cb, force, hold)``,
    ``latest_version()``, ``loaded_version()``, ``stats()``, ``disk_budget(*ahead)``,
    ``to_write()``, ``cut_bytes(stats)``, ``cut_short()``, ``cut_on_disk()``, ``to_mend()``, ``mend(progress_cb)``,
    ``delete_kept()``, ``delete_dump()`` and ``SIZES`` (desktop/dump_sizes.py) — the contract both
    loaders implement."""

    _IDLE_PHASES: FrozenSet[str] = frozenset({"done", "", "queued", "error"})
    _TABLE_PHASES: FrozenSet[str] = frozenset({"loading", "indexing", "analyzing"})
    # What a job that ended with nothing to say leaves in `state`
    _ENDED = {"running": False, "phase": "", "progress": "", "pct": None, "waiting": False,
              "finishes_cut": False, "cancelling": False}

    def __init__(self, family: str, loader_module: str, settings_prefix: str, *,
                 read: Callable[[str], Any], write: Callable[[str, Any], None],
                 notify: Callable[[], None],
                 post_load: Optional[Callable[["DumpJob", Dict], None]] = None,
                 passive_phases: FrozenSet[str] = frozenset()):
        self.family = family
        self.prefix = settings_prefix
        self._loader_name = loader_module
        self._read, self._write, self._notify = read, write, notify
        self._post_load = post_load
        self._passive = frozenset(passive_phases)
        # The end of the night's window the job in hand begins before (start);
        # none: a person asked for it. Under `lock`
        self._until: Optional[float] = None
        # The job in hand is the start's (finish_cut), which downloads
        # nothing, and nobody has asked for the family since. Under `lock`
        self._from_disk = False
        # The job in hand loads what stands whole on the disk (_on_disk): a
        # load to stop, before its first table too. Under `lock`
        self._whole_on_disk = False
        self.state: Dict[str, Any] = {"running": False, "phase": "", "progress": "",
                                      "pct": None, "error": None, "waiting": False,
                                      "finishes_cut": False, "cancelling": False}
        self.lock = threading.Lock()
        # A person's wish for a download, stored until the job begins one
        # (_wished): a node that restarts before that asks for it again
        # (finish_cut). `_begun`: the job in hand has
        self._wish_key = f"{settings_prefix}.dump_wished"
        self._begun = True
        # The opposite wish: a person cancelled the last one (cancel)
        self._stop_key = f"{settings_prefix}.dump_stopped"
        self._wish_lock = threading.RLock()
        self.in_hand = _Load()
        self.music = Music(self)
        self._resume_text = ""

    @property
    def loader(self):
        return importlib.import_module(self._loader_name)

    # ── state ────────────────────────────────────────────────────────────────

    def load_active(self) -> bool:
        """True while the job is in a DATA-MUTATING phase (downloading /
        loading / indexing), so scan, background enrichment and AI canon
        defer — otherwise they read a half-built table. False while queued,
        done, failed, and in the family's passive phases (the MB job's own
        post-load canon runs in 'canonicalizing' and must not block itself)."""
        with self.lock:
            return (bool(self.state["running"])
                    and self.state["phase"] not in self._IDLE_PHASES | self._passive)

    def set_phase(self, phase: str, progress: str, pct: Optional[int] = None) -> None:
        with self.lock:
            self.state.update(phase=phase, progress=progress, pct=pct)
        self._notify()

    def progress(self, update: Dict) -> None:
        """Loader callback → human progress line + numeric pct (None =
        indeterminate) for the bar + SSE wake."""
        if "backup_first" in update:
            self._paused(update["backup_first"])
            if update["backup_first"]:
                self._said(BACKUP_WAIT)
            return
        phase = update.get("phase")
        if phase in ("downloading", "loading") and not self._begun:
            self._wished(False)
        pct = None
        text = None
        table = update.get("table")
        suffix = f" ({table})" if table else ""
        if phase == "checking":
            text = "Checking for updates…"
        elif phase == "downloading":
            pct = update.get("pct")
            text = (f"Downloading… {pct or 0}% "
                    f"({update.get('downloaded_mb', 0)}/{update.get('total_mb', 0)} MB)")
        elif phase == "verifying":
            pct = update.get("pct")
            text = "Verifying the download…" if pct is None else f"Verifying the download… {pct}%"
        elif phase == "loading":
            pct = update.get("pct", 0)
            text = f"Loading database… {pct}%{suffix}"
        elif phase == "indexing":
            pct = update.get("pct", 0)
            text = f"Building indexes… {pct}%{suffix}"
        elif phase == "analyzing":
            pct = update.get("pct")
            text = "Analyzing…" if pct is None else f"Analyzing… {pct}%"
        elif phase == "done":
            pct = 100
            text = "Up to date"
        with self.lock:
            if phase:
                self.state["phase"] = phase
            if text is not None:
                self.state["progress"] = text
            self.state["pct"] = pct
        self._notify()

    # ── lifecycle ────────────────────────────────────────────────────────────

    def auto_update(self) -> bool:
        return bool(self._read(f"{self.prefix}.auto_update"))

    def start(self, force: bool = False, until: Optional[float] = None) -> None:
        """Queue the job. Refuses synchronously — the assistant must not report
        "started" — when the disk budget says no or there is no database to
        ask (in the state too, for every page that shows the row), or when a
        job of this family is already queued/running: that first, for the room
        the running one takes is no shortage. A person's wish is stored till
        the download begins, by whichever job. Not on the disk's word where a
        load that failed left something to mend — tables without their
        indexes, gigabytes of working ones: the job does that first (`run`),
        which needs little of the disk, and asks before it loads. ``until``:
        the end of the night's window a nightly check queued it in — it begins
        only before then (a person's Update has none, and lifts that of the
        night's job it finds waiting). A job of the start's not come to its
        load becomes the one asked for here, and downloads what that takes.
        One being cancelled is not the one asked for, nor can another begin
        before it has ended."""
        with self._wish_lock:                       # before a Cancel or after it, never amid one
            self._refuse_night_if_stopped(until)
            with self.lock:
                if self.state["cancelling"]:
                    raise StillCancelling()
                running, taken = self.state["running"], self._from_disk and not force
                if until is None:
                    self._until = None
                if taken:
                    # One that finishes what is on the disk does it at any hour
                    self._from_disk, self._until = False, None if self._whole_on_disk else until
                wished = until is None and running and not self._from_disk
            if wished:
                self._wished(True)
        if taken:
            return self._notify()
        if running:
            raise DumpBusy(f"{self.family} update already running")
        with _asks:
            refusal = None
            try:
                budget = self.disk_budget()
                if not budget["can_fit"]:
                    refusal = InsufficientDisk(_short_of_disk(budget))
            except dump_common.NoDatabase as e:
                refusal = e
            if refusal is None or self.loader.to_mend():
                with self._wish_lock:               # a Cancel comes after both
                    self._refuse_night_if_stopped(until)
                    self._enqueue(force, until)
                    if until is None:
                        self._wished(True)
                return
        with self.lock:
            self._refuse_if_running()
            self.state.update(phase="error", progress=f"Failed: {refusal}", error=str(refusal))
        self._notify()
        raise refusal

    def _refuse_night_if_stopped(self, until: Optional[float]) -> None:
        """Under `_wish_lock`: the night's check asked, and then waited for
        its mirror, minutes where that is silent. Whoever cancelled the job
        that ran meanwhile is not answered with another."""
        if until is not None and self.stopped():
            raise DumpBusy(f"{self.family}: cancelled while the night's check asked the mirror")

    def disk_budget(self) -> Dict[str, Any]:
        """The loader's, less what the jobs that run before this one have
        still to write: jobs run one at a time, and each asks the disk as it
        is asked for, hours before the earlier has written its tables."""
        line = tuple(_line)
        before = line[:line.index(self)] if self in line else line
        return self.loader.disk_budget(*((job.family, job.loader.to_write()) for job in before
                                         if not job._from_disk or job._on_disk()))

    def _needs_newer(self) -> bool:
        """The mirror's newest has columns this Sautium does not know
        (dump_common.NewerFormat): its archive waits on the disk for one that
        does, and no newer version is fetched to meet the same."""
        bad = self._read(f"{self.prefix}.dump_refused")
        return bool(bad and bad.get("newer_than") == dump_common.SAUTIUM)

    def stopped(self) -> bool:
        """Whether a person cancelled the family's last download or load, and
        has asked for none since."""
        return bool(self._read(self._stop_key))

    def _on_disk(self) -> bool:
        """Whether a load that was cut, or a version that waited for this
        Sautium, can be loaded with nothing fetched, and nobody cancelled it."""
        return self.loader.cut_on_disk() is not None and not self._needs_newer() and not self.stopped()

    def finish_cut(self) -> None:
        """At the backend's start: what a load that the last one's end cut —
        the machine switched off, the launcher closed — left in the database is
        put right, and the load finished where its archives are whole on the
        disk. A start downloads nothing but what a person asked for and no job
        had begun (_wished), once: refused, the row says why. Any other the row
        says, and a person's Update or the night's check finishes it. No disk
        is asked for the start's own: what the job mends first needs none of
        it, and it asks before it loads (run)."""
        if self._read(self._wish_key) and not self.stopped():     # both, where the node went amid a Cancel
            try:
                return self.start()
            except InsufficientDisk as e:
                logger.warning("%s: the download asked for before this start is not begun: %s", self.family, e)
                return self._write(self._wish_key, False)
        on_disk = self._on_disk()
        finishes = on_disk and self.loader.cut_short()      # else it waited for this Sautium
        if finishes or not on_disk and self.loader.to_mend():
            logger.warning("%s: the last load was cut before its end; %s now", self.family,
                           "it is finished" if on_disk else "what it left is put right")
        elif on_disk:
            logger.info("%s: the archive that waited for this Sautium is loaded now", self.family)
        else:
            return
        self._enqueue(False, None, from_disk=True, whole_on_disk=on_disk, finishes_cut=finishes)

    def _refuse_if_running(self) -> None:
        if self.state["running"]:
            raise DumpBusy(f"{self.family} update already running")

    def _enqueue(self, force: bool, until: Optional[float], from_disk: bool = False,
                 whole_on_disk: bool = False, finishes_cut: bool = False) -> None:
        with self.lock:
            self._refuse_if_running()
            self._until, self._begun = until, False
            self._from_disk, self._whole_on_disk = from_disk, whole_on_disk
            self.in_hand = load = _Load()
            self.state.update(running=True, phase="queued", progress="Queued…",
                              pct=None, error=None, waiting=False, finishes_cut=finishes_cut)
            _line.append(self)
        _queue.put((self, bool(force), load))
        _ensure_worker()
        self._notify()

    def begins(self, load: _Load) -> bool:
        """Whether `load`, come to its turn, is run: not one cancelled in the line."""
        with self.lock:
            load.begun = not load.cancelled
            return load.begun

    def _stops(self) -> Optional[str]:
        """What a Cancel would stop now, a "download" or a "loading"; under
        `lock`. Nothing where one is being done, where the load is past it
        (Hold.finishing), and of the start's job that only puts right what a
        cut load left."""
        if not self.state["running"] or self.in_hand.cancelled or self.in_hand.over:
            return None
        if self._from_disk and not self._whole_on_disk:
            return None
        return "loading" if self._whole_on_disk or self.state["phase"] in self._TABLE_PHASES else "download"

    def cancel(self) -> bool:
        """A person's Cancel. False where nothing runs that it would stop: a
        load that came to its end as they pressed is loaded. Their word is
        stored before anything ends, so a node that goes off meanwhile takes
        nothing up at its next start. One in the line leaves it here, or stays
        as a start's job where a cut load's tables wait to be put right; one
        that runs ends itself (Music, run)."""
        with self._wish_lock:
            with self.lock:
                load = self.in_hand
                if self._stops() is None:
                    return self.state["cancelling"]
            mends = not load.begun and self.loader.to_mend()
            self._keep(self._stop_key, True)
            self._keep(self._wish_key, False)
            with self.lock:
                late = load.over
                if load.begun and not late:
                    load.cancelled = True
                    self.state["cancelling"] = self.state["running"] and self.in_hand is load
                elif mends:
                    self._from_disk, self._whole_on_disk, self.state["finishes_cut"] = True, False, False
                elif not load.begun:
                    load.cancelled, self._from_disk = True, False
                    self.state.update(self._ENDED)
                    _line.remove(self)
            if late:
                self._keep(self._stop_key, False)
                return False
        if load.cancelled and load.begun:
            from desktop.p2p import load_meter
            load_meter.listening.interrupt()
            _word.set()
            with load.ending:
                if load.end:
                    load.end()
        self._notify()
        return True

    def _loaded(self) -> None:
        """The loader is done. One that found nothing to do never came to
        where a Cancel is no longer taken: there it stopped nothing."""
        with self._wish_lock:
            with self.lock:
                self.in_hand.over, self.in_hand.cancelled = True, False
                self.state["cancelling"] = False
            self._keep(self._stop_key, False)

    def _leaves(self, loads: bool = False) -> bool:
        """Whether the start's job ends here, nothing on the disk to finish
        and nobody having asked for more. One step with what `start` does
        under the lock: a request finds this job and has it download, or finds
        none and queues its own. ``loads``: the job comes to its load, and is
        from here on the one that runs."""
        on_disk = self._from_disk and self._on_disk()
        with self.lock:
            leaves = self._from_disk and not on_disk
            if leaves:
                self.state.update(self._ENDED)
            if leaves or loads:
                self._from_disk = False
            return leaves

    def run(self, force: bool) -> None:
        """The worker's body. What a load that was cut left is put right first
        of all, before the disk is asked and any wait. Re-checks the budget (a
        nightly check queues without the endpoint's check — a full disk must
        fail before the download, not 6 GB into it)."""
        left = False
        try:
            with self.lock:
                self.state.update(running=True, phase="checking", progress="Starting…",
                                  pct=None, error=None, waiting=False)
            self._notify()
            loader = self.loader
            if loader.cut_short():
                loader.mend(self.progress)
                self.music.cancelled()
                left = self._leaves()
                if left:
                    return logger.info("%s: what the cut load left is put right", self.family)
                on_disk = self._on_disk()       # else its archives are fetched anew: a download to stop
                with self.lock:
                    self.state["finishes_cut"], self._whole_on_disk = True, on_disk
            if self._needs_newer() and not force:
                raise dump_common.NewerFormat()
            self._ask_room()
            # Held before the job while HQPlayer plays here or the quiet
            # hours are on, as "queued": the scan and the canon go on
            # meanwhile. The window's end ends the wait of a job a nightly
            # check queued (NightlyCheck interrupts the switch there), and
            # such a job begins only inside it
            from desktop.p2p import load_meter
            load_meter.listening.hold(stop=lambda: self.in_hand.cancelled or _past(self._until),
                                      on_wait=self._waiting, on_line=self._said, quiet=True)
            self.music.cancelled()
            with self.lock:
                # Decided and left in one: a person's Update finds the job and
                # lifts its end, or finds none and queues its own
                left = _past(self._until)
                if left:
                    self.state.update(self._ENDED)
            if left:
                logger.info("%s update not begun: the night's window ended first — "
                            "the next window's check queues it again", self.family)
                self._note_check("deferred")
                return
            left = self._leaves(loads=True)     # hours may have passed, and another process's load with them
            if left:
                return
            result = loader.download_and_load(self.progress, force=force, hold=self.music)
            self._loaded()
            self._write(f"{self.prefix}.last_update_at", datetime.now(timezone.utc).isoformat())
            logger.info("%s dump loaded: %s", self.family, result)
            if self._post_load:
                self._post_load(self, result)
            self.progress({"phase": "done"})
        except Exception as e:
            # Another night's: its check says it, and the row has not failed
            cancelled = self.in_hand.cancelled
            left = not cancelled and _past(self._until) and dump_common.silent(e)
            with self.lock:
                if not cancelled:
                    self.state.update(self._ENDED if left else {"error": str(e), "progress": f"Failed: {e}"})
            if cancelled:
                # Cancelled, or what broke as it was: its session was ended under it
                meant = isinstance(e, dump_common.Cancelled)
                logger.log(logging.INFO if meant else logging.WARNING, "%s: cancelled by a person%s", self.family,
                           "" if meant else f", and the load ended with: {e}")
                self._put_right()
            elif left:
                self._note_check("unreachable")
            else:
                logger.error("%s update failed: %s", self.family, e, exc_info=True)
        finally:
            if not left:
                try:
                    self._wished(False)
                except Exception as e:      # the database went away: the other family's job goes on
                    logger.error("%s: the download asked for could not be marked as over, the next start "
                                 "asks for it again: %s", self.family, e)
                with self.lock:
                    self.state["running"] = self.state["cancelling"] = self._from_disk = False
            self._notify()

    def _put_right(self) -> None:
        """What a cancelled load left in the database, as the next start puts
        right what a cut one did: that start is days away, and a table may
        stand without its indexes."""
        said = {**self._ENDED, "running": True, "cancelling": True}        # run's own last word ends both
        try:
            if self.loader.cut_short():
                self.loader.mend(self.progress)
        except Exception as e:
            logger.error("%s: what the cancelled load left is put right at the next start: %s",
                         self.family, e, exc_info=True)
            said["error"] = str(e)
        with self.lock:
            self.state.update(said)

    def _wished(self, wished: bool) -> None:
        """A person's wish is stored while the job in hand has not begun to
        download or load, and is over once it has, or has ended: from there on
        a cut is the row's to say, and no start downloads gigabytes by
        itself."""
        with self._wish_lock:
            if wished:
                self._keep(self._stop_key, False)
            if self._begun:
                return
            self._begun = not wished
            self._keep(self._wish_key, wished)

    def _keep(self, key: str, value: bool) -> None:
        if bool(self._read(key)) != value:
            self._write(key, value)

    def _waiting(self, held: bool) -> None:
        """Waiting for the music or the hours' end is queued, not loading:
        the scan, the canon and AI canon read load_active() and must not
        wait on a job that has not begun."""
        with self.lock:
            self.state.update(phase="queued" if held else "checking", waiting=held)
            if not held:
                self.state["progress"] = "Starting…"
        self._notify()

    def _paused(self, held: bool) -> None:
        """The job waits at an item boundary, or a loaded table for a
        backup: its phase stays —
        load_active() is still True, as for the whole job once it began (in
        the load the tables may be half one version; before it, the readers'
        deferral is the job's as it always was) —, the row says why it does
        not move (`_said`), and says what it did at the end of the wait."""
        with self.lock:
            if held:
                self._resume_text = self.state["progress"]
                self.state["waiting"] = True
            else:
                self.state.update(progress=self._resume_text, waiting=False)
        self._notify()

    def _ask_room(self) -> None:
        budget = self.loader.disk_budget()          # nothing runs before it now
        if not budget["can_fit"]:
            raise RuntimeError(_short_of_disk(budget))

    def _offline(self, seconds: float) -> bool:
        """The mirror does not answer the job in hand (dump_common.Hold): it
        waits as long as the node runs, or to the end of the night's window it
        was queued in. Idle meanwhile (load_active), days as they may be: it
        has touched no table yet, and the scan and the canon go on. The room
        is asked again after it: days fill a disk."""
        with self.lock:
            until, now = self._until, time.time()
            if _past(until):
                return False
            phase, progress = self.state["phase"], self.state["progress"]
            self.state.update(phase="queued", progress=OFFLINE_WAIT, waiting=True)
        self._notify()
        _word.wait(seconds if until is None else min(seconds, until - now))
        _word.clear()
        with self.lock:
            self.state.update(phase=phase, progress=progress, waiting=False)
        self.music.cancelled()
        self._ask_room()
        return True

    def _said(self, line: str) -> None:
        """Why the job waits, from its start and at each change of reason."""
        with self.lock:
            self.state["progress"] = line
        self._notify()

    def delete(self) -> Dict:
        """The database and what a download left, gone. A Cancel stands past
        it: the automatic update fetches nothing they stopped."""
        with self.lock:
            if self.state["running"]:
                raise DumpBusy(f"{self.family} update running")
        self._write(self._wish_key, False)
        return self.loader.delete_dump()

    def _clear_unclaimed(self, st: Dict[str, Any]) -> None:
        """The archives beside a whole, current database go where no record
        speaks of them: neither a load that was cut (`st` has none), nor a
        refusal that keeps one, nor a download asked for."""
        if (st.get("kept_bytes") and not self._read(f"{self.prefix}.dump_refused")
                and not self._read(self._wish_key)):
            with suppress(DumpBusy):                # a load runs: they are its own
                logger.info("%s: %.1f GB of archives nothing speaks of are removed",
                            self.family, self.delete_kept() / 1e9)

    def delete_kept(self) -> int:
        """What a download brought and no load has taken, without the database
        beside it; under the lock, so that none begins on it meanwhile."""
        with self.lock:
            if self.state["running"]:
                raise DumpBusy(f"{self.family} update running")
            freed = self.loader.delete_kept()
        self._notify()
        return freed

    # ── reads ────────────────────────────────────────────────────────────────

    def section(self) -> Dict[str, Any]:
        """Stats + settings + live job state for the Library block."""
        try:
            st = self.loader.stats()
        except Exception as e:
            logger.warning("%s stats failed: %s", self.family, e)
            st = {"loaded": False, "version": None, "total_records": 0, "size_bytes": 0}
        with self.lock:
            # What a Cancel would stop now, for the words on its button
            update = {**self.state, "stops": self._stops()}
        # The last load was cut before its end and nothing finishes it now
        cut = bool(st.get("cut")) and not update["running"]
        return {
            "loaded":          bool(st.get("loaded")),
            # What it takes of the disk, for the words beside its button
            "size":            self.loader.SIZES.said(),
            "catalogue":       st.get("catalogue") or {},
            # Reference tables added since this dump landed — Update fetches
            # just those (mb_dump_load.download_and_load). Empty for LB.
            "missing_tables":  st.get("missing_tables") or [],
            "cut":             cut,
            # ...in its tables, not on its way to them
            "load_cut":        bool(st.get("load_cut")) and not update["running"],
            # The last one ended by a person's Cancel: no start and no night
            # goes on with it (cancel)
            "stopped":         self.stopped() and not update["running"],
            # The archives on the disk while nothing uses them
            "kept_bytes":      0 if update["running"] else st.get("kept_bytes", 0),
            # What a cut first load has on the disk; an update's row says what is in use
            "cut_bytes":       self.loader.cut_bytes(st) if cut and not st.get("loaded") else None,
            "needs_newer":     self._needs_newer(),
            "version":         st.get("version"),
            "total_records":   st.get("total_records", 0),
            "size_bytes":      st.get("size_bytes", 0),
            "auto_update":     bool(self._read(f"{self.prefix}.auto_update")),
            "last_update_at":  self._read(f"{self.prefix}.last_update_at"),
            # The nightly check's {at, outcome}: the row's "last … : …"
            "last_check":      self._read(f"{self.prefix}.last_check"),
            "update":          update,
        }

    def nightly_check(self, until: float) -> bool:
        """Ask the mirror once and queue a newer dump (or the first one) to
        begin before ``until``, the window's end; the answer is the row's
        "last checked". True when it queued one. Called on the nightly
        check's thread. Nothing is asked for a family whose last download a
        person cancelled: the row says it waits for them."""
        try:
            if self.stopped():
                logger.info("%s nightly check: none, the last download was cancelled", self.family)
                return False
            if self._needs_newer():
                self._record_check("needs_newer")
                return False
            loader = self.loader
            latest = loader.latest_version()
            if not latest:
                self._record_check("unreachable")
                return False
            version = latest[0] if isinstance(latest, tuple) else latest
            st = loader.stats()
            # The mirror may be behind what the node took from MetaBrainz's own server
            if ((loader.loaded_version() or "") >= version and st.get("loaded")
                    and not st.get("missing_tables") and not st.get("cut")):
                self._record_check("current")
                self._clear_unclaimed(st)
                return False
            bad = self._read(f"{self.prefix}.dump_refused")
            refused = bool(bad) and loader.refused(bad, version)
            if bad and (until - bad["at"] < _ONE_NIGHT_S if bad["kept"] else refused):
                # Its archive was no good (dump_common.refusing): not gigabytes
                # of it each night, nor the one kept for a second try twice in a
                # night. A person's Update tries it again. One kept of an
                # older version stops the night too, and the newest was not tried
                self._record_check("refused" if refused else "failed")
                return False
            # Said before the job is queued: what becomes of it (a window
            # that ends before it begins) is the job's to write after
            self._record_check("newer")
            self.start(False, until=until)
            return True
        except DumpBusy:
            self._record_check("busy")
        except InsufficientDisk as e:
            logger.warning("%s nightly update not started: %s", self.family, e)
            self._record_check("no_room")
        except Exception as e:
            logger.warning("%s nightly check failed: %s", self.family, e)
            self._record_check("failed")
        return False

    def _record_check(self, outcome: str) -> None:
        logger.info("%s nightly check: %s", self.family, outcome)
        self._write(f"{self.prefix}.last_check",
                    {"at": datetime.now(timezone.utc).isoformat(), "outcome": outcome})
        self._notify()

    def _note_check(self, outcome: str) -> None:
        """What became of the last check's newer dump (a job it queued that
        the window's end left unbegun)."""
        last = self._read(f"{self.prefix}.last_check") or {}
        self._write(f"{self.prefix}.last_check", {**last, "outcome": outcome})


def _past(until: Optional[float]) -> bool:
    return until is not None and time.time() >= until


class NightlyCheck:
    """The dumps' automatic update, once a night: the thread sleeps to the
    window's start, asks the mirror of each family whose automatic update is
    on, queues what is newer to begin before the window's end, and sleeps to
    that end — where it lets go of a job still waiting to begin (the music, or
    the other family's load: jobs run one at a time) — then to the next
    start. A backend started inside the window checks at once, one started
    outside it waits for the night. A change of the window or of a family's
    switch wakes it (``changed``), and so does one of the quiet hours, which
    the window follows while the person never set it; nothing else does but
    the deadline it handed a job, which it wakes at whatever the window
    became since."""

    # A pass that failed (the database restarting at 03:00) is tried again
    # after this, or at the next change — never left for the next restart
    RETRY_S = 600.0

    def __init__(self, jobs: Iterable[DumpJob], read: Callable[[str], Any],
                 quiet: Callable[[], Optional[Window]] = lambda: None):
        self._jobs = tuple(jobs)
        self._read = read
        self._quiet = quiet
        self._changed = threading.Event()
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        # The window a check last ran in, and the families it asked
        self._checked: Tuple[Optional[float], FrozenSet[str]] = (None, frozenset())
        # The ends of the windows jobs were queued to begin before, until each
        # passes: a window moved meanwhile changes none of them
        self._deadlines: set = set()
        self.next_at: Optional[float] = None

    def window(self) -> Window:
        """The person's window, or — never set — the one that opens at the
        quiet hours' end, in their zone, where the node keeps them (the
        jobs wait them out: a night window inside them would never begin a
        load), else at WINDOW_DEFAULT_START."""
        hours = int(self._read(WINDOW_HOURS))
        start = self._read(WINDOW_START)
        if start is None:
            quiet = self._quiet()
            if quiet is not None:
                return Window((quiet.start + quiet.hours) % 24, hours, quiet.zone)
            start = WINDOW_DEFAULT_START
        return Window(int(start), hours, self._read(WINDOW_ZONE))

    def start(self) -> None:
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="dump-nightly", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped = True
        self._changed.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def changed(self) -> None:
        """The window or a family's switch moved: the thread reads them again."""
        self._changed.set()

    def _run(self) -> None:
        while not self._stopped:
            self._changed.clear()
            try:
                target = self._pass()
            except Exception:
                logger.error("the dumps' nightly check failed — tried again in %.0f s "
                             "or at the next change", self.RETRY_S, exc_info=True)
                target = time.time() + self.RETRY_S
            if self._deadlines:
                first = min(self._deadlines)
                target = first if target is None else min(target, first)
            self._changed.wait(timeout=None if target is None else max(0.0, target - time.time()))
            passed = {d for d in self._deadlines if time.time() >= d}
            if passed:
                # A window's end: a job queued in it that has not begun looks
                # at its deadline (DumpJob.run's hold)
                self._deadlines -= passed
                from desktop.p2p import load_meter
                load_meter.listening.interrupt()

    def _pass(self) -> Optional[float]:
        """One look at the window and the switches: the checks it owes, and
        the time to wake at (None: nothing on, only a change wakes it)."""
        now = time.time()
        window = self.window()
        start, end = window.around(now)
        on = [j for j in self._jobs if j.auto_update()]
        inside = start <= now < end
        if inside and on:
            if self._checked[0] != start:
                self._checked = (start, frozenset())
            for job in on:
                if job.family not in self._checked[1]:
                    if job.nightly_check(until=end):
                        self._deadlines.add(end)
                    # Asked: a pass that fails at the next family asks this one no more
                    self._checked = (start, self._checked[1] | {job.family})
        self.next_at = (window.around(end)[0] if inside else start) if on else None
        for job in self._jobs:
            job._notify()
        if not on:
            return None
        return end if inside else start
