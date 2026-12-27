"""Background CLAP/feature enrichment of previewed audio.

A phantom track has no local file → no audio embedding → it can't be found by
audio-similarity search and adds nothing to the P2P feature pool. A stream that
lands is fetched whole; its bytes wait in the spool (SPOOL_DIR) and go through
the SAME analysis the passes run on owned files, keyed to the phantom's track_id, on
one decode, for each kind the track lacks: the segments (CLAP 512-d) for a
track with no embedding that has them, the features (librosa DSP) for one
with none, and the instruments (AST/PaSST) only while the owner's switch says
so (enrichment.instruments) — so a stream of a track whose sonic records are
held, imported or its own, runs the tagger alone, and one whose features
alone are missing runs librosa alone.

Provenance: the streamed bytes are content-addressed exactly like a local file
(analysis_sources row with provider_id = the serving provider's manifest id,
media_file_id NULL, the chromaprint of the fetched audio) — this is what
makes a stream analysis signable against the STREAM's material without
claiming possession of any local rip (tier 3 in P2P-SYNC-INTEGRITY.md). The
material rank (own file > lossless stream > lossy stream) means an owned rip
later OVERWRITES a preview analysis, and a preview never overwrites a
real-file one. No fingerprint (fpcalc has a floor of a few seconds; under one
grid window nothing is analysed at all) means no address and no analysis.

GATE: only tracks with a known catalog length (TrackQuery.duration / .lengths,
i.e. local album_tracks.length_ms) are enriched. Without it the provider match
isn't length-verified, so the audio may be the wrong recording and its features
would poison similarity search. The test is base.same_recording — the one the
host's resolve() already applied to the provider's listing, now applied to the
audio that actually arrived. A length does not tell two songs of one length
apart, so where a search chose the stream its print is held to the artist's
other titles held here too (provenance.create_stream_source): one that is another
title's is not analysed, and is remembered by the item the provider served.

Full-track methodology, same as owned scans (balanced-grid segments, whole-track
amplitude block), so vectors land in the same embedding space.

GPU work is serialised on a single worker, is a heavy pass of the accelerator
(device.heavy_pass: it waits for the analysis run, never shares memory with
it) and reuses the process-wide CLAP and AST/PaSST singletons (no duplicate
model load — VRAM). It waits rather than drops — up to the spool's bound: on a
demo-limited provider the track may never stream in full again. And it waits
while HQPlayer plays on this
machine, as every background pass does (LISTEN-YIELD-1): a stream heard is
analysed after the music stops, from the spool, which keeps it across a
restart too (MODELS-RUN-1, B-183). A play that comes while it runs cuts its
forward at the next layer (device.cut_forwards, B-417: on a CPU a track's
forwards are minutes): nothing of it is saved, its pair stays in the spool
and its job is queued again, to wait for the stop."""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import numpy as np

from .base import attested_lengths, same_recording
from .events import preview_events

logger = logging.getLogger(__name__)


# The spool: a stream's bytes wait here for their analysis — while HQPlayer
# plays on this machine, and across a restart — instead of in the process past
# the proxy's own budget (MODELS-RUN-1, B-183). Beside the transcode cache,
# never in it: that cache evicts what it can make again, and a spent demo
# listen cannot be fetched again. The enricher's alone: no route, token or way
# in of the queue opens it (a test pins it), the files the node's own, each
# pair gone at its job's end. One pair a track: `<track id>.audio`, the bytes
# as fetched (the chromaprint is of these), and `<track id>.json`, what the
# analysis needs that the bytes do not say — written last, the pair's commit.
SPOOL_DIR = Path(__file__).parent.parent / "data" / "stream_spool"
SPOOL_BYTES = 2 * 1024 ** 3     # 35-80 streamed tracks, 2-5 hours of listening
_AUDIO, _RECORD, _PART = ".audio", ".json", ".part"


