"""
Audio embeddings using the CLAP model (laion/clap-htsat-unfused, 512-d), and
the sonic pass that makes them.

Uses the analysis source media file (is_analysis_source=TRUE) for each track.
Per track: the track-level embedding (search vector; becomes the materialized
mean of segments after the Stage-2b flip) + windowed segment embeddings on
the canonical 10s grid (embedding_segments).

The sonic pass (AudioEmbeddingGenerator.sonic_pass, 2026-11-11) is the first
of a node's two analysis passes: one decode a track, the fingerprint, the
segments and the features (librosa, audio_analysis.AudioAnalyzer.
features_from_array) — every profile with the ML stack runs it. The
instrument pass (audio_analysis) follows it behind the owner's switch.
"""

import logging
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

import librosa
import numpy as np
import torch
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session
from tqdm import tqdm

import analysis_pace
import model_cache
import provenance
from analysis_pace import PENDING_SQL, SOURCE_FILES_SQL
from audio_analysis import (Refused, TrackTooLong, decode_as_read, load_full_track_48k, no_address,
                            refuse, still_as_read)
from config import settings
from database import get_db_context
from device import DeviceFull, ForwardCut
from desktop.sync_client import UNIT_NORM, is_unit
from models import Embedding, EmbeddingModel, Track, MediaFile
from uuid_utils import embedding_model_uuid


logger = logging.getLogger(__name__)

# A track of a decode given up at a wait for the music (sonic_pass): neither
# a failure nor a track — its batch is decoded again after the wait
_ABANDONED = object()


# ── Canonical segment grid ──────────────────────────────────────────────────
# Window i covers [i*10s, i*10s+10s) from the track start. Every sampling
# density (balanced default, full research grid, "deepen this artist") writes
# a compatible, top-uppable SUBSET of this one grid — an absent index always
# means "not analyzed", which the done-predicates rely on.

WINDOW_SECONDS = 10

# Methodology version stamped on embeddings rows and carried through P2P sync
# (peers re-pull rows whose version is older than the source's):
#   1 — random 10s crop of the middle 30s (CLAP rand_trunc)
#   2 — normalized mean of canonical-grid segment embeddings (2026-07-05)
EMBEDDING_ANALYSIS_VERSION = 2


def balanced_k(duration_seconds: float) -> int:
    """Windows needed for a portrait within 0.99 cosine of the full-grid
    centroid for >=99% of tracks — measured on a 303-track stratified
    experiment 2026-07-04 (constant-concentration and variance-adaptive
    strategies both measured worse at equal cost)."""
    if duration_seconds <= 480:
        return 12
    if duration_seconds <= 1200:
        return 16
    return 24


