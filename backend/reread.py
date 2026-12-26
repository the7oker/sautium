"""The re-read of old tracks: each owned file whose track has its key, tempo
and other features by an older method than this release's is decoded once more,
and its features record made anew, whole (KEY-TEMPO-2, the owner's decision of
2026-12-23: whole files, as background work, a step of its own).

A record received from another node is read anew too, where the file here is of
its material and no poorer copy (since 2026-12-24, REREAD-ALL-1): the file is
registered as the source it is (provenance.get_or_create_local) in the same
transaction as the record, which is this node's own from then on. The track's
received embeddings and instruments stay as they came; where the file's print
turns out to be another recording's they are the passes' work from then on, as
wherever a pass registers such a file (provenance.pending_sql).

It starts by the owner's word alone (Library › Enrichment), never with a
release: until it has read a track again that track's record is the old one,
as valid as it was. His word is kept (`enrichment.reread`) until the queue is
through or he stops it, so a restart goes on with it.

What is left is the queue itself (provenance.older_features_sql): a record made
anew leaves it by its version. So a stop, a kill or a second start loses and
repeats nothing. The record is made whole, not its key and tempo beside the old
loudness: one signature stands under one measurement. Embeddings and instruments
are no part of it: no model is loaded and the accelerator is never held.
"""

import logging
import threading
from collections import Counter
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, Optional, Tuple

from sqlalchemy import text as sa_text

import device
import library_counts
import provenance
from desktop.p2p import load_meter

logger = logging.getLogger(__name__)

SETTING = "enrichment.reread"
# What it says while another pass analyses music here
OTHERS_WAIT = "Waits for the other analysis under way"
# Tracks between two words of its progress: the notary's wake and the
# Library's figures, which are counted again at each (library_counts)
SAID_EVERY = 10

_TO_READ = f"""
      FROM media_files mf
      JOIN album_variants av ON av.id = mf.album_variant_id
      JOIN audio_features af ON af.track_id = mf.track_id
      JOIN analysis_sources fasrc ON fasrc.id = af.analysis_source_id
     WHERE {provenance.analysable_file_sql()} AND {provenance.older_features_sql("af", "fasrc")}"""
# `source_id`: the file's own source row, none until a pass registers it
_QUEUE_SQL = f"""
    SELECT mf.track_id, mf.id AS media_file_id, mf.file_path, mf.duration_seconds,
           mf.cue_start_seconds, mf.cue_end_seconds,
           mf.sample_rate, mf.bit_depth, mf.is_lossless,
           mf.file_size_bytes, mf.stat_mtime_ns, mf.stat_ctime_ns,
           (SELECT max(r.id) FROM analysis_sources r
             WHERE r.media_file_id = mf.id AND r.track_id = mf.track_id) AS source_id
    {_TO_READ}
     ORDER BY mf.track_id"""
_STILL_SQL = f"""
    SELECT mf.id = :file AND mf.track_id = :track
    {_TO_READ} AND (mf.id = :file OR mf.track_id = :track)"""
# A save holds the track and its file: a scan's re-read, a rename and a merge
# (its first lock is the track's, canon.identity.lock_listens) come wholly
# before it or wholly after. Both at once or neither, and each is waited for
# alone, with nothing held: they take the two in orders of their own
_HOLD_SQL = """
    SELECT 1 FROM media_files mf JOIN tracks t ON t.id = mf.track_id
     WHERE mf.id = :file AND t.id = :track FOR SHARE SKIP LOCKED"""
_WAIT_SQL = ("SELECT 1 FROM tracks WHERE id = :track FOR SHARE",
             "SELECT 1 FROM media_files WHERE id = :file FOR SHARE")
# The record, held after the source is registered, as the sonic pass takes the
# two; nothing where a peer's newer one landed first
_RECORD_SQL = f"""
    SELECT 1 FROM audio_features
     WHERE track_id = :track AND analysis_version < {provenance.FEATURES_ANALYSIS_VERSION}
       FOR NO KEY UPDATE"""