class _StreamWorker:
    """One worker's queue of a stream's jobs, by track. A job's heavy part
    waits while HQPlayer plays here (LISTEN-YIELD-1: the switch's falling
    edge wakes it, no timer), then its turn on the accelerator and for the
    music's stop again, and holds its models from there — never while it
    waits for either, never from a submit — until the queue's drain or the
    next wait."""

    _model_set: tuple = ()
    _why = ""

    def __init__(self, name: str) -> None:
        # A stream's analysis is nobody's wait: the background's share
        # (hardware_profile.into_the_share) — its affinity leaves the other
        # CPUs to HQPlayer upsampling on the same machine —, but never held
        # by the quiet hours: the person is listening
        import hardware_profile
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name,
                                        initializer=hardware_profile.into_the_share)
        self._lock = threading.Lock()
        self._hold = None           # the models' hold, from a job's turn to the drain
        self._jobs: dict = {}       # a queued or running job's future, by its track
        self._stopped = False

    def _turn(self) -> bool:
        """A job's start: wait for the stop of the music. False when the
        worker stops, or when the services that hold on the music close
        (`listening.closed`, music or none: the switch's contract — a pass a
        hold let go for this ends; with the music on, a job taken then would
        find it playing at every turn and never rest)."""
        from desktop.p2p import load_meter
        load_meter.listening.hold(stop=lambda: self._stopped, on_wait=self._waiting)
        return not (self._stopped or load_meter.listening.closed)

    @contextlib.contextmanager
    def _accelerator(self):
        """The job's heavy part: its turn on the accelerator — the pass before
        it may keep the lane through a listening (a person's run waits at its
        seam holding it) —, then the models' hold. A turn that comes while the
        music plays is left at once and asked for again after its stop: a job
        never waits for the music holding the lane, so the run's give-way
        waits for an analysis at most, never a listening. False inside when
        the node or the worker stops."""
        from desktop.p2p import load_meter
        from device import heavy_pass
        while self._turn():
            with heavy_pass(self._why, on_wait=self._waiting,
                            stop=lambda: self._stopped) as held:
                if held and load_meter.listening.active:
                    continue
                with self._lock:
                    held = held and not self._stopped
                    if held and self._hold is None:
                        import model_cache
                        self._hold = model_cache.Hold(self._model_set, self._why)
                yield held
                return
        yield False

    def _waiting(self, held: bool) -> None:
        # A queue that waits — for the music, or for another pass's turn —
        # holds no model through it: in "loaded when needed" they go back for
        # the wait (as the background drain's)
        if held:
            self._end_hold()

    def _end_hold(self) -> None:
        with self._lock:
            hold, self._hold = self._hold, None
        if hold is not None:
            hold.end()

    def _finished(self, track_id: str, again=None) -> None:
        """A job's end — run, or cancelled by a stop before it ran: the last
        one is the queue's drain, which ends the models' hold. `again`: what
        the job's work is, should the job be queued again in the same step
        (_job_ended)."""
        with self._lock:
            self._jobs.pop(track_id, None)
            self._job_ended(track_id, again)
            drained = not self._jobs
        if drained:
            self._drained()

    def _job_ended(self, track_id: str, again) -> None:
        """Under _lock, in one step with the job's leaving the queue."""

    def _drained(self) -> None:
        self._end_hold()

    def stop(self) -> None:
        """The node stops, or the streaming library is switched off: no job
        is taken, the queued ones are cancelled — each one's end said, so the
        drain ends the models' hold with the process still running —, a job
        waiting for the music or for its turn on the accelerator ends there,
        and one whose heavy part has begun runs to its end."""
        from desktop.p2p import load_meter
        with self._lock:
            self._stopped = True
        load_meter.listening.interrupt()
        import device
        device.interrupt_waits()
        self._pool.shutdown(wait=False, cancel_futures=True)
        _end_cancelled(self)


