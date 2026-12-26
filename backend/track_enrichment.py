"""
Comprehensive track enrichment pipeline.

Orchestrates all data aggregation steps in the correct order:
1. The sonic pass - CLAP segments + librosa features, one decode
2. The instrument pass - the AST+PaSST tagger, one decode, while the
   owner's switch is on (enrichment.instruments)

Each step is conditional - only runs if data is missing.
Supports filters, limits, time constraints, and graceful error handling.

run_parallel_enrichment() runs them as parallel pipelines. Last.fm is no
part of it: the backend's background loop alone calls Last.fm (one pace, in
one process — its API terms' 4.4).
"""

import logging
import time
from typing import Callable, Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import text

import library_counts
from api_cooldown import cooling_down
from database import get_db_context
from desktop.p2p import load_meter
# embeddings / audio_analysis are imported where they are constructed, not
# here: both pull torch + librosa at module scope, which a torch-less node
# does not have. A module-level import made THIS module unimportable there,
# and the enrichment worker died on `from track_enrichment import …` before
# it could clear its running flag — the Enrich button wedged until restart.
# The lyrics half needs neither.

logger = logging.getLogger(__name__)


def refused_said(sonic: dict) -> str:
    """What a summary of the sonic pass adds for the tracks whose new
    embedding was refused as not unit vectors (stats' not_unit): nothing
    when there are none."""
    refused = sonic.get("not_unit")
    return f", {refused} had their new embedding refused" if refused else ""