class Reread:
    """The pass and its one thread, which lives while there is something the
    owner asked it to read."""

    def __init__(self) -> None:
        # Over his stored word, the thread and the two flags together: each of
        # his taps, the library's word and the run's own end sees them agree
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._cancelled = False         # his Stop: this run ends at its next track
        # A start, the library's word or a track changed under it since this pass began
        self._asked = False
        self._closing = False           # the node stops
        self._woken = threading.Event()     # the accelerator fell idle, or a stop
        self._off_idle: Optional[Callable[[], None]] = None
        self._state: Dict[str, Any] = {}

    # -- the node's start and stop, the owner's word ------------------------

    def start(self) -> None:
        """The node's start: his word of before goes on. It goes on too when
        the library says its files changed or the database is back
        (library_counts.OWNED_CHANGED): a run that ended on a folder that was
        not connected, or on a fault, left his word standing."""
        self._off_idle = device.on_idle(self._woken.set)
        library_counts.subscribe(self.resume, library_counts.OWNED_CHANGED)
        self.resume()

    def resume(self) -> None:
        import hardware_profile
        from routers.settings import _read
        try:
            with self._lock:
                if hardware_profile.resolve().local_analysis and _read(SETTING):
                    self._launch()
        except Exception as e:
            # On the listener's thread, which a raise would end for every screen
            logger.error(f"The re-read of old tracks was not taken up: {e}")

    def begin(self) -> None:
        from routers.settings import _write
        with self._lock:
            _write(SETTING, True)
            self._cancelled = False
            self._launch()

    def cancel(self) -> None:
        """His Stop: the tracks being read are finished and saved, no other
        begins."""
        from routers.settings import _write
        with self._lock:
            _write(SETTING, False)
            self._cancelled = True
        self._interrupt()

    def stop(self) -> None:
        """The node's stop: told to end at its track; join() waits for it."""
        if self._off_idle is None:
            return
        library_counts.unsubscribe(self.resume)
        self._off_idle()
        self._off_idle = None
        self._closing = True
        self._interrupt()

    def join(self) -> None:
        thread = self._thread
        if thread is not None:
            logger.info("Stopping: waiting for the re-read to finish the tracks it is on")
            thread.join()

    def state(self) -> Dict[str, Any]:
        """For the Library's payload: `running`, `stopping`; of this pass, or
        the last, `done` and `total`, `line` (why it waits) and `waiting`, the
        tracks it left in the queue for now: their files were not there to
        read, or longer than there was memory for."""
        with self._lock:
            running = self._thread is not None
            return {"running": running, "stopping": running and self._ends(),
                    "done": 0, "total": 0, "waiting": 0, "line": None, **self._state}

    def _launch(self) -> None:
        """Under the lock, his word standing."""
        if self._closing:
            return
        self._asked = True
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="reread")
            self._thread.start()

    def _interrupt(self) -> None:
        self._woken.set()
        load_meter.listening.interrupt()
        self._tell()

    def _ends(self) -> bool:
        return self._closing or self._cancelled

    # -- when it works ------------------------------------------------------

    def _rests(self, waits: bool = False) -> bool:
        """Whether it rests now — with `waits`, once that is over. The one
        place that says when the pass works: never while HQPlayer plays on
        this machine, in the quiet hours or in the wait after the music."""
        if waits:
            load_meter.listening.hold(quiet=True, tail=True, stop=self._ends, on_line=self._says)
            self._says(None)
        return load_meter.listening.holds(quiet=True, tail=True)

    def _may_go(self, finish: Callable[[], None]) -> bool:
        """Asked before each track; False: the run ends. It works between the
        other passes, never beside one: it is the least urgent of them, and
        holds nothing they would wait for. Before a wait the tracks under way
        are finished and saved (`finish`)."""
        import hardware_profile
        while not self._ends():
            if self._rests():
                finish()
                self._rests(waits=True)
            elif not device.idle():
                finish()
                self._woken.clear()
                if not device.idle() and not self._ends():
                    self._says(OTHERS_WAIT)
                    self._woken.wait()
                    self._says(None)
            else:
                hardware_profile.reshare()
                return True
        return False

    # -- the pass -----------------------------------------------------------

    def _run(self) -> None:
        """Passes while one is asked for: what was asked while a pass ran is
        the next one's, which a queue read through makes a short one."""
        import hardware_profile
        from routers.settings import _write
        hardware_profile.into_the_share()
        while True:
            with self._lock:
                self._asked = False
            through = False
            try:
                through = self._pass()
            except Exception:
                # The database went, or the like: his word stands, and the
                # library's next word (the database's return is one) or the
                # node's next start takes it up
                logger.exception("The re-read of old tracks failed; it goes on at the library's next word")
            with self._lock:
                if self._asked and not self._ends():
                    continue
                self._thread = None
                if through and not self._ends():
                    try:
                        _write(SETTING, False)
                    except Exception as e:
                        # The next start finds the queue empty and clears it
                        logger.warning(f"The re-read is through; its switch was not cleared: {e}")
            break
        self._tell()

    def _pass(self) -> bool:
        """The queue once; whether nothing of it is left to try again."""
        import analysis_pace
        import hardware_profile
        import notary
        from database import get_db_context

        counts: Counter = Counter()
        under_way: Dict[Any, Any] = {}
        workers = hardware_profile.resolve().prefetch_workers
        longest_now = lambda: analysis_pace.longest_track_seconds([analysis_pace.FEATURES])

        with get_db_context() as db, ThreadPoolExecutor(workers, "reread") as pool:
            rows = db.execute(sa_text(_QUEUE_SQL),
                              {"min_seconds": provenance.MIN_MATERIAL_SECONDS}).fetchall()
            db.commit()
            self._state = {"total": len(rows)}
            logger.info(f"The re-read of old tracks: {len(rows)} to read")

            def tell() -> None:
                notary.wake("re-read")
                library_counts.moved()
                self._tell()

            def count(outcome: str) -> None:
                counts[outcome] += 1
                if outcome == "changed":
                    with self._lock:
                        self._asked = True
                self._state.update(
                    total=len(rows) - counts["skipped"] - counts["changed"] - counts["refused"],
                    done=counts["read"], waiting=counts["away"] + counts["too_long"])

            def land(all_of_them: bool) -> None:
                """The tracks read since are saved — with `all_of_them`, every
                one under way is waited for."""
                if not under_way:
                    return
                for read in wait(under_way, return_when=ALL_COMPLETED if all_of_them else FIRST_COMPLETED).done:
                    row = under_way.pop(read)
                    outcome = self._save(db, row, read)
                    db.commit()
                    count(outcome)
                    if sum(counts.values()) % SAID_EVERY == 0:
                        tell()

            def finish() -> None:
                land(True)
                tell()

            broken_off = True
            try:
                for row in rows:
                    seconds = float(row.duration_seconds or analysis_pace.UNKNOWN_SECONDS)
                    # As many at once as fit the machine's memory now, one at
                    # least: a track longer than it holds alone is left
                    while under_way and (len(under_way) == workers or seconds + sum(
                            float(r.duration_seconds or analysis_pace.UNKNOWN_SECONDS)
                            for r in under_way.values())
                            > longest_now()):
                        land(False)
                    if not self._may_go(finish):
                        break
                    longest = longest_now()
                    if not under_way and seconds > longest:
                        count("too_long")
                        continue
                    left = self._left(db, row)
                    db.commit()
                    if left:
                        count(left)
                        continue
                    if row.source_id is None and not provenance.fingerprinter().ok:
                        # No print, no address: nothing read of it could be
                        # saved. It waits for the tool as for a file
                        count("away")
                        continue
                    under_way[pool.submit(self._read, row, longest)] = row
                else:
                    broken_off = False
            finally:
                finish()
        logger.info(f"The re-read of old tracks ended: {dict(counts)} of {len(rows)}")
        return not (broken_off or counts["away"] or counts["too_long"])

    @staticmethod
    def _left(db, row) -> Optional[str]:
        """None while the queue holds the track as it was read; else the
        outcome that leaves it: "skipped", its record made anew in the hours
        since (an analysis run, a peer's newer record) or no file here to
        give it; "changed", its file read again, another file its source of
        analysis or its track renamed: the next pass's, which follows."""
        from audio_analysis import still_as_read
        queued = db.execute(sa_text(_STILL_SQL), {
            "min_seconds": provenance.MIN_MATERIAL_SECONDS,
            "file": row.media_file_id, "track": row.track_id}).scalars().all()
        if not queued:
            return "skipped"
        return None if any(queued) and still_as_read(db, row) else "changed"

    @staticmethod
    def _hold(db, row) -> Optional[str]:
        """The track and its file held until the caller's commit, whoever
        changes them now waited for; what _left says of the track then."""
        rows = {"file": row.media_file_id, "track": row.track_id}
        while db.execute(sa_text(_HOLD_SQL), rows).first() is None:
            left = Reread._left(db, row)
            db.commit()
            if left:
                return left
            for one in _WAIT_SQL:
                db.execute(sa_text(one), rows)
                db.commit()
        return Reread._left(db, row)

    @staticmethod
    def _read(row, longest: float) -> Optional[Tuple[Dict[str, Any], Optional[str]]]:
        """The file's features, and its print where it has no source row yet,
        both of the one version of the file; on a thread of the pool. None
        for a file that cannot be read now and is not shown to be at fault
        itself (audio_analysis.Refused)."""
        from audio_analysis import (AudioAnalyzer, Refused, TrackTooLong, decode_as_read,
                                    load_full_track_48k, print_again)
        from config import settings
        path = settings.translate_to_local_path(row.file_path)

        def decode():
            fingerprint = None
            if row.source_id is None:
                fingerprint = provenance.chromaprint_file(path, row.cue_start_seconds, row.cue_end_seconds)
                if fingerprint is None:
                    fingerprint = print_again(row, path)
                if fingerprint is None:
                    raise ValueError(f"no content address (fingerprint) of {path}")
            return load_full_track_48k(path, row.cue_start_seconds, row.cue_end_seconds,
                                       row.duration_seconds, longest), fingerprint
        try:
            decoded = decode_as_read(row, path, decode)
        except (Refused, TrackTooLong):
            raise
        except Exception as e:
            logger.error(f"The re-read could not read {path}: {e}")
            decoded = None
        if decoded is None:
            return None
        audio, fingerprint = decoded
        return AudioAnalyzer(device="cpu").features_from_array(audio), fingerprint

    @staticmethod
    def _save(db, row, read) -> str:
        """The outcome of one track: "read" (its record made anew), "skipped"
        or "changed" (_left), "refused" (its file marked, out of the queue),
        "too_long", "away" or "failed" (the fault is this node's). The
        file's source row and the record are saved together or not at all. The
        database gone is no track's failure: it ends the run."""
        from sqlalchemy.exc import InterfaceError, OperationalError
        from audio_analysis import Refused, TrackTooLong, refuse, save_features
        left = Reread._hold(db, row)
        if left:
            return left
        try:
            heard = read.result()
            if heard is None:
                return "away"
            features, fingerprint = heard
            with db.begin_nested() as saved:
                source_id = provenance.get_or_create_local(
                    db, row.track_id, row.media_file_id, row.file_path, row.sample_rate,
                    row.bit_depth, row.is_lossless, row.duration_seconds,
                    row.cue_start_seconds, row.cue_end_seconds, fingerprint)
                if db.execute(sa_text(_RECORD_SQL), {"track": row.track_id}).first() is None:
                    saved.rollback()
                    return "skipped"
                if source_id is not None and save_features(db, row.track_id, features, source_id):
                    return "read"
            return "skipped"
        except TrackTooLong as e:
            logger.info(f"The re-read: {e} — its record stays as it is")
            return "too_long"
        except Refused as e:
            refuse(db, row, e, row.source_id)
            return "refused"
        except (OperationalError, InterfaceError):
            raise
        except Exception as e:
            logger.error(f"The re-read of track {row.track_id} failed: {e}")
            return "failed"

    # -- what it says -------------------------------------------------------

    def _says(self, line: Optional[str]) -> None:
        self._state["line"] = line
        self._tell()

    @staticmethod
    def _tell() -> None:
        from routers.settings import notify_library_subscribers
        notify_library_subscribers()


reread = Reread()