class PreviewEnricher(_StreamWorker):
    _model_set = ("clap", "tagger")
    _why = "a stream's analysis"

    def __init__(self, spool: Optional[Path] = None) -> None:
        # One worker: serialise GPU passes. Previews trickle in per album, so a
        # single lane is plenty; the bulk analysers are kept off by the
        # accelerator's own (device.heavy_pass). The spool's writes have a
        # worker of their own: a landing's hooks run before its stream plays,
        # and a job waits for the music, a write never does. The queue's drain
        # is the work's end: while the models are kept it unloads the
        # instrument pair on the profiles that want it back (CLAP/BGE stay,
        # shared with search) — a property of the profile: MPS-full must
        # release the tagger too, unified memory
        # (hardware_profile.unload_instruments_after_run).
        super().__init__("preview-enrich")
        from hardware_profile import resolve as _hw
        self._idle_unload = _hw().unload_instruments_after_run
        self._spool = spool or SPOOL_DIR
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview-spool")
        self._spooled: dict = {}    # track -> (material rank, bytes) of a pair waiting for its job
        self._running: Optional[str] = None
        self._running_size = 0
        self._spool_bytes = 0       # the spool's pairs, the running job's included
        self._embedder = None
        self._analyzer = None
        # One owner of a spool at a time: an enricher made again (the
        # streaming library switched off and on) reads it once the one before
        # it has written what it was handed and its job has ended — a job that
        # waited left at its stop, one whose analysis began runs to its end
        before = _owners.get(self._spool)
        _owners[self._spool] = self
        self._writer.submit(_logged, self._recover, before)

    def submit(self, track_id: Optional[str], data: Optional[bytes],
               lengths: tuple, lossless: bool, provider_id: str,
               mime: str = "", source_ref: Optional[str] = None,
               matcher_rev: Optional[int] = None) -> None:
        """Spool a fetched stream for its analysis. No-ops without an fpcalc
        that passed the fingerprint self-test, a track_id, catalog lengths
        (unverified match — see GATE) or audio. ``lossless`` is the ACTUAL
        fetch quality (lossless provider fetch=True, degraded tiers/YouTube=
        False); ``provider_id`` is the serving provider's manifest id — the
        row's provenance — with ``source_ref``, the provider's own id of the
        item it served, and ``matcher_rev``, the revision that chose it, where
        it names them. Never an excerpt: the host serves none
        (streaming/base.py, contract 4)."""
        if not track_id or not lengths or not data:
            return
        # Streamed audio with no fingerprint has no address and is never
        # saved, and one from a fingerprinter that fails the self-test would
        # carry another address than the release's: without a passing fpcalc
        # accept nothing, rather than spool the track (the self-test says
        # why, once per fpcalc found; one installed later is taken then)
        import provenance
        if not provenance.fingerprinter().ok:
            return
        record = {"track_id": str(uuid.UUID(str(track_id))), "provider_id": provider_id,
                  "lossless": bool(lossless), "lengths": [float(n) for n in lengths],
                  "mime": mime,
                  "source_ref": None if source_ref is None else str(source_ref),
                  "matcher_rev": matcher_rev}
        with self._lock:
            if not self._stopped:
                self._writer.submit(_logged, self._write, record, data)

    # ---- the spool ---------------------------------------------------------
    def _path(self, track_id: str, suffix: str) -> Path:
        return self._spool / f"{track_id}{suffix}"

    def _write(self, record: dict, data: bytes) -> None:
        """One stream into the spool, its job queued. A track has one pair: a
        stream of a track already spooled replaces it only at a higher
        material rank (lossless over lossy), and not while its job runs. A
        stream past the bound is not spooled: as a dropped job always was,
        it gets another chance at its next full stream."""
        import provenance
        track_id = record["track_id"]
        rank = provenance.material_rank(record["provider_id"], record["lossless"])
        with self._lock:
            if track_id == self._running:
                logger.debug("stream spool: %s is being analysed, its new stream is not kept", track_id)
                return
            waiting = self._spooled.get(track_id)
            if waiting is not None and rank <= waiting[0]:
                return
            freed = waiting[1] if waiting is not None else 0
            if self._spool_bytes - freed + len(data) > SPOOL_BYTES:
                logger.info("stream spool full (%.0f MiB): %s not analysed — it gets another "
                            "chance at its next full stream",
                            self._spool_bytes / 2 ** 20, track_id)
                return
            self._spool_bytes += len(data)
        record["spooled_at"] = time.time()
        audio, rec = self._path(track_id, _AUDIO), self._path(track_id, _RECORD)
        parts = (audio.with_name(audio.name + _PART), rec.with_name(rec.name + _PART))
        try:
            # Private by the user's folder it lies in on Windows, where 0o700 is
            # the owner's: the Administrators', made by a start with their rights
            self._spool.mkdir(mode=0o777 if os.name == "nt" else 0o700, parents=True, exist_ok=True)
            _write_own(parts[0], data)
            _write_own(parts[1], json.dumps(record).encode())
        except OSError as e:
            logger.error("stream spool: %s could not be written (%s): not analysed", track_id, e)
            for part in parts:
                part.unlink(missing_ok=True)
            with self._lock:
                self._spool_bytes -= len(data)
            return
        with self._lock:
            # Its job may have begun on the pair this one would replace, or
            # ended meanwhile (then this one is a new pair with a job of its own)
            if track_id == self._running:
                self._spool_bytes -= len(data)
                for part in parts:
                    part.unlink()
                return
            replaced = self._spooled.get(track_id)
            try:
                if replaced is not None:
                    rec.unlink()    # no record beside bytes it does not describe
                os.replace(parts[0], audio)
                os.replace(parts[1], rec)
            except OSError as e:
                logger.error("stream spool: %s could not be put in place (%s): not analysed",
                             track_id, e)
                self._spool_bytes -= len(data)
                for part in parts:
                    part.unlink(missing_ok=True)
                return
            self._spooled[track_id] = (rank, len(data))
            if replaced is not None:
                self._spool_bytes -= replaced[1]
            elif not self._stopped:
                self._jobs[track_id] = self._pool.submit(self._run, track_id)

    def _recover(self, before: Optional["PreviewEnricher"]) -> None:
        """At the start, the spool's pairs queued, oldest first — a stream
        spooled before a restart is analysed as one spooled now; a part, an
        audio without its record or a record without its audio, or one that
        does not read, goes."""
        if before is not None and before._stopped:
            before._writer.shutdown(wait=True)
            before._pool.shutdown(wait=True)
        try:
            found = self._found()
        except OSError as e:
            logger.error("stream spool: %s could not be read (%s): what it holds waits for the "
                         "next start", self._spool, e)
            return
        if not found:
            return
        with self._lock:
            for _, track_id, rank, size in sorted(found):
                if track_id in self._spooled or track_id == self._running:
                    continue
                self._spooled[track_id] = (rank, size)
                self._spool_bytes += size
                if not self._stopped:
                    self._jobs[track_id] = self._pool.submit(self._run, track_id)
        logger.info("stream spool: %d stream(s) from before the start queued for analysis",
                    len(found))

    def _found(self) -> list:
        """(spooled at, track, material rank, bytes) of each whole pair in the
        spool; what is not a whole pair removed."""
        import provenance
        if not self._spool.is_dir():
            return []
        found = []
        for path in self._spool.iterdir():
            try:
                name = path.name
                if name.endswith(_PART):
                    path.unlink(missing_ok=True)
                    continue
                stem, suffix = os.path.splitext(name)
                if suffix not in (_AUDIO, _RECORD) or not _is_uuid(stem):
                    continue            # not the enricher's
                other = self._path(stem, _AUDIO if suffix == _RECORD else _RECORD)
                if not other.exists():
                    if path.exists():
                        logger.info("stream spool: %s has no pair, removed", name)
                        path.unlink()
                elif suffix == _RECORD:
                    try:
                        record = json.loads(path.read_bytes())
                        if not [float(n) for n in record["lengths"]]:
                            raise ValueError("no attested length")
                        found.append((float(record["spooled_at"]), stem, provenance.material_rank(
                            str(record["provider_id"]), bool(record["lossless"])),
                            other.stat().st_size))
                    except (ValueError, KeyError, TypeError) as e:
                        logger.warning("stream spool: %s does not read (%s), removed", name, e)
                        path.unlink()
                        other.unlink(missing_ok=True)
            except OSError as e:
                logger.error("stream spool: %s could not be read (%s): left as it is", path.name, e)
        return found

    # ---- worker ----------------------------------------------------------
    def _run(self, track_id: str) -> None:
        """A spooled stream's job. The whole of it runs on the accelerator's
        turn — the pair is read, decoded and fingerprinted there too — so a
        job that waits holds neither its bytes nor its models. The pair goes
        at its job's end — analysed, skipped by a gate or failed: a failure is
        not tried again from the spool, the track's next stream tries again
        (enrichment is idempotent); the node stopping before the analysis
        began keeps it for the next start."""
        from device import ForwardCut, cut_forwards
        spooled = cut = None
        try:
            with self._accelerator() as held:
                if not held:
                    return
                with self._lock:
                    spooled = self._spooled.pop(track_id, (None, 0))
                    self._running_size = spooled[1]
                    self._running = track_id
                try:
                    with cut_forwards(_music_plays):
                        self._analyse(track_id)
                except ForwardCut:
                    cut = spooled
                finally:
                    for suffix in () if cut else (_RECORD, _AUDIO):
                        try:
                            self._path(track_id, suffix).unlink(missing_ok=True)
                        except OSError as e:
                            logger.error("stream spool: %s%s could not be removed (%s): the "
                                         "next start reads it again", track_id, suffix, e)
        except Exception:
            logger.exception("preview enrichment failed for %s", track_id)
        finally:
            if cut:
                logger.info("stream spool: %s's analysis stopped for the music; it goes again "
                            "after it", track_id)
            self._finished(track_id, cut)

    def _job_ended(self, track_id: str, again) -> None:
        # One step with the job's leaving the queue: a stream of the track
        # written meanwhile is a new pair with a job of its own (_write). A
        # job the music cut (`again`: its spool entry) is queued again in the
        # same step, its pair still in the spool and its bytes still counted
        # — no stream of the track can take its place unranked meanwhile —,
        # unless the worker stopped (the next start reads the spool) or a
        # stream of the track spooled while it ran has its own job
        if self._running == track_id:
            self._running = None
            if again is not None and not self._stopped and track_id not in self._spooled:
                self._spooled[track_id] = again
                self._jobs[track_id] = self._pool.submit(self._run, track_id)
            else:
                self._spool_bytes -= self._running_size

    def _analyse(self, track_id: str) -> None:
        audio = self._path(track_id, _AUDIO)
        try:
            record = json.loads(self._path(track_id, _RECORD).read_bytes())
            data = audio.read_bytes()
        except FileNotFoundError:
            logger.info("stream spool: %s is gone before its analysis", track_id)
            return
        except (ValueError, OSError) as e:
            logger.warning("stream spool: %s does not read (%s): not analysed", track_id, e)
            return
        # A pair the release before spooled names neither the item nor the revision
        self._enrich(track_id, data, audio, tuple(record["lengths"]), bool(record["lossless"]),
                     record["provider_id"], record.get("source_ref"), record.get("matcher_rev"))

    def _drained(self) -> None:
        if self._idle_unload and not self._stopped:
            self._idle_release()
        self._end_hold()

    def _idle_release(self) -> None:
        """While the models are kept, the queue's drain releases the
        instrument pair's singleton weights on the profiles that want them
        back — as a pass of the accelerator: the analysis run tags with the
        same pair, and a release under its batches would leave them without
        instruments. A busy accelerator puts the release after its passes; a
        job that came meanwhile takes it over. Given back when nothing holds
        it otherwise (model_cache's residency)."""
        import model_cache
        if not model_cache.kept() or not model_cache.resident("tagger"):
            return
        from device import call_when_idle, get_device, heavy_pass
        with heavy_pass("the preview's idle release", wait=False) as held:
            if not held:
                call_when_idle(self._idle_release)
                return
            with self._lock:
                if self._jobs:
                    return
            from instrument_tagger import release_instrument_tagger
            release_instrument_tagger(get_device())
            logger.info("preview enrich drained — instrument models released")

    def stop(self) -> None:
        super().stop()
        # A write already handed over is made: the spool keeps it for the
        # next start (or the next switch on), its job not queued
        self._writer.shutdown(wait=False)

    def _enrich(self, track_id: str, data: bytes, audio_path: Path, lengths: tuple,
                lossless: bool, provider_id: str, source_ref: Optional[str] = None,
                matcher_rev: Optional[int] = None) -> None:
        """The analysis of the spooled stream `audio_path`, whose bytes
        `data` were read for its decode; its address is fingerprinted where
        the file lies."""
        import librosa
        import provenance
        from config import settings
        from database import SessionLocal

        # Idempotent, per kind: what the track already holds of a kind —
        # an embedding with its segments, the features, the instruments (and
        # those only while the owner's switch says to make them) — is not
        # made again; a track holding all it may gain skips the decode + GPU
        # entirely. A phantom whose segments were imported and whose features
        # are not (the records' cutover deletes imported features) gains
        # them from its stream, which may be its one full listen. A
        # lossy-sourced analysis is as final as a lossless one: every
        # first-hand stream signs (sign_audio._SIGNABLE_SRC), and re-deriving
        # it from a later lossless fetch would only re-spend the GPU and
        # re-seal rows that peers may already hold.
        from sqlalchemy import text as sa_text
        from routers.settings import instruments_on
        with SessionLocal() as db:
            held = db.execute(sa_text("""
                SELECT EXISTS (SELECT 1 FROM tracks WHERE id = CAST(:t AS uuid)),
                       EXISTS (SELECT 1 FROM embeddings e
                                WHERE e.track_id = CAST(:t AS uuid)
                                  AND EXISTS (SELECT 1 FROM embedding_segments g
                                               WHERE g.embedding_id = e.id)),
                       EXISTS (SELECT 1 FROM audio_features WHERE track_id = CAST(:t AS uuid)),
                       EXISTS (SELECT 1 FROM track_instruments WHERE track_id = CAST(:t AS uuid))
            """), {"t": str(track_id)}).one()
            refused = provenance.refused_stream(db, track_id, provider_id, source_ref)
        if not held[0]:
            # The canon rewrote the track meanwhile (a merge, a rename): as a
            # streamed listen of a rewritten track is not written
            logger.info("preview enrich SKIP %s: the track is no longer in the catalogue", track_id)
            return
        kinds = tuple(kind for kind, lacking in (
            ("embeddings", not held[1]), ("audio_features", not held[2]),
            ("track_instruments", not held[3] and instruments_on())) if lacking)
        if not kinds:
            return
        if refused:
            logger.debug("preview enrich SKIP %s: this very item was found to be another title's "
                         "audio", track_id)
            return
        # A stream longer than this machine can hold now is not analysed: its
        # own decode bounds it (native rate and channels as float32, then
        # mono, then 48 kHz — analysis_pace.stream_fits, read off the bytes'
        # header before any decode), within what the models it would still
        # load, and those that may load beside it, leave
        import analysis_pace
        passes = ([analysis_pace.SONIC] if "embeddings" in kinds or "audio_features" in kinds
                  else []) + ([analysis_pace.INSTRUMENTS] if "track_instruments" in kinds else [])
        fits, need, room = analysis_pace.stream_fits(data, lengths, passes)
        if not fits:
            logger.info("preview enrich SKIP %s: its analysis would hold %.0f MiB, this machine "
                        "has room for %.0f now", track_id, need, room)
            return

        # Decode the spooled stream to 48k mono and take the SAME middle window
        # the scanner uses, so the embedding is comparable to owned tracks.
        audio, _ = librosa.load(io.BytesIO(data), sr=48000, mono=True)

        # Poison guard (before loading models / GPU work): the resolve held the
        # provider's LISTING to the catalog length; this holds the audio that
        # arrived to it, against every length the catalog attests. A listing
        # can lie (a mislabelled upload, a source with no length to check),
        # and features from the wrong audio would poison the shared pool with
        # no real-file analysis shielding this slot.
        actual = len(audio) / 48000.0
        if not any(same_recording(actual, want) for want in lengths):
            logger.warning(
                "preview enrich SKIP %s: fetched audio %.0fs vs catalog %s — "
                "not the recording, not enriching",
                track_id, actual, "/".join(f"{w:.0f}s" for w in lengths))
            return

        if actual < provenance.MIN_MATERIAL_SECONDS:
            logger.info("preview enrich SKIP %s: %.0fs of audio is under one grid window",
                        track_id, actual)
            return

        # Content-address the STREAMED bytes — the spool's file, as fetched —
        # before any model work: no fingerprint, or every kind it would make
        # already held here at a higher rank, or the audio of another title
        # held here (a refusal, kept with the commit), means nothing to save —
        # and nothing to spend GPU on.
        # Then each kind its material group already holds at a rank no lower
        # is not made (held_in_group, as the passes skip). The row commits on
        # its own; an analysis that then fails leaves a source nothing links
        # to, which the next registration reuses.
        with SessionLocal() as db:
            src_id = provenance.create_stream_source(
                db, track_id, audio_path, provider_id, lossless, kinds,
                lengths, source_ref, matcher_rev)
            if src_id is None:
                db.commit()
                return
            make = {k for k in kinds if not provenance.held_in_group(db, src_id, k)}
            db.commit()
        if not make:
            return

        # On the accelerator's turn already (_run)
        embedder, analyzer = self._models(sonic="embeddings" in make,
                                          tag="track_instruments" in make)
        # The same methodology as the owned files' passes, over the whole
        # streamed audio.
        feats = (analyzer.features_from_array(audio, sr=48000)
                 if "audio_features" in make else None)
        instruments = self._tag(analyzer, track_id, audio) if "track_instruments" in make else None
        # Balanced-grid segments from the full streamed audio; the track
        # vector is their normalized mean. A device out of memory for them is
        # no reason to lose the stream's other records — it may be the
        # track's one full listen: no embedding, as when the forward fails
        from device import DeviceFull
        try:
            computed = embedder._compute_segments(audio) if "embeddings" in make else None
        except DeviceFull as e:
            logger.error("preview enrich: no embedding for %s — %s", track_id, e)
            computed = None
        del audio

        from audio_analysis import save_features, save_instruments
        from embeddings import NotUnitVectors
        with SessionLocal() as db:
            # Each save decides the overwrite by material rank BEFORE writing
            # (provenance.outranked), so a preview never touches a real-file
            # analysis of any kind (segments included).
            saved = []
            if computed is not None:
                model = embedder._get_or_create_embedding_model(db)
                try:
                    if embedder._persist_analysis(db, track_id, model, *computed, src_id):
                        saved.append("embedding")
                except NotUnitVectors as e:
                    # This node's own CLAP went wrong: no embedding. The
                    # features and the instruments are not CLAP's and are
                    # saved, as when the forward fails — the stream may be
                    # the track's one full listen
                    logger.error("preview enrich: no embedding saved — %s", e)
            if feats and save_features(db, track_id, feats, src_id):
                saved.append("features")
            if instruments is not None and save_instruments(db, track_id, instruments, src_id):
                saved.append("instruments")
            db.commit()

        if saved:
            import library_counts
            import notary
            notary.wake("preview analysis")
            library_counts.moved()
        preview_events.ping()   # features committed → open album page re-fetches key·bpm
        logger.info("preview enriched %s (%s)", track_id, ", ".join(saved) or "nothing saved")

    @staticmethod
    def _tag(analyzer, track_id: str, audio) -> Optional[dict]:
        """The tagger's scores, or None when it failed on the stream — its
        sonic records are saved all the same."""
        try:
            return analyzer.ensemble.tag_full_track(audio)
        except Exception as e:
            logger.warning("preview instrument tagging failed for %s: %s", track_id, e)
            return None

    def _models(self, sonic: bool, tag: bool):
        # The process-wide models the passes use, loaded on first use (CLAP
        # for the segments — librosa needs no model — AST/PaSST for the
        # tagger) and again after a give-back; the generators keep none
        if self._embedder is None:
            from embeddings import AudioEmbeddingGenerator
            from audio_analysis import AudioAnalyzer
            self._embedder, self._analyzer = AudioEmbeddingGenerator(), AudioAnalyzer()
        if sonic:
            self._embedder.load_model()
        if tag:
            self._analyzer.load_model()
        return self._embedder, self._analyzer