def run_parallel_enrichment(
    limit: Optional[int] = None,
    skip_sonic: bool = False,
    skip_instruments: bool = False,
    skip_lyrics: bool = False,
    force_sonic: bool = False,
    force_instruments: bool = False,
    cancel_flag: Optional[Callable] = None,
    progress_cb: Optional[Callable] = None,
    track_ids: Optional[List] = None,
    order_by_date: bool = False,
    max_duration_seconds: Optional[int] = None,
    worker_id: Optional[int] = None,
    worker_count: Optional[int] = None,
) -> Dict:
    """Run enrichment with parallel pipelines.

    Phase 1 (parallel via ThreadPoolExecutor):
      A) GPU: the sonic pass (segments + features), then the instrument
         pass while the owner's switch is on — every track's sonic pass
         before any track's instruments
      C) Network: Lyrics fetching (LRCLIB), the whole library's
    Phase 2 (sequential, GPU):
      D) Text embeddings (BGE-M3)
      E) Lyrics embeddings
      F) Enrichment embeddings (artist bios, genre desc)

    The product's manual run (/enrich/start) is analysis-only — it passes
    skip_lyrics=True, because the network steps belong to
    background_enrichment.py. Only the CLI asks for lyrics here.

    Returns dict with stats from all pipelines.
    """
    if cancel_flag is None:
        cancel_flag = lambda: False

    # Preflight: audio embeddings + analysis decode via the `ffmpeg` binary
    # (audio_analysis.load_full_track_48k). Missing ffmpeg fails every track
    # silently ("0 / N"); surface it once and skip the audio pipeline instead
    # of logging N identical per-file errors. Metadata enrichment still runs.
    import shutil
    if (not skip_sonic or not skip_instruments) and not shutil.which("ffmpeg"):
        logger.error(
            "ffmpeg not found on PATH — audio embeddings and analysis disabled "
            "for this run. A launcher fetches it at its next start; elsewhere "
            "install ffmpeg and re-run."
        )
        skip_sonic = True
        skip_instruments = True

    # Same shape for the node that has no ML runtime at all: state it once and
    # skip, rather than let every model step raise its own ImportError
    # traceback. The metadata pipelines below are the whole run there.
    from hardware_profile import resolve as _hw
    ml_available = _hw().ml_available
    if not ml_available and not (skip_sonic and skip_instruments):
        logger.info("torch-less node — audio embeddings and analysis skipped; "
                    "they arrive via P2P import")
        skip_sonic = True
        skip_instruments = True

    result_parts = {}
    pipeline_progress = {"gpu": "", "lyrics": ""}

    def _update_progress():
        parts = [v for v in pipeline_progress.values() if v]
        msg = " | ".join(parts) if parts else "Working..."
        if progress_cb:
            progress_cb(msg)

    # Common kwargs for bulk GPU functions
    gpu_kwargs = dict(
        limit=limit, track_ids=track_ids, order_by_date=order_by_date,
        max_duration_seconds=max_duration_seconds,
        worker_id=worker_id, worker_count=worker_count,
    )

    # --- Step 0: Normalize artists ---
    if progress_cb:
        progress_cb("Normalizing artists...")
    try:
        from canon.migrations import normalize_artists as do_normalize
        with get_db_context() as db:
            norm_stats = do_normalize(db, pass1=True)  # pass2 (Last.fm split) removed — non-deterministic, forks UUIDs
            splits = norm_stats.get('pass1', {}).get('split', 0)
            if splits > 0:
                logger.info(f"Pre-enrich normalization: {splits} artists split")
    except Exception as e:
        logger.error(f"Pre-enrich normalization failed: {e}")

    if cancel_flag():
        return result_parts

    # The run's halves hold the accelerator for hours on a fresh library: at
    # each seam - its generators ask the cancel flag before every batch, and a
    # batch of the audio half ends at a track for it (_ends_batch) - a stream's
    # analysis or lyrics waiting for it go first (device.give_way).
    # A node that stops ends the run there, the accelerator no longer its own:
    # no stage after it begins, and what the run would release is not its own
    left_the_lane = []

    said = {}
    # The models' hold of the half under way: let go for each wait for the
    # music and taken again after it — in "loaded when needed" its models go
    # back for the wait, as the background drain's (e2a6f942), and the next
    # batch that uses one loads it again; kept, they stay (MODELS-RUN-1, B-195)
    half = {}

    def _waiting(held):
        # The run's progress line while it waits for the music or the quiet
        # hours' end (Q6; _said), and the half's line again after it
        hold = half.get("hold")
        if held:
            if hold is not None:
                hold.let_go()
            said["gpu"] = pipeline_progress.get("gpu")
        else:
            if hold is not None:
                hold.take_again()
            if pipeline_progress.get("gpu") == said.get("line"):
                pipeline_progress["gpu"] = said.get("gpu")
        _update_progress()

    def _said(line):
        said["line"] = pipeline_progress["gpu"] = line
        _update_progress()

    def _seam():
        from device import give_way, step_out
        # Between two batches, the last one committed: wait while HQPlayer
        # plays here (LISTEN-YIELD-1), the lane the run's — what else takes
        # it, a stream's analysis among them, waits for the music the same —;
        # then for the quiet hours' end (QUIET-PI-1) outside it: a stream's
        # analysis does not wait for them (Q2), and the run asks for its turn
        # again at their end. A Stop while it waits for a turn ends the run there
        load_meter.listening.hold(stop=cancel_flag, on_wait=_waiting, on_line=_said)
        if (not left_the_lane and load_meter.listening.holds(quiet=True)
                and not step_out(lambda: load_meter.listening.hold(
                    stop=cancel_flag, on_wait=_waiting, on_line=_said, quiet=True), stop=cancel_flag)):
            left_the_lane.append(True)
        if cancel_flag():           # a cancelled run ends here, giving nothing way
            return True
        if not left_the_lane and not give_way(stop=cancel_flag):
            left_the_lane.append(True)
        return _halted()

    def _turn(name):
        """A half's turn on the accelerator, asked once the music is not
        playing here and the quiet hours are not on — the wait outside the
        lane, said, as the background text half's and a stream's are (a run
        a person starts in the hours waits for their end, its line says
        until when); a pass ahead of it holds the lane for one batch or one
        analysis at most. A Stop ends either wait (/enrich/cancel wakes
        both): False inside, as when the node stops."""
        from device import heavy_pass
        load_meter.listening.hold(stop=cancel_flag, on_wait=_waiting, on_line=_said, quiet=True)
        return heavy_pass(name, stop=cancel_flag)

    def _halted():
        return bool(left_the_lane) or cancel_flag()

    def _ends_batch(worked):
        """Before each track of a pass's batch, `worked` of it worked, never
        waiting: a reason the seam holds for or ends on has come — a Stop,
        the music or the quiet hours, the node stopping, and once the batch
        has worked a track, a pass waiting for the lane. True ends the batch
        there and the seam is asked at once: the run holds at its next track
        (B-295; a Pi's batch of instruments runs up to an hour). A waiting
        pass cuts no batch before its first track: the run, given the lane
        back behind it, works a track a turn however soon the next asks."""
        from device import heavy_pass_wanted
        return _must_stop() or (worked > 0 and heavy_pass_wanted())

    def _must_stop():
        """The reasons the seam waits out or ends on, a waiting pass's turn
        aside: read before each track (_ends_batch) and before each layer of
        a forward (device.cut_forwards) — on a Pi's CPU one track's forward
        is minutes, and the music would wait for it (B-417). A forward cut
        so leaves its track to the batch's rest, which the seam's other
        side computes again. Never the wait after the music: a person
        pressed Analyse, and that is "now" (the design session, 2026-12-12)
        — the music and the hours alone hold the run."""
        from device import heavy_passes_closed
        return (cancel_flag() or load_meter.listening.holds(quiet=True)
                or heavy_passes_closed())

    # --- Pipeline A: GPU (the sonic pass, then the instrument pass) ---
    def _run_gpu_pipeline(combined):
        """The audio half, its counts added to `combined`."""
        logger.info("Pipeline A (GPU): starting the sonic and instrument passes")
        # with the sonic pass skipped, the half is the instruments alone: the
        # switch decides before the lane is taken
        if not skip_sonic or _instruments_wanted():
            import model_cache
            from device import get_device
            # The tagger is held while the switch is off too: it may be turned
            # on under way (_instruments_wanted), and a hold loads nothing
            with _turn("the analysis run's audio half") as held, \
                    model_cache.held(("clap", "tagger"), "the analysis run's audio half") as hold:
                if not held:        # the node stops, or the run was stopped
                    return combined
                half["hold"] = hold
                try:
                    from device import cut_forwards
                    with cut_forwards(_must_stop):
                        _audio_half(combined)
                finally:
                    half.pop("hold")
                    # Nothing after this half needs AST+PaSST: on the profiles that
                    # want the memory back more than an instant next run, the pair
                    # goes before the accelerator is free, a cancelled run's too.
                    # A run stopped while it gave way holds the lane no more: the
                    # pass it let in may tag, so the pair goes once the lane is idle
                    if _hw().unload_instruments_after_run:
                        if not left_the_lane:
                            from instrument_tagger import release_instrument_tagger
                            release_instrument_tagger(get_device())
                        elif cancel_flag():
                            _release_pair_when_idle()
            if _halted():
                return combined
        pipeline_progress["gpu"] = "GPU: done"
        _update_progress()
        return combined

    def _counted(combined, part, stats):
        # A pass's counts add up over the half's rounds; the words of a stop
        # (a full device's) are said as they are
        into = combined.setdefault(part, {})
        for key, value in stats.items():
            into[key] = value if key == "stopped" else into.get(key, 0) + value

    def _progress(what):
        def on_batch(done, total):
            # the batch committed: the Library screen's analysis rows moved
            library_counts.moved()
            pipeline_progress["gpu"] = f"{what}: {done} of {total} tracks"
            _update_progress()
        return on_batch

    # The order rule: the sonic pass of any track goes before the
    # instruments of any track. The instrument pass asks at each of its
    # batch seams whether a file newer than the sonic pass's queue waits
    # for it (a scan added files) and gives way, as the run gives way to a
    # stream; then the sonic pass takes what it has not tried, and the
    # instruments go on without trying again what they already took. At the
    # instruments' end the sonic queue is asked once more, for the instrument
    # pass registers files too: a received record of a file's length counts
    # as its analysis until the file's print shows it to be another
    # recording's, and that one is this run's to make. Each round needs a file
    # the sonic pass has not tried, so the rounds end. A forced, limited or
    # timed run reads each queue once.
    can_give_way = not (skip_sonic or force_sonic or force_instruments or limit
                        or max_duration_seconds)

    def _instruments_wanted():
        """The owner's switch (enrichment.instruments), read when the
        instruments come up and at every seam of their pass: off stops a
        pass under way there, on adds the pass to a run under way. Off, the
        run makes none and removes none. A forced pass is the owner's
        request whatever the switch says."""
        if skip_instruments:
            return False
        from routers.settings import instruments_on
        return force_instruments or instruments_on()

    def _audio_half(combined):
        # the files this run's sonic pass and its instrument pass took
        heard, taken = set(), set()
        while True:
            if not skip_sonic:
                from embeddings import AudioEmbeddingGenerator, newest_file_id
                with get_db_context() as db:
                    seen = newest_file_id(db)
                pipeline_progress["gpu"] = "Sonic analysis..."
                _update_progress()
                _counted(combined, "sonic", AudioEmbeddingGenerator().sonic_pass(
                    **gpu_kwargs, cancel_flag=_seam, force=force_sonic, attempted=heard,
                    on_batch=_progress("Sonic analysis"), end_batch=_ends_batch))
                pipeline_progress["gpu"] = (f"GPU: {combined['sonic'].get('success', 0)} sonic"
                                            + refused_said(combined["sonic"]))
                _update_progress()

            # A sonic pass the device's memory stopped leaves the instruments
            # for the next run too: the order rule above
            if _halted() or "stopped" in combined.get("sonic", {}) or not _instruments_wanted():
                return

            gave_way = []

            def _sonic_waits(since):
                import analysis_pace
                from embeddings import sonic_work_since
                with get_db_context() as db:
                    return sonic_work_since(db, since, track_ids, analysis_pace.longest_track_seconds(
                        [analysis_pace.SONIC]), heard)

            def _instrument_seam():
                if _seam():
                    return True
                if not _instruments_wanted():
                    logger.info("Recognise instruments was switched off: the instrument pass ends")
                    return True
                if can_give_way and _sonic_waits(seen):
                    gave_way.append(True)
                    return True
                return False

            from audio_analysis import AudioAnalyzer
            pipeline_progress["gpu"] = "Recognising instruments..."
            _update_progress()
            _counted(combined, "instruments", AudioAnalyzer().instrument_pass(
                force=force_instruments, cancel_flag=_instrument_seam, attempted=taken,
                on_batch=_progress("Instruments"), end_batch=_ends_batch, **gpu_kwargs))
            pipeline_progress["gpu"] = (f"GPU: {combined.get('sonic', {}).get('success', 0)} sonic"
                                        f"{refused_said(combined.get('sonic', {}))}, "
                                        f"{combined['instruments'].get('success', 0)} instruments")
            _update_progress()
            if _halted() or "stopped" in combined["instruments"]:
                return
            if gave_way:
                logger.info("The instrument pass gives way: new files wait for the sonic pass")
            elif can_give_way and _sonic_waits(0):
                logger.info("The sonic pass once more: files it has not tried wait for it")
            else:
                return

    # --- Pipeline C: Lyrics fetching ---
    def _run_lyrics_pipeline():
        logger.info("Pipeline C (Network): starting lyrics fetch")

        def lyrics_progress(msg):
            pipeline_progress["lyrics"] = f"Lyrics: {msg}"
            _update_progress()

        stats = _fetch_lyrics_batch(
            limit=limit, cancel_flag=cancel_flag, progress_cb=lyrics_progress,
        )
        pipeline_progress["lyrics"] = f"Lyrics: {stats.get('found', 0)} found"
        _update_progress()
        return stats

    # === Phase 1: Run A and C in parallel ===
    network_pipelines = {}
    if not skip_lyrics:
        network_pipelines["lyrics"] = _run_lyrics_pipeline
    phase1 = [name for name, on in (
        ("GPU", not (skip_sonic and skip_instruments)),
        ("Lyrics", "lyrics" in network_pipelines),
    ) if on]
    if progress_cb:
        progress_cb(f"Phase 1: {' + '.join(phase1) if phase1 else 'skipped'}...")
    logger.info(f"=== Phase 1: {', '.join(phase1) if phase1 else 'no pipelines'} ===")

    # GPU runs in the main thread to keep the CUDA context owner stable across
    # phases. The network-bound pipeline (lyrics) runs in a worker thread
    # in parallel — same wall-clock as the previous all-in-pool layout, but
    # Phase 2 inherits a clean CUDA context instead of one handed off from a
    # worker that already exited.
    with ThreadPoolExecutor(max_workers=max(1, len(network_pipelines)),
                            thread_name_prefix="enrich") as pool:
        futures = {pool.submit(fn): name for name, fn in network_pipelines.items()}

        try:
            result_parts["gpu"] = _run_gpu_pipeline({})
            logger.info(f"Pipeline gpu complete: {result_parts['gpu']}")
        except Exception as e:
            logger.error(f"Pipeline gpu failed: {e}", exc_info=True)
            result_parts["gpu"] = {"error": str(e)}
        # Each pass wakes the sealing owner after every batch it commits,
        # so a mid-run stop has sealed what it saved.
        result_parts["waiting"] = _waiting_for_memory(result_parts["gpu"])

        for future in as_completed(futures):
            name = futures[future]
            try:
                stats = future.result()
                result_parts[name] = stats
                logger.info(f"Pipeline {name} complete: {stats}")
            except Exception as e:
                logger.error(f"Pipeline {name} failed: {e}", exc_info=True)
                result_parts[name] = {"error": str(e)}

    if _halted():
        result_parts["note"] = "cancelled during phase 1"
        return result_parts

    # === Phase 2: Text embeddings (sentence-transformers, needs GPU) ===
    # Runs on every profile, lite included — lite's semantic search reads
    # exactly these vectors (HARDWARE-TIERS §4). Only a node with no ML
    # runtime skips it.
    if not ml_available:
        logger.info("=== Phase 2 skipped: no ML runtime ===")
        return result_parts

    logger.info("=== Phase 2: text embeddings ===")
    import model_cache
    from device import cut_forwards
    with _turn("the analysis run's text half") as held, \
            model_cache.held("text", "the analysis run's text half") as hold, \
            cut_forwards(_must_stop):
        if not held:                # the node stops, or the run was stopped
            return result_parts
        half["hold"] = hold
        # Text embeddings
        try:
            from text_embeddings import generate_text_embeddings
            if progress_cb:
                progress_cb("Phase 2: text embeddings...")
            text_stats = generate_text_embeddings(limit=None, cancel_flag=_seam)
            result_parts["text_embeddings"] = text_stats
            logger.info(f"Text embeddings: {text_stats}")
        except Exception as e:
            logger.error(f"Text embeddings failed: {e}", exc_info=True)
            result_parts["text_embeddings"] = {"error": str(e)}

        if _halted():
            result_parts["note"] = "cancelled during phase 2"
            return result_parts

        # Lyrics embeddings
        try:
            from lyrics_embeddings import generate_lyrics_embeddings
            if progress_cb:
                progress_cb("Phase 2: lyrics embeddings...")
            lyrics_emb_stats = generate_lyrics_embeddings(limit=None, cancel_flag=_seam)
            result_parts["lyrics_embeddings"] = lyrics_emb_stats
            logger.info(f"Lyrics embeddings: {lyrics_emb_stats}")
        except Exception as e:
            logger.error(f"Lyrics embeddings failed: {e}", exc_info=True)
            result_parts["lyrics_embeddings"] = {"error": str(e)}

        if _halted():
            result_parts["note"] = "cancelled during phase 2"
            return result_parts

        # Enrichment embeddings (artist bios, album info, genre descriptions)
        try:
            from enrichment_embeddings import generate_all_enrichment_embeddings
            if progress_cb:
                progress_cb("Phase 2: enrichment embeddings...")
            enrich_emb_stats = generate_all_enrichment_embeddings(
                limit=None, progress_cb=progress_cb, cancel_flag=_seam,
            )
            result_parts["enrichment_embeddings"] = enrich_emb_stats
            logger.info(f"Enrichment embeddings: {enrich_emb_stats}")
        except Exception as e:
            logger.error(f"Enrichment embeddings failed: {e}", exc_info=True)
            result_parts["enrichment_embeddings"] = {"error": str(e)}

    # === Phase 3: the audio half once more, for the tracks it left ===
    # A track is left as its batch comes up, by the memory free at that moment
    # (a search's model beside the pass, another program), and no system says
    # when there is room again: the run looks once more, after its other work,
    # and only where tracks it left fit now
    gpu = result_parts["gpu"]
    if not can_give_way or _halted() or any("stopped" in part for part in gpu.values()
                                            if isinstance(part, dict)):
        return result_parts
    result_parts["waiting"] = _waiting_for_memory(gpu)
    fit = left_that_fit(gpu, result_parts["waiting"])
    if fit:
        logger.info(f"=== Phase 3: tracks left for want of memory fit now: {fit} ===")
        for part in ("sonic", "instruments"):
            # The queues are read whole again: what is left, or fails, is counted there
            gpu.get(part, {}).update(dict.fromkeys(("too_long", "outran_tags", "failed"), 0))
        try:
            _run_gpu_pipeline(gpu)
            logger.info(f"Pipeline gpu complete: {gpu}")
        except Exception as e:
            logger.error(f"Pipeline gpu failed: {e}", exc_info=True)
            gpu["error"] = str(e)
        result_parts["waiting"] = _waiting_for_memory(gpu)

    return result_parts