def segment_grid_indices(duration_seconds: float, full: bool = False) -> list:
    """Evenly spaced canonical-grid indices (first window at the track start,
    last at the end); the whole grid when full=True."""
    n = max(1, int(duration_seconds) // WINDOW_SECONDS)
    if full:
        return list(range(n))
    k = balanced_k(duration_seconds)
    return np.unique(np.linspace(0, n - 1, min(k, n)).round().astype(int)).tolist()


# The devices whose CLAP forward of a track's windows ran out of memory: said
# once a process, at a warning
_one_window_at_a_time: set = set()


# On MPS a query's tokens are padded up to the first of these: the backend keeps
# the graphs of every shape a forward has had on the host heap until the process
# ends, ~5 MB a length for this text tower (a query of each length from 1 to 77
# words was 74 shapes: 371 MB), so a query meets a closed set of shapes — the
# encoder of the text embeddings has the same reason (text_embedder._rungs). The
# attention mask leaves the vector as it was: 0.9999 and over from the
# unpadded one. The last rung is the tower's own limit (512 tokens; its position
# table ends at 514): a longer query is not padded, and the tower cannot take it.
_QUERY_RUNGS = (16, 32, 64, 128, 256, 512)


def _padded_to_rung(inputs, pad_token_id: int) -> dict:
    """The tokenizer's output for one text, padded AFTER it to the first of
    _QUERY_RUNGS at or above its length: the tokenizer keeps its settings for
    every caller (the Discovery blocks of one search meet on one processor)."""
    length = inputs["input_ids"].shape[1]
    pad = next((r for r in _QUERY_RUNGS if r >= length), length) - length
    return {k: torch.nn.functional.pad(v, (0, pad), value=pad_token_id if k == "input_ids" else 0)
            for k, v in inputs.items()}


def newest_file_id(db: Session) -> int:
    """The newest media_files row: what a sonic pass that reads its queue
    now has seen."""
    return int(db.execute(sa_text("SELECT COALESCE(max(id), 0) FROM media_files")).scalar())


def sonic_work_since(db: Session, file_id: int, track_ids: Optional[list] = None,
                     longest: float = float("inf"), attempted: Optional[set] = None) -> bool:
    """Whether a file newer than `file_id` waits for the sonic pass — a scan
    added it after the pass read its queue — among `track_ids` when the run
    is scoped to them. The instrument pass asks at each of its batch seams
    and gives way: the sonic pass of any track goes before the instruments of
    any track. A file the pass has seen and could not analyse stays pending
    without calling it back (`attempted`, those the run's sonic pass took),
    nor does one longer than the pass may take (`longest`). At the instrument
    pass's end the run asks it of every file, `file_id` 0: that pass's
    registration of a file can show its received embedding or features to be
    another recording's (provenance.file_material_sql)."""
    scope = "" if track_ids is None else " AND p.track_id = ANY(:track_ids)"
    if attempted is not None:
        scope += " AND p.media_file_id <> ALL(CAST(:attempted AS integer[]))"
    return bool(db.execute(sa_text(
        f"SELECT EXISTS (SELECT 1 FROM ({PENDING_SQL}) p WHERE p.media_file_id > :since{scope}"
        f"{analysis_pace.within_reach_sql('p')})"),
        {"since": file_id, "min_seconds": provenance.MIN_MATERIAL_SECONDS,
         "reanalyze": provenance.reanalyze_imported(), "track_ids": track_ids,
         "longest": longest, "attempted": sorted(attempted or ())}).scalar())


class NotUnitVectors(ValueError):
    """An analysis this node made whose segments or portrait are not unit
    vectors — what the import gate of every peer refuses, and the derived
    scores assume. The embedding is not saved; the track's other kinds
    (features, instruments) are not CLAP's, and are saved as they are when
    CLAP fails in any other way."""


class AudioEmbeddingGenerator:
    """Generate audio embeddings using CLAP model on GPU."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        batch_size: Optional[int] = None,
        device: Optional[str] = None,
    ):
        self.model_name = model_name or settings.embedding_model
        self.batch_size = batch_size or settings.embedding_batch_size
        self.sample_rate = 48000  # CLAP expects 48kHz

        from device import get_device
        self.device = device or get_device()
        if self.device == "cpu":
            logger.warning("No GPU accelerator detected, using CPU (will be slow)")

    # No generator keeps a model of its own: the module's cache is its one
    # owner, which model_cache's give-back empties — a reference kept here
    # would keep the weights through it (MODELS-RUN-1, B-195). Each use reads
    # the cache, which loads the model again after a give-back.
    def clap(self):
        """(processor, model): the process-wide CLAP, loaded if it is not."""
        get_clap_model = model_cache.model_module("clap_model").get_clap_model
        return get_clap_model(self.model_name, self.device)

    def load_model(self):
        self.clap()

    def model_loaded(self) -> bool:
        return model_cache.model_module("clap_model").loaded(self.model_name, self.device)

    def text_to_embedding(self, text: str) -> np.ndarray:
        """
        Encode text to a 512d embedding using CLAP's text encoder.

        The resulting vector lives in the same space as audio embeddings,
        enabling text-to-audio similarity search.

        Args:
            text: Natural language description (e.g. "slow emotional blues").

        Returns:
            L2-normalized numpy array of shape (512,).
        """
        from device import autocast, cast_inputs
        processor, model = self.clap()
        model_cache.commit_for_forward("clap", self.device, 0)

        inputs = processor(text=[text], return_tensors="pt", padding=True)
        if self.device == "mps":
            inputs = _padded_to_rung(inputs, processor.tokenizer.pad_token_id)
        inputs = cast_inputs(inputs, model.dtype)
        inputs = {k: v.to(self.device) for k, v in inputs.items()}

        with torch.no_grad(), autocast(self.device):
            text_features = model.get_text_features(**inputs)

        # L2 normalize in fp32 — normalization on fp16 saturates near zero
        text_features = torch.nn.functional.normalize(text_features.float(), p=2, dim=1)

        return text_features[0].cpu().numpy()

    def _load_audio(self, file_path: str, cue_start: Optional[float] = None,
                    cue_end: Optional[float] = None,
                    duration_seconds: Optional[float] = None,
                    max_seconds: Optional[float] = None) -> np.ndarray:
        """Load the WHOLE track at 48kHz mono (shared scanner decode path) —
        segments cover the full canonical grid; the track-level vector's
        middle window is sliced from the same array. For a CUE slice the
        bounded decode IS the track, so the grid stays array-relative. A
        decode past `max_seconds` raises TrackTooLong."""
        return load_full_track_48k(file_path, cue_start, cue_end, duration_seconds, max_seconds)

    def _generate_batch_embeddings(
        self, audio_arrays: List[np.ndarray]
    ) -> Optional[np.ndarray]:
        """L2-normalized embeddings of one track's windows, or None when the
        forward fails. One forward for them all; out of device memory, as the
        text encoder does (text_embedder._encode_on), the cache is freed and
        the windows go one at a time — the same vectors to the kernels'
        rounding, each window being its own in CLAP's eval forward. A window that does not fit alone is
        asked again as one window of silence: that fitting, the track fails
        alone (None) and the pass goes on; not fitting, the device is full,
        which every later track would meet the same: DeviceFull, and the
        pass stops there (B-17)."""
        from device import empty_cache
        vectors, full = self._forward(audio_arrays)
        if full is None:
            return vectors
        empty_cache(self.device)
        if len(audio_arrays) > 1:
            (logger.debug if self.device in _one_window_at_a_time else logger.warning)(
                "CLAP out of memory on %s at %d windows a forward: such a track goes one window "
                "at a time", self.device, len(audio_arrays))
            _one_window_at_a_time.add(self.device)
            rows = []
            for window in audio_arrays:
                one, full = self._forward([window])
                if one is None:
                    break
                rows.append(one[0])
            else:
                return np.stack(rows)
            if full is None:
                return None
            empty_cache(self.device)
        _, still = self._forward([np.zeros(self.sample_rate * WINDOW_SECONDS, dtype=np.float32)])
        if still is not None:
            empty_cache(self.device)
            raise DeviceFull(f"CLAP out of memory on {self.device}: {still}")
        logger.error(f"CLAP: a window of a track does not fit on {self.device} now — {full}")
        return None

    def _forward(self, audio_arrays: List[np.ndarray]):
        """(the vectors, None); (None, None) when the forward failed (said
        here); (None, why) when the device ran out of memory. The words only:
        the exception's traceback holds the tensors the try allocated, which
        a retry needs freed."""
        from device import autocast, cast_inputs, out_of_memory
        try:
            processor, model = self.clap()
            model_cache.commit_for_forward("clap", self.device, len(audio_arrays))
            inputs = processor(
                audio=audio_arrays,
                sampling_rate=self.sample_rate,
                return_tensors="pt",
                padding=True,
            )
            inputs = cast_inputs(inputs, model.dtype)
            inputs = {k: v.to(self.device) for k, v in inputs.items()}

            with torch.no_grad(), autocast(self.device):
                embeddings = model.get_audio_features(**inputs)

            # Diagnostic: report dtype + pre-normalize stats on first NaN to
            # distinguish fp16 attention overflow (post-encoder inf/NaN) from
            # actual model output failure.
            pre_nan = torch.isnan(embeddings).any().item()
            pre_inf = torch.isinf(embeddings).any().item()

            # L2 normalize in fp32 — fp16 norm saturates and loses precision
            embeddings = torch.nn.functional.normalize(embeddings.float(), p=2, dim=1)

            result = embeddings.cpu().numpy()

            if np.isnan(result).any():
                logger.error(
                    "NaN detected in embeddings (model_dtype=%s, pre_norm_nan=%s, pre_norm_inf=%s, batch=%d)",
                    model.dtype, pre_nan, pre_inf, len(audio_arrays),
                )
                return None, None

            return result, None

        except Exception as e:
            full = out_of_memory(e)
            if full is None:
                logger.error(f"Embedding generation failed: {e}")
            return None, full

    def _get_or_create_embedding_model(self, db: Session) -> EmbeddingModel:
        """Get existing embedding model record or create one (deterministic UUID PK)."""
        mid = embedding_model_uuid(self.model_name)
        em = db.query(EmbeddingModel).filter(EmbeddingModel.id == mid).first()
        if not em:
            em = EmbeddingModel(
                id=mid,
                name=self.model_name,
                description=f"CLAP audio embedding model ({settings.embedding_dimension}d)",
                dimension=settings.embedding_dimension,
            )
            db.add(em)
            # Committed at once: the run gives way at its seams
            # (device.give_way), and another pass inserting the same id would
            # wait for this transaction while this one waits for that pass
            db.commit()
            logger.info(f"Created embedding model record: {self.model_name}")
        return em

    def _compute_segments(self, audio_full: np.ndarray):
        """Balanced-grid segment embeddings for one track from its already
        decoded audio; windows of one track are encoded as one batch. Pure
        compute, no DB. Returns (indices, vectors, normalized mean) — the
        mean is the track-level portrait — or None on failure; DeviceFull
        where the device is full (_generate_batch_embeddings)."""
        duration = len(audio_full) / self.sample_rate
        idxs = segment_grid_indices(duration)
        step = self.sample_rate * WINDOW_SECONDS
        windows = [audio_full[i * step:(i + 1) * step] for i in idxs]
        vecs = self._generate_batch_embeddings(windows)
        if vecs is None:
            return None
        mean = vecs.mean(axis=0)
        return idxs, vecs, mean / np.linalg.norm(mean)

    def _persist_analysis(
        self, db: Session, track_id, model: EmbeddingModel,
        idxs, vecs, portrait: np.ndarray,
        analysis_source_id: Optional[int],
    ) -> bool:
        """Upsert the track's embedding row and REPLACE its segments, in one
        transaction unit. The overwrite decision happens before anything is
        written, by provenance.outranked — material rank first (own file >
        lossless stream > lossy stream; imported and unlinked legacy rows
        rank below everything), source quality between copies of one
        material — so a lower-ranked pass (e.g. a stream preview racing an
        owned scan) can no longer clobber segments while the mean survives,
        and the track's elected file replaces the analysis of another
        material, of whatever quality, rather than being analysed and
        refused on every run. The source row describes the copy
        (provider_id, bit_depth and is_lossless are its claims).
        Replaced segments are deleted, not updated: fresh rows are unsigned by
        construction, which is the seal-invalidation model for segments.
        Returns False when the existing row outranks the incoming analysis.
        A portrait without its segments (the legacy mean) outranks nothing,
        as it holds nothing (provenance.held_in_group): whatever copy made
        it, the pass that makes segments replaces it.

        This is where every vector this node computed is written, the sonic
        pass's and a stream's alike, so here they are held to the band the
        import gate holds a peer's to (sync_client.is_unit — the gate's own
        function, so the two cannot differ): NotUnitVectors, before anything
        is written, when a segment or the portrait of an analysis that would
        be saved is outside it — one the rank declines is not saved, and
        not checked. The encoder normalizes, so that is a fault of this
        node's model or code — and without the check its bundles would be
        sealed, served, and refused by every peer."""
        existing = db.execute(sa_text("""
            SELECT e.analysis_source_id,
                   EXISTS (SELECT 1 FROM embedding_segments g WHERE g.embedding_id = e.id) AS whole
              FROM embeddings e
             WHERE e.track_id = :tid AND e.model_id = :mid
        """), {"tid": str(track_id), "mid": str(model.id)}).first()
        if existing and existing.whole and provenance.outranked(
                db, existing.analysis_source_id, analysis_source_id):
            return False

        segments = [v.tolist() for v in vecs]
        mean = portrait.tolist()
        if not (is_unit(mean) and all(is_unit(s) for s in segments)):
            norms = [float(np.linalg.norm(np.asarray(s, dtype=np.float64))) for s in segments]
            raise NotUnitVectors(
                f"the analysis of track {track_id} is not unit vectors: segment norms "
                f"{min(norms):.6g}..{max(norms):.6g}, portrait "
                f"{float(np.linalg.norm(np.asarray(mean, dtype=np.float64))):.6g} "
                f"(a unit vector is {UNIT_NORM[0]}..{UNIT_NORM[1]}); model {model.name}")

        eid = db.execute(sa_text("""
            INSERT INTO embeddings (track_id, model_id, vector,
                                    analysis_source_id, analysis_version)
            VALUES (:tid, :mid, CAST(:vec AS vector), :sid, :ver)
            ON CONFLICT (track_id, model_id) DO UPDATE
               SET vector = EXCLUDED.vector,
                   analysis_source_id = EXCLUDED.analysis_source_id,
                   analysis_version = EXCLUDED.analysis_version,
                   updated_at = CURRENT_TIMESTAMP
            RETURNING id
        """), {"tid": str(track_id), "mid": str(model.id),
               "vec": str(mean), "sid": analysis_source_id,
               "ver": EMBEDDING_ANALYSIS_VERSION}).scalar()
        # A peer's grid of another model, held by nobody
        # (sync_queries.HELD_EMBEDDING), goes as this node's own lands, as an
        # import's does (sync_client._write_bundle)
        db.execute(sa_text("""
            DELETE FROM embeddings e USING analysis_sources s
             WHERE e.track_id = :tid AND e.model_id <> :mid
               AND s.id = e.analysis_source_id AND s.imported
        """), {"tid": str(track_id), "mid": str(model.id)})
        db.execute(sa_text(
            "DELETE FROM embedding_segments WHERE embedding_id = :eid"),
            {"eid": eid})
        # One statement: the trigger that keeps the bundle's zero-shot scores
        # (zero_shot_scores_refresh) recomputes it once per INSERT
        db.execute(sa_text("""
            INSERT INTO embedding_segments (embedding_id, segment_index, vector)
            SELECT :eid, s.idx, CAST(s.vec AS vector)
              FROM unnest(CAST(:idxs AS smallint[]), CAST(:vecs AS text[])) AS s(idx, vec)
        """), {"eid": eid, "idxs": [int(i) for i in idxs],
               "vecs": [str(s) for s in segments]})
        return True

    def sonic_pass(self, limit: Optional[int] = None, order_by_date: bool = False,
                   max_duration_seconds: Optional[int] = None, track_ids: Optional[list] = None,
                   worker_id: Optional[int] = None, worker_count: Optional[int] = None,
                   cancel_flag=None, force: bool = False, on_batch=None,
                   attempted: Optional[set] = None, end_batch=None) -> Dict[str, int]:
        """The sonic pass over the tracks whose embedding or features are
        pending (PENDING_SQL): the registration of the track's analysis-
        source file (the fingerprint, once per file), one decode, then what
        the track lacks of its two records — the balanced-grid segments with
        their mean portrait (CLAP; the database derives the zero-shot scores
        from the segments) and the features (librosa) — each skipped when
        the file's material group already holds it at a rank no lower
        (provenance.held_in_group), each saved by the rank. The instrument
        pass (audio_analysis) is the other pass, after this one.

        Args:
            limit: Maximum number of tracks to process.
            order_by_date: If True, process newest tracks first.
            max_duration_seconds: Maximum duration in seconds.
            track_ids: If provided, only process these track IDs.
            worker_id: Worker index (0-based) for parallel processing.
            worker_count: Total number of workers for parallel processing.
            cancel_flag: Asked before every batch; True ends the pass there.
            force: Re-analyse every analysis-source track regardless of state.
            on_batch: Called with (tracks done, tracks queued) after each batch.
            attempted: media_files ids this run's earlier sonic pass took
                already — left out, and every file this one takes, or leaves
                out as too long, is added: a pass that comes back for the
                files a scan added, or the instrument pass registered, tries
                nothing twice.
            end_batch: `end_batch(worked)`, asked before each track a batch
                works on with how many of it were worked, never waiting: True
                ends the batch there (B-295), and the seam (`cancel_flag`,
                which must wait for or end on every reason it reads) is asked
                at once. Nothing made is thrown away: of the rest, a track
                whose features alone were to be made is saved, the features
                of one that waits for CLAP are saved and it goes first after
                the seam for its embedding alone (the two records are two
                needs, PENDING_SQL), decoded again; the batch decoded ahead is
                planned again at its turn. Such a track is a success whatever
                its forward does after: its features are this pass's record;
                a decode of it that fails or is refused after the cut counts
                as any such decode.

        Returns:
            processed, success (a record saved), failed, skipped (nothing to
            make: the group holds it, or a better copy's records stand),
            embeddings and features (the records saved), too_long — the
            tracks left for want of memory, by their known length, not
            processed —, outran_tags — those whose decode went past what this
            machine holds though their tags say less, or nothing —, and
            not_unit — the tracks whose embedding was not saved because the
            vectors computed for it were not unit vectors (NotUnitVectors).
            Such a track is
            counted as any track whose CLAP forward failed: a success when
            its features were saved, failed when nothing was. `stopped`, the
            words, where the device was full: that track and those after it
            are not processed.
        """
        import time
        import notary
        from audio_analysis import AudioAnalyzer, save_features

        provenance.require_fingerprinter()
        stats = {"processed": 0, "success": 0, "failed": 0, "skipped": 0,
                 "embeddings": 0, "features": 0, "too_long": 0, "outran_tags": 0, "not_unit": 0,
                 "refused": 0}
        start_time = time.time()
        if not force:
            # A failed look costs only the work it would have saved: the
            # pass analyses what stays pending, as before.
            try:
                provenance.relink_returned_files(track_ids, cancel_check=cancel_flag)
            except Exception as e:
                logger.error(f"Re-link before the pass failed: {e}", exc_info=True)

        with get_db_context() as db:
            embedding_model = self._get_or_create_embedding_model(db)

            query_sql = SOURCE_FILES_SQL if force else PENDING_SQL
            params = {"min_seconds": provenance.MIN_MATERIAL_SECONDS,
                      "reanalyze": provenance.reanalyze_imported()}

            if track_ids is not None:
                query_sql += " AND q.track_id = ANY(:track_ids)"
                params["track_ids"] = track_ids
            if attempted is not None:
                query_sql += " AND q.media_file_id <> ALL(CAST(:attempted AS integer[]))"
                params["attempted"] = sorted(attempted)

            # A track longer than this machine can hold now is left out by
            # its known duration (analysis_pace.longest_track_seconds), and
            # counted: the decode and its resample grow with its length. It
            # waits for free memory; what it needs, the run and the Library
            # screen say (analysis_pace.waiting)
            params["longest"] = analysis_pace.longest_track_seconds([analysis_pace.SONIC])
            beyond = db.execute(sa_text(
                f"SELECT b.media_file_id FROM ({query_sql}{analysis_pace.beyond_reach_sql('q')}) b"),
                params).scalars().all()
            stats["too_long"] = len(beyond)
            if stats["too_long"]:
                logger.info(f"Sonic pass: {stats['too_long']} track(s) wait for free memory — this "
                            f"machine can hold one of {params['longest'] / 60:.0f} min now")
            query_sql += analysis_pace.within_reach_sql("q")

            # Gaps first: a track missing a record beats an upgrade
            # (stream→owned, better rip, imported→first-hand) — coverage
            # before recomputation.
            if order_by_date:
                query_sql += " ORDER BY q.gap DESC, q.file_modified_at DESC NULLS LAST"
            else:
                query_sql += " ORDER BY q.gap DESC, q.track_id"

            if limit:
                query_sql += f" LIMIT {limit}"

            rows = db.execute(sa_text(query_sql), params).fetchall()
            total = len(rows)
            if attempted is not None:
                attempted.update(beyond, (r.media_file_id for r in rows))

            if total == 0:
                (logger.debug if track_ids is not None else logger.info)(
                    "No tracks pending the sonic pass")
                return stats

            # CLAP is loaded by the first batch that embeds (below), after
            # the seam's wait for the music — never at the pass's start, where
            # a run begun while HQPlayer plays would load it only to give it
            # back at that wait; a pass that makes features alone loads none
            analyzer = AudioAnalyzer(device=self.device)

            logger.info(f"Sonic pass: {total} tracks (batch_size={self.batch_size})")
            if max_duration_seconds:
                logger.info(f"Time limit: {max_duration_seconds} seconds ({max_duration_seconds/60:.1f} minutes)")

            # --- Pipelined batch processing ---
            # A batch is registered first (the fingerprint, once per file) and
            # what its group already holds is left out; then CPU threads
            # decode it, and run librosa where its features are to be made,
            # while the accelerator encodes the batch before it.
            def _next(beside=False):
                """The batch at the queue's head, planned: (its rows, what of
                them to decode, the outcomes of the others, the longest track
                it may decode) — the outcomes are counted with the batch, when
                it is taken. What this machine holds is read again here: a
                model loaded beside the pass since the queue was read (a
                search's text encoder, the translator) leaves less room, and
                CLAP, once loaded, is resident and no more to reserve. So much
                of the batch is taken as fits together, the rest stays at the
                head, and a track with no room alone is left (too_long).
                Planned `beside` a batch at work it has the room that one
                leaves: not fitting whole, it stays where it is — None, as at
                the queue's end — to be planned once the other's audio is
                gone."""
                if not pending:
                    return None
                longest = analysis_pace.longest_track_seconds([analysis_pace.SONIC])
                batch_rows, over, rest = analysis_pace.held_together(pending[0], longest)
                if beside and (over or rest):
                    return None
                pending.popleft()
                if rest:
                    pending.appendleft(rest)
                stats["too_long"] += len(over)
                todo, outcomes = [], []
                for row in batch_rows:
                    planned = self._plan_track(db, row, embedding_model, force, params["reanalyze"])
                    if not isinstance(planned, str) and row.media_file_id in described:
                        # its features saved where a batch ended at it: the
                        # embedding alone is left — under `force` too
                        planned = (*planned[:3], False) if planned[2] else "success"
                    if isinstance(planned, str):
                        outcomes.append(planned)
                    else:
                        todo.append(planned)
                return batch_rows, todo, outcomes, longest

            # librosa runs beside the decodes and the accelerator: at most the
            # profile's prefetch workers at once, as the features stage ran it
            # (2 on lite — a Pi's four cores also carry the torch threads)
            import hardware_profile
            from hardware_profile import resolve as _hw
            librosa_slots = threading.BoundedSemaphore(_hw().prefetch_workers)

            def _load_one(item, longest, abandon):
                if abandon.is_set():
                    return item, _ABANDONED, None
                row, _src, _embed, describe = item
                local_path = settings.translate_to_local_path(row.file_path)
                try:
                    audio = decode_as_read(row, local_path, lambda: self._load_audio(
                        local_path, row.cue_start_seconds, row.cue_end_seconds,
                        row.duration_seconds, longest))
                except TrackTooLong as e:
                    logger.info(f"Sonic pass: {e}, more than its tags say and than there is memory "
                                f"for now — left")
                    return item, TrackTooLong, None
                except Refused as e:
                    return item, e, None
                except Exception as e:
                    logger.error(f"Failed to load audio {local_path}: {e}")
                    return item, None, None
                features = None
                if abandon.is_set():
                    return item, _ABANDONED, None
                if audio is not None and describe:
                    try:
                        with librosa_slots:
                            features = analyzer.features_from_array(audio, self.sample_rate)
                    except Exception as e:
                        logger.error(f"librosa failed for {row.track_id}: {e}")
                return item, audio, features

            def _load_batch(todo, longest, abandon):
                """Decode a batch in the I/O pool: (loaded, failed count, the
                count of those stopped past `longest`, the refused (row, why),
                when the decode began and ended). Once `abandon` is set no
                track of it begins."""
                began = time.monotonic()
                loaded, refused = [], []
                failed = outran = 0
                futures = [io_pool.submit(_load_one, item, longest, abandon) for item in todo]
                for future in as_completed(futures):
                    item, audio, features = future.result()
                    if audio is _ABANDONED:
                        continue        # the batch is decoded again after the wait
                    if audio is TrackTooLong:
                        outran += 1
                    elif isinstance(audio, Exception):
                        refused.append((item[0], audio, item[1]))
                    elif audio is not None:
                        loaded.append((item, audio, features))
                    else:
                        failed += 1
                        logger.warning(f"Skipping track {item[0].track_id}: audio load failed")
                return loaded, failed, outran, refused, began, time.monotonic()

            # Split into batch slices — bounded by BOTH row count and total
            # audio duration: whole tracks are held decoded in RAM per batch,
            # and a batch of Schulze-length pieces would be gigabytes.
            # CLAP loads at the first batch that embeds, after the batches
            # are cut: the budget leaves room for it while it is not loaded, as
            # the instrument pass's does for the tagger — whatever the queue
            # says, for a track's registration may find its embedding to make
            # (_plan_track)
            from device import audio_batch_budget_seconds
            batch_budget_seconds = audio_batch_budget_seconds(
                reserve_gb=0.0 if analysis_pace.resident("clap") else analysis_pace.model_gb("clap"))
            batch_slices, cur, cur_seconds = [], [], 0.0
            for row in rows:
                dur = analysis_pace.audio_seconds(row)
                if cur and (len(cur) >= self.batch_size
                            or cur_seconds + dur > batch_budget_seconds):
                    batch_slices.append(cur)
                    cur, cur_seconds = [], 0.0
                cur.append(row)
                cur_seconds += dur
            if cur:
                batch_slices.append(cur)

            # Persistent I/O thread pool. Each worker is a whole ffmpeg
            # subprocess and librosa — 16 of them saturate a 24-core dev box
            # but thrash a 4-core laptop, so the size comes from the profile.
            io_pool = ThreadPoolExecutor(max_workers=_hw().io_workers)
            # Prefetch pool runs _load_batch in background
            prefetch_pool = ThreadPoolExecutor(max_workers=1)

            def _decode(todo, longest):
                abandon = threading.Event()
                return prefetch_pool.submit(_load_batch, todo, longest, abandon), abandon

            # A wait for the music at the seam (the run's, LISTEN-YIELD-1)
            # gives the batch decoded ahead back with the models — up to the
            # device's whole batch budget of audio: its tracks not yet begun
            # are not decoded, what was is dropped, and it is decoded again
            # after the wait, its registrations standing (MODELS-RUN-1, Q2)
            dropped = []

            def _at_wait(waiting):
                nonlocal prefetch_future
                if waiting and prefetch_future is not None:
                    prefetch_abandon.set()
                    prefetch_future.cancel()
                    prefetch_future = None
                    dropped.append(True)

            from desktop.p2p import load_meter
            prefetch_future = None
            pending = deque(batch_slices)
            # The media files whose features were saved where a batch ended
            # at them (end_batch): planned again, they make the embedding alone
            described = set()
            pbar = tqdm(total=total, desc="Sonic pass", unit="track")
            try:
                # Pre-submit first batch loading; its registrations commit
                # first, so the seam below holds no open write
                batch_began = time.monotonic()
                share = hardware_profile.thread_share()
                batch = _next()
                db.commit()
                prefetch_future, prefetch_abandon = _decode(batch[1], batch[3])

                while batch is not None:
                    current, planned, outcomes, longest = batch
                    # What the seam gave to another pass is no time of this one —
                    # but the batch's decode, under way beside it, is: the wait
                    # is left out less the part of it the decode overlapped
                    seam_began = time.monotonic()
                    with load_meter.listening.at_wait(_at_wait):
                        cancelled = cancel_flag is not None and cancel_flag()
                    if cancelled:
                        logger.info("Sonic pass cancelled")
                        break
                    seam_ended = time.monotonic()
                    redecoded = bool(dropped)
                    if redecoded:
                        dropped.clear()
                        # The wait may have been a listening: what this machine
                        # holds is another figure now, its registrations stand
                        longest = analysis_pace.longest_track_seconds([analysis_pace.SONIC])
                        _, over, rest = analysis_pace.held_together(current, longest)
                        if over or rest:
                            pending.appendleft(current)
                            current, planned, outcomes, longest = _next()
                            db.commit()
                        prefetch_future, prefetch_abandon = _decode(planned, longest)

                    if max_duration_seconds:
                        elapsed = time.time() - start_time
                        if elapsed >= max_duration_seconds:
                            logger.info(f"Time limit reached ({elapsed:.1f}s), stopping gracefully")
                            break

                    (loaded, batch_failed, batch_outran, batch_refused,
                     decode_began, decode_ended) = prefetch_future.result()
                    overlap = max(0.0, min(seam_ended, decode_ended) - max(seam_began, decode_began))
                    batch_began += (seam_ended - seam_began) - overlap
                    stats["processed"] += len(current)
                    stats["failed"] += batch_failed
                    stats["outran_tags"] += batch_outran
                    for refused_row, why, source in batch_refused:
                        refuse(db, refused_row, why, source)
                    stats["refused"] += len(batch_refused)
                    for outcome in outcomes:
                        stats[outcome] += 1
                    # The batch's pace, when every track it worked on runs
                    # the whole pass: a batch of features alone, or of
                    # segments alone, is not the pass's pace, nor one whose
                    # decode failed (time spent on no audio)
                    whole = not (batch_failed or batch_outran or batch_refused
                                 or redecoded) and all(
                        embed and describe for _r, _s, embed, describe in planned)

                    # Register the NEXT batch and start loading it (runs while
                    # the accelerator works)
                    nxt = _next(beside=True)
                    # Committed before the long part, as the instrument pass's
                    # are, so no listen, scan or save of its tracks waits for
                    # this batch (B-625). Nothing of the pass counts on the
                    # rows' lock: a batch's own registrations stand committed
                    # while it is saved, and each save asks again what it needs
                    # (still_as_read, provenance.outranked)
                    db.commit()
                    prefetch_future = None
                    if nxt is not None:
                        prefetch_future, prefetch_abandon = _decode(nxt[1], nxt[3])

                    analysed, wrote_any, rest = 0.0, False, []
                    for worked, (item, audio, features) in enumerate(loaded):
                        if end_batch is not None and end_batch(worked):
                            rest = loaded[worked:]
                            break
                        if item[2] and not self.model_loaded():
                            # CLAP — not yet loaded, or given back at a wait —
                            # is loaded at the first track that embeds, the
                            # batch not ended before it: no part of its pace
                            load_began = time.monotonic()
                            self.load_model()
                            batch_began += time.monotonic() - load_began
                        try:
                            outcome, made, not_unit = self._sonic_track(
                                db, item, audio, features, embedding_model, save_features)
                        except DeviceFull as e:
                            stats["stopped"] = str(e)
                            stats["processed"] -= len(loaded) - worked
                            break
                        except ForwardCut:
                            # The run's stop came inside CLAP's forward
                            # (device.cut_forwards, B-417): the batch ends at
                            # this track, as at end_batch, nothing of it saved
                            rest = loaded[worked:]
                            break
                        if outcome == "failed" and item[0].media_file_id in described:
                            # its features, saved where a batch ended at it,
                            # are this pass's record (a forward that failed)
                            outcome = "success"
                        stats["not_unit"] += not_unit
                        stats[outcome] += 1
                        stats["embeddings"] += made.count("embeddings")
                        stats["features"] += made.count("features")
                        wrote_any = wrote_any or bool(made)
                        whole = whole and outcome == "success" and len(made) == 2
                        analysed += len(audio) / self.sample_rate
                    again = []
                    for item, audio, features in rest:
                        # The batch ended at a track (end_batch): what the
                        # rest made is saved, and what waits for CLAP goes again
                        row, src_id, embed, describe = item
                        if not embed:
                            outcome, made, _ = self._sonic_track(
                                db, item, audio, features, embedding_model, save_features)
                            stats[outcome] += 1
                            stats["features"] += made.count("features")
                            wrote_any = wrote_any or bool(made)
                            continue
                        if describe and features is not None:
                            _, made, _ = self._sonic_track(db, (row, src_id, False, True), audio, features,
                                                           embedding_model, save_features)
                            if made:
                                described.add(row.media_file_id)
                                stats["features"] += 1
                                wrote_any = True
                        again.append(row)
                    # A batch ended at a track: its decode covered tracks it
                    # did not finish, no pace
                    whole = whole and not rest
                    if again:
                        # Counted when they come again, first — before the
                        # batch decoded ahead, dropped and planned again at
                        # its turn
                        stats["processed"] -= len(again)
                        if nxt is not None:
                            prefetch_abandon.set()
                            prefetch_future.cancel()
                            pending.appendleft(nxt[0])
                            nxt = None
                        pending.appendleft(again)
                    # The batch's audio goes now, not at the next seam's end:
                    # that seam may wait as long as a listening
                    loaded = item = audio = features = rest = None
                    if "stopped" in stats:
                        # The device's memory stopped the pass at a track: it
                        # and every one after it are left for the next run,
                        # what the batch saved before it is kept
                        db.commit()
                        if wrote_any:
                            notary.wake("sonic pass")
                        if on_batch:
                            on_batch(stats["processed"], total)
                        break

                    if nxt is None and pending:
                        # What the batch freed goes back first: the C library
                        # keeps it for the process
                        model_cache.trim()
                        nxt = _next()
                        prefetch_future, prefetch_abandon = _decode(nxt[1], nxt[3])

                    # A batch's wall time runs from the end of the one before:
                    # the batches overlap, and their walls add up to the pass's
                    # A batch whose share moved under it (a dip, the supply's
                    # read) is a pace of neither
                    if whole and hardware_profile.thread_share() == share:
                        analysis_pace.record(db, analysis_pace.SONIC,
                                             time.monotonic() - batch_began, analysed, share)
                    db.commit()
                    batch_began = time.monotonic()
                    share = hardware_profile.thread_share()
                    if wrote_any:
                        notary.wake("sonic pass")
                    if on_batch:
                        on_batch(stats["processed"], total)
                    pbar.update(len(current) - len(again))
                    batch = nxt
                    # Hand the allocator's free blocks back each batch — else
                    # the caching allocator holds its peak for the whole run
                    # (~28 GB on MPS unified memory; heavy swap on a 16 GB Mac).
                    from device import empty_cache
                    empty_cache(self.device)
            finally:
                # A pass that leaves with a batch decoding ahead — a stop, a
                # cancel, the time limit, an error — ends that decode by its
                # own abandon, then the pools in that order: a decode the I/O
                # pool's shutdown cancelled would never reach _load_batch's
                # as_completed (a future cancelled so is never notified), and
                # the prefetch pool's shutdown would wait for it for good
                if prefetch_future is not None:
                    prefetch_abandon.set()
                prefetch_pool.shutdown(wait=True, cancel_futures=True)
                io_pool.shutdown(wait=True, cancel_futures=True)
                pbar.close()

            if "stopped" in stats:
                logger.error(f"Sonic pass stopped, the rest left for the next run — "
                             f"{stats['stopped']}")
            logger.info(
                f"Sonic pass complete: {stats['success']} success, {stats['failed']} failed, "
                f"{stats['embeddings']} embeddings, {stats['features']} features"
            )
            if stats["not_unit"]:
                logger.error(
                    f"Sonic pass: {stats['not_unit']} track(s) had their new embedding refused "
                    "because this node's own analysis made vectors that are not unit vectors — a "
                    "fault of its model or code, not of the files (each is named above)")

        return stats

    def _plan_track(self, db: Session, row, model, force: bool, reanalyze: bool):
        """A queued track registered before anything is decoded or computed:
        (row, source id, make the segments, make the features), or the
        outcome when there is nothing to make — no_address's with no
        fingerprint, "skipped" when the file's material group already holds
        both records at a rank no lower. What is to be made is the rule's
        answer once the file is registered (PENDING_SQL's, asked again), never
        the queue's: until then a received record of the file's length counts
        as its material, and the print may show it to be another recording's
        (provenance.file_material_sql)."""
        try:
            with db.begin_nested():
                src_id = provenance.get_or_create_local(
                    db, row.track_id, row.media_file_id, row.file_path,
                    row.sample_rate, row.bit_depth, row.is_lossless,
                    row.duration_seconds, row.cue_start_seconds, row.cue_end_seconds)
                if src_id is None:
                    src_id = no_address(db, row)
                if isinstance(src_id, str):
                    return src_id
                if force:
                    return row, src_id, True, True
                pending = db.execute(sa_text(f"""
                    SELECT bool_or(p.embedding_pending) AS embedding, bool_or(p.features_pending) AS features
                      FROM ({SOURCE_FILES_SQL} AND q.media_file_id = :file) p"""),
                    {"file": row.media_file_id, "reanalyze": reanalyze,
                     "min_seconds": provenance.MIN_MATERIAL_SECONDS}).one()
                embed = pending.embedding and not provenance.held_in_group(
                    db, src_id, "embeddings", model_id=model.id)
                describe = pending.features and not provenance.held_in_group(
                    db, src_id, "audio_features")
        except Exception as e:
            logger.error(f"Registration failed for {row.track_id}: {e}", exc_info=True)
            return "failed"
        if not (embed or describe):
            return "skipped"
        return row, src_id, embed, describe

    def _sonic_track(self, db: Session, item, audio, features, model, save_features):
        """One decoded track of the sonic pass, its records made and saved
        under a savepoint of its own. Returns the outcome (success: a record
        saved; failed; skipped: a better copy's records stand; refused: the
        file was read again since its decode, and that version is pending), the kinds
        saved, and whether its embedding was refused as not unit vectors
        (NotUnitVectors) — the embedding alone: the features are saved all
        the same, as when the forward fails. A full device saves nothing of
        the track and raises DeviceFull: the pass stops there."""
        row, src_id, embed, describe = item
        made, failed, not_unit = [], False, False
        try:
            with db.begin_nested():
                computed = self._compute_segments(audio) if embed else None
                if not still_as_read(db, row):
                    return "refused", [], False
                if embed:
                    if computed is None:
                        failed = True
                        logger.error(f"Failed embedding for track {row.track_id}")
                    else:
                        try:
                            if self._persist_analysis(db, row.track_id, model, *computed, src_id):
                                made.append("embeddings")
                        except NotUnitVectors as e:
                            failed = not_unit = True
                            logger.error(f"Sonic pass: no embedding saved — {e}")
                if describe:
                    if features is None:
                        failed = True
                    elif save_features(db, row.track_id, features, src_id):
                        made.append("features")
        except DeviceFull:
            raise
        except Exception as e:
            logger.error(f"Sonic pass failed for {row.track_id}: {e}")
            return "failed", [], not_unit
        if made:
            return "success", made, not_unit
        return ("failed" if failed else "skipped"), made, not_unit


def sonic_pass(
    limit: Optional[int] = None, batch_size: Optional[int] = None, order_by_date: bool = False,
    max_duration_seconds: Optional[int] = None, track_ids: Optional[list] = None,
    worker_id: Optional[int] = None, worker_count: Optional[int] = None,
    force: bool = False,
) -> Dict[str, int]:
    """The sonic pass (AudioEmbeddingGenerator.sonic_pass) with the default
    model; `batch_size` overrides the configured one."""
    generator = AudioEmbeddingGenerator(batch_size=batch_size)
    return generator.sonic_pass(limit=limit, order_by_date=order_by_date,
                                max_duration_seconds=max_duration_seconds, track_ids=track_ids,
                                worker_id=worker_id, worker_count=worker_count, force=force)