class PreviewLyricsEnricher(_StreamWorker):
    """Fetch + embed LRCLIB lyrics for a streamed phantom track, keyed by track_id.

    Unlike the CLAP/feature enricher this is METADATA-derived: it matches on the
    phantom's MusicBrainz artist/title/album (+ duration as a hint), NOT on the
    streamed audio — so a wrong-recording stream cannot poison it, and it is NOT
    gated on a known duration (LRCLIB's search fallback covers MB-length-less
    tracks; an absent duration is just a weaker match hint). Populates track_lyrics
    AND its BGE-M3 lyrics embedding, so a streamed phantom becomes findable by the
    lyrics-similarity search and the AI assistant's get_lyrics. The text never
    travels; the vector stays on this node today (the owner decided on
    2026-12-11 that lyric vectors will travel without their text, B-401).
    Idempotent: skips a track that already has lyrics (or a recorded miss), and the
    embedding step no-ops on an already-embedded track — so replays don't re-hit
    LRCLIB or the GPU. A job is a track and its query, nothing of the stream,
    in two parts on two single workers: the fetch, at once — network and
    metadata, which the assistant's get_lyrics reads while the stream still
    plays (LISTEN-YIELD-1: the assistant never waits) — through lrclib.ask,
    the play's own ask, in the process's one pace to LRCLIB; then the embed, on the other, which waits for the
    music's stop as a stream's analysis does and serialises the BGE-M3
    passes. It spools nothing."""

    _model_set = ("text",)
    _why = "a stream's lyrics"

    def __init__(self) -> None:
        super().__init__("preview-lyrics")      # its pool: the embeds
        self._fetcher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview-lyrics-fetch")

    def submit(self, query) -> None:
        """Queue a streamed track's lyrics fetch+embed. No-ops without the identity
        LRCLIB needs (track_id + title + artist), or if already queued."""
        tid = getattr(query, "track_id", None)
        if not tid or not query.title or not query.artist:
            return
        tid = str(tid)
        with self._lock:
            if self._stopped or tid in self._jobs:
                return
            self._jobs[tid] = self._fetcher.submit(self._run, tid, query.title, query.artist,
                                                   query.album or None, query.duration)

    def _run(self, track_id: str, title: str, artist: str,
             album: Optional[str], duration: Optional[float]) -> None:
        """The fetch; a track whose stored lyrics wait for their embedding
        is handed on to the embed's worker, its job one from submit to the
        embed's end."""
        handed = False
        try:
            if self._fetch(track_id, title, artist, album, duration):
                with self._lock:
                    if not self._stopped:
                        self._jobs[track_id] = self._pool.submit(self._embed, track_id)
                        handed = True
        except Exception:
            logger.exception("preview lyrics enrichment failed for %s", track_id)
        finally:
            if not handed:
                self._finished(track_id)

    def _embed(self, track_id: str) -> None:
        try:
            self._embed_lyrics(track_id)
        except Exception:
            logger.exception("preview lyrics embedding failed for %s", track_id)
        finally:
            self._finished(track_id)

    def stop(self) -> None:
        # Stopped first, under the lock a submit reads it under: no fetch is
        # handed to the worker shut next. A fetch not begun is cancelled (its
        # end said by the stop's _end_cancelled); one under way ends by
        # itself and hands nothing on
        with self._lock:
            self._stopped = True
        self._fetcher.shutdown(wait=False, cancel_futures=True)
        super().stop()

    def _fetch(self, track_id: str, title: str, artist: str,
               album: Optional[str], duration: Optional[float]) -> bool:
        """The track's lyrics from LRCLIB, as a play asks them (lrclib.ask:
        stored unless it holds them or a recorded miss, one ask per track
        at a time with the play's own); whether lyrics it holds wait for
        their embedding."""
        import lrclib
        status = lrclib.ask(track_id, title, artist, album, duration)
        if status not in ("held", "synced", "plain"):
            return False   # instrumental / a miss / an error / LRCLIB's wait — nothing to embed
        # A node with no model keeps the text
        from hardware_profile import resolve as _hw
        return _hw().ml_available

    def _embed_lyrics(self, track_id: str) -> None:
        """Embed the stored lyrics (no-ops if already embedded, or if the
        text cleans to nothing / exceeds the junk-length cap) — a heavy pass
        of the accelerator like any text pass, after the music's stop."""
        import uuid as _uuid
        from lyrics_embeddings import generate_lyrics_embeddings
        from device import cut_forwards
        with self._accelerator() as held:
            if held:            # else the node or the worker stops
                # A play cuts its forward (B-417): the lyric stays unembedded,
                # for the background's lyrics step
                with cut_forwards(_music_plays):
                    generate_lyrics_embeddings(track_ids=[_uuid.UUID(track_id)])


def _music_plays() -> bool:
    """A stream's job's forwards stop for the music alone: its turn waits
    for nothing else (never the quiet hours, Q2), and a node's stop lets a
    job begun run to its end."""
    from desktop.p2p import load_meter
    return load_meter.listening.active


def _end_cancelled(enricher) -> None:
    """The jobs a stop cancelled before they ran never reach their `_run`'s
    end: theirs is said here, so the queue drains and its models' hold ends
    (the streaming library switched off leaves the process running)."""
    with enricher._lock:
        cancelled = [tid for tid, job in enricher._jobs.items() if job.cancelled()]
    for tid in cancelled:
        enricher._finished(tid)


# spool folder -> the enricher that owns it now; a stopped one nothing else
# refers to has nothing left to hand over
_owners: "weakref.WeakValueDictionary" = weakref.WeakValueDictionary()


def _logged(fn, *args) -> None:
    """A spool writer's job: what fails is said — no one reads its future."""
    try:
        fn(*args)
    except Exception:
        logger.exception("stream spool: %s failed", fn.__name__)


def _is_uuid(name: str) -> bool:
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _write_own(path: Path, data: bytes) -> None:
    """`data` into a new file only the node's user reads (0600 where the
    runtime sets modes)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