def _waiting_for_memory(gpu: Dict) -> Dict:
    """By pass, the tracks of the queues the run's audio half read that this
    machine still cannot hold (analysis_pace.waiting): what the run left, and
    no failure of it. Asked after the half, its models given back or kept, and
    of the machine's memory as it is then, so it says what the next run would
    meet; the screens go by the same reading."""
    import analysis_pace
    import provenance
    waits = {}
    with get_db_context() as db:
        for part, kind in (("sonic", analysis_pace.SONIC), ("instruments", analysis_pace.INSTRUMENTS)):
            if gpu.get(part, {}).get("too_long"):
                wait = analysis_pace.waiting(db, kind, provenance.reanalyze_imported(), fresh=True)
                if wait["tracks"]:
                    waits[part] = wait
    return waits


def left_that_fit(gpu: Dict, waiting: Dict) -> Dict[str, int]:
    """By pass, how many of the tracks the run's audio half left for want of
    memory have room now: those it counted, less those that still wait
    (_waiting_for_memory)."""
    left = {part: gpu.get(part, {}).get("too_long", 0) - waiting.get(part, {}).get("tracks", 0)
            for part in ("sonic", "instruments")}
    return {part: n for part, n in left.items() if n > 0}


def memory_said(gpu: Dict, waiting: Dict) -> List[str]:
    """What a run's outcome says of the tracks its audio half left for want
    of memory, a line a pass each: those that still wait, those that fit now,
    those whose tags say less than they hold."""
    import analysis_pace
    outran = {part: gpu.get(part, {}).get("outran_tags") for part in ("sonic", "instruments")}
    return ([f"{part}: {analysis_pace.waiting_said(wait)}" for part, wait in waiting.items()]
            + [f"{part}: {analysis_pace.fit_now_said(n)}"
               for part, n in left_that_fit(gpu, waiting).items()]
            + [f"{part}: {analysis_pace.outran_tags_said(n)}" for part, n in outran.items() if n])


def _release_pair_when_idle() -> None:
    """AST+PaSST released as a pass of its own once the accelerator is idle
    (a stopped run's, which left the lane to another pass): never under a
    pass that may be tagging. Not asked once the node stops."""
    from device import call_when_idle, get_device, heavy_pass
    with heavy_pass("the analysis run's release of AST+PaSST", wait=False) as held:
        if not held:
            call_when_idle(_release_pair_when_idle)
            return
        from instrument_tagger import release_instrument_tagger
        release_instrument_tagger(get_device())


def _fetch_lyrics_batch(
    limit: Optional[int] = None,
    cancel_flag: Optional[Callable] = None,
    progress_cb: Optional[Callable] = None,
) -> Dict:
    """Fetch LRCLIB's lyrics for the owned tracks missing them: the whole
    library's fetch, which runs only where the owner asked for it — the
    background's step under his switch (routers.settings
    .lyrics_whole_library_on), the CLI by hand. Everyone else's lyrics are asked at a play or an open
    (lrclib.ask). Each track goes through that same ask, so a track a play
    asks at the same moment is asked once; the pace is the client's
    (lrclib._turn), one per process."""
    import lrclib

    stats = {"processed": 0, "found": 0, "not_found": 0, "errors": 0}

    with lrclib.LrclibService() as lrclib_service, get_db_context() as db:
        # Driven from owned_files — the OWNED set (~37k; a track held at an
        # HQPlayer included, the lookup needs no bytes), NOT the tracks table,
        # which now holds millions of trackless phantom rows from missing-album
        # discovery. Walking tracks by title (the old ORDER BY) scanned all
        # 2.7M to find 50 owned ones missing lyrics — the recurring multi-hour
        # runaway query. DISTINCT ON folds a track's several files (CUE
        # slices, duplicate rips, the copy at the HQPlayer) to one row, a
        # file here first; a processed track gains a lyrics row or a
        # 'not_found' marker and drops out of the next batch. One whose ask
        # failed stays, behind every track not asked yet and those that
        # failed before it: tracks that fail for good never hold the batch.
        query_sql = """
            SELECT * FROM (
            SELECT DISTINCT ON (t.id)
                   t.id as track_id, t.title,
                   a.name as artist,
                   al.title as album,
                   mf.duration_seconds,
                   (SELECT em.updated_at FROM external_metadata em
                     WHERE em.entity_type = 'track' AND em.entity_id = t.id::text
                       AND em.source = 'lrclib' AND em.metadata_type = 'lyrics') AS failed_at
            FROM owned_files mf
            JOIN tracks t ON t.id = mf.track_id
            JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            JOIN artists a ON a.id = ta.artist_id
            JOIN album_variants av ON av.id = mf.album_variant_id
            JOIN albums al ON al.id = av.album_id
            WHERE NOT EXISTS (
                SELECT 1 FROM track_lyrics tl WHERE tl.track_id = t.id
            )
            -- a track a peer's sealed lyric vectors cover is searched already:
            -- its text is asked only when it plays or is opened (LYRICS-1 R3);
            -- a set whose seal was shed covers nothing
            AND NOT EXISTS (
                SELECT 1 FROM lyrics_embeddings le
                 WHERE le.track_id = t.id AND (NOT le.imported OR le.signature IS NOT NULL)
            )
            AND NOT EXISTS (
                SELECT 1 FROM external_metadata em
                WHERE em.entity_type = 'track'
                AND em.entity_id = t.id::text
                AND em.source = 'lrclib'
                AND em.metadata_type = 'lyrics'
                AND em.fetch_status = 'not_found'
            )
            ORDER BY t.id, (mf.location = 'local') DESC
            ) due
            ORDER BY failed_at NULLS FIRST, track_id
        """
        if limit:
            query_sql += f" LIMIT {int(limit)}"

        rows = db.execute(text(query_sql)).fetchall()
        db.commit()     # the candidates' read ends: no transaction at an item's seam
        total = len(rows)
        logger.info(f"Lyrics: {total} tracks to process")
        start = time.time()

        for i, row in enumerate(rows):
            if cancel_flag and cancel_flag():
                break
            # LRCLIB refused us for longer than a call waits: the batch ends,
            # and the interval timer is the backoff
            if cooling_down('lrclib') or lrclib.waits_long():
                break

            if progress_cb and i % 5 == 0:
                elapsed = time.time() - start
                eta_str = ""
                if i > 0:
                    eta = elapsed / i * (total - i)
                    eta_str = f", ETA {int(eta)}s"
                progress_cb(f"{i+1}/{total}{eta_str}")

            # An 'error' verdict does not take the track out of the candidate
            # set (only a not_found marker does), so it must count as an
            # error, not a not_found — the background drain reads a full
            # error-free batch as progress and would never back off from a
            # failing source otherwise.
            try:
                status = lrclib.ask(row.track_id, row.title, row.artist, row.album,
                                    row.duration_seconds, svc=lrclib_service)
            except Exception:
                # One track's failure never ends the pass
                logger.warning("Lyrics: the ask for a track failed", exc_info=True)
                lrclib_service._store_external_metadata(db, str(row.track_id), "error", None)
                stats["processed"] += 1
                stats["errors"] += 1
                continue
            if status in ("held", "missing"):
                continue    # a play's ask stored it since the candidates' read
            if status == "waiting":
                break
            stats["processed"] += 1
            if status == "error":
                stats["errors"] += 1
            elif status == "not_found":
                stats["not_found"] += 1
            else:
                stats["found"] += 1

    return stats
