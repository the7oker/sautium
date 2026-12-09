"""
Comprehensive track enrichment pipeline.

Orchestrates all data aggregation steps in the correct order:
1. The sonic pass - CLAP segments + librosa features, one decode
2. Last.fm Artist Info - artist metadata
3. The instrument pass - the AST+PaSST tagger, one decode, while the
   owner's switch is on (enrichment.instruments)

Each step is conditional - only runs if data is missing.
Supports filters, limits, time constraints, and graceful error handling.

run_parallel_enrichment() runs them as parallel pipelines.
"""

import logging
import time
from typing import Callable, Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import text

from api_cooldown import cooling_down
from config import settings
from database import get_db_context
from desktop.p2p import load_meter
from sql_queries import ARTIST_BIO_DUE, ARTIST_ENGAGED
# embeddings / audio_analysis are imported where they are constructed, not
# here: both pull torch + librosa at module scope, which a torch-less node
# does not have. A module-level import made THIS module unimportable there,
# and the enrichment worker died on `from track_enrichment import …` before
# it could clear its running flag — the Enrich button wedged until restart.
# The metadata half (Last.fm, lyrics) needs neither.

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
    skip_lastfm: bool = False,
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
      B) Network: Last.fm artist bios (engagement-gated)
      C) Network: Lyrics fetching (lrclib/genius)
    Phase 2 (sequential, GPU):
      D) Text embeddings (BGE-M3)
      E) Lyrics embeddings
      F) Enrichment embeddings (artist bios, genre desc)

    The product's manual run (/enrich/start) is analysis-only — it passes
    skip_lastfm=skip_lyrics=True, because the network steps belong to
    background_enrichment.py. Only the CLI runs everything in one go.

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
            "for this run. Install ffmpeg (macOS: brew install ffmpeg) and re-run."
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

    _skip_lastfm = skip_lastfm or not settings.lastfm_api_key

    result_parts = {}
    pipeline_progress = {"gpu": "", "lastfm": "", "lyrics": ""}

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
        from device import heavy_pass_wanted, heavy_passes_closed
        return (cancel_flag() or load_meter.listening.holds(quiet=True) or heavy_passes_closed()
                or (worked > 0 and heavy_pass_wanted()))

    # --- Pipeline A: GPU (the sonic pass, then the instrument pass) ---
    def _run_gpu_pipeline():
        logger.info("Pipeline A (GPU): starting the sonic and instrument passes")
        combined = {}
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
            pipeline_progress["gpu"] = f"{what}: {done} of {total} tracks"
            _update_progress()
        return on_batch

    # The order rule: the sonic pass of any track goes before the
    # instruments of any track. The instrument pass asks at each of its
    # batch seams whether a file newer than the sonic pass's queue waits
    # for it (a scan added files) and gives way, as the run gives way to a
    # stream; then the sonic pass takes those new files alone, and the
    # instruments go on without trying again what they already took. A
    # forced, limited or timed run reads each queue once.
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
        seen = since = None
        taken = set()               # the files this run's instrument pass took
        while True:
            if not skip_sonic:
                from embeddings import AudioEmbeddingGenerator, newest_file_id
                with get_db_context() as db:
                    since, seen = seen, newest_file_id(db)
                pipeline_progress["gpu"] = "Sonic analysis..."
                _update_progress()
                _counted(combined, "sonic", AudioEmbeddingGenerator().sonic_pass(
                    **gpu_kwargs, cancel_flag=_seam, force=force_sonic, since_file_id=since,
                    on_batch=_progress("Sonic analysis"), end_batch=_ends_batch))
                pipeline_progress["gpu"] = (f"GPU: {combined['sonic'].get('success', 0)} sonic"
                                            + refused_said(combined["sonic"]))
                _update_progress()

            # A sonic pass the device's memory stopped leaves the instruments
            # for the next run too: the order rule above
            if _halted() or "stopped" in combined.get("sonic", {}) or not _instruments_wanted():
                return

            gave_way = []

            def _instrument_seam():
                if _seam():
                    return True
                if not _instruments_wanted():
                    logger.info("Recognise instruments was switched off: the instrument pass ends")
                    return True
                if can_give_way:
                    import analysis_pace
                    from embeddings import sonic_work_since
                    with get_db_context() as db:
                        if sonic_work_since(db, seen, track_ids, analysis_pace.longest_track_seconds(
                                [analysis_pace.SONIC])):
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
            if not gave_way or _halted():
                return
            logger.info("The instrument pass gives way: new files wait for the sonic pass")

    # --- Pipeline B: Last.fm enrichment (by artist + album, not per-track) ---
    def _run_lastfm_pipeline():
        logger.info("Pipeline B (Network): starting Last.fm enrichment")

        from lastfm import LastFmService
        lastfm = LastFmService()
        stats = {"artists_processed": 0, "artists_success": 0, "errors": 0}
        start_time = time.time()

        with get_db_context() as db:
            # --- Enrich artists the human actually touched ---
            # One Last.fm call per artist, so the candidate set carries the
            # engagement gate. "Has a track_artists row" would queue every
            # phantom tracklist credit — 224k names on a dump node, ~12 days
            # of API calls for artists nobody asked about.
            artist_sql = f"""
                SELECT a.id, a.name
                FROM artists a
                WHERE {ARTIST_ENGAGED} AND {ARTIST_BIO_DUE}
                ORDER BY a.name
            """
            artists = db.execute(text(artist_sql)).fetchall()
            total_artists = len(artists)
            logger.info(f"Last.fm: {total_artists} artists to enrich")

            for i, (artist_id, artist_name) in enumerate(artists):
                if (cancel_flag and cancel_flag()) or cooling_down('lastfm'):
                    break
                if max_duration_seconds:
                    if time.time() - start_time >= max_duration_seconds:
                        logger.info("Last.fm: time limit reached")
                        break

                pipeline_progress["lastfm"] = f"artist {i+1}/{total_artists}: {artist_name}"
                _update_progress()

                try:
                    result = lastfm.enrich_artist(db, artist_id, artist_name)
                    stats["artists_processed"] += 1
                    if result.get("status") == "unavailable":
                        logger.info("Last.fm: unavailable — ending pipeline")
                        break
                    if result.get("status") == "success":
                        stats["artists_success"] += 1
                except Exception as e:
                    logger.error(f"Last.fm artist failed {artist_name}: {e}")
                    stats["errors"] += 1
                    db.rollback()


        pipeline_progress["lastfm"] = f"Last.fm: done ({stats['artists_success']} artists)"
        _update_progress()
        return stats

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

    # === Phase 1: Run A, B, C in parallel ===
    network_pipelines = {}
    if not _skip_lastfm:
        network_pipelines["lastfm"] = _run_lastfm_pipeline
    if not skip_lyrics:
        network_pipelines["lyrics"] = _run_lyrics_pipeline
    phase1 = [name for name, on in (
        ("GPU", not (skip_sonic and skip_instruments)),
        ("Last.fm", "lastfm" in network_pipelines),
        ("Lyrics", "lyrics" in network_pipelines),
    ) if on]
    if progress_cb:
        progress_cb(f"Phase 1: {' + '.join(phase1) if phase1 else 'skipped'}...")
    logger.info(f"=== Phase 1: {', '.join(phase1) if phase1 else 'no pipelines'} ===")

    # GPU runs in the main thread to keep the CUDA context owner stable across
    # phases. Network-bound pipelines (Last.fm, lyrics) run in worker threads
    # in parallel — same wall-clock as the previous all-in-pool layout, but
    # Phase 2 inherits a clean CUDA context instead of one handed off from a
    # worker that already exited.
    with ThreadPoolExecutor(max_workers=max(1, len(network_pipelines)),
                            thread_name_prefix="enrich") as pool:
        futures = {pool.submit(fn): name for name, fn in network_pipelines.items()}

        try:
            result_parts["gpu"] = _run_gpu_pipeline()
            logger.info(f"Pipeline gpu complete: {result_parts['gpu']}")
        except Exception as e:
            logger.error(f"Pipeline gpu failed: {e}", exc_info=True)
            result_parts["gpu"] = {"error": str(e)}
        # Each pass wakes the sealing owner after every batch it commits,
        # so a mid-run stop has sealed what it saved.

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
    with _turn("the analysis run's text half") as held, \
            model_cache.held("text", "the analysis run's text half") as hold:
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

    return result_parts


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
    """Fetch lyrics for all tracks missing them (lrclib + genius fallback)."""
    use_lrclib = True
    use_genius = bool(settings.genius_access_token)

    lrclib_service = None
    genius_service = None

    if use_lrclib:
        from lrclib import LrclibService
        lrclib_service = LrclibService()
    if use_genius:
        from genius import GeniusService
        genius_service = GeniusService(settings.genius_access_token)

    stats = {"processed": 0, "found": 0, "not_found": 0, "errors": 0}

    with get_db_context() as db:
        # Driven from owned_files — the OWNED set (~37k; a track held at an
        # HQPlayer included, the lookup needs no bytes), NOT the tracks table,
        # which now holds millions of trackless phantom rows from missing-album
        # discovery. Walking tracks by title (the old ORDER BY) scanned all
        # 2.7M to find 50 owned ones missing lyrics — the recurring multi-hour
        # runaway query. DISTINCT ON folds a track's several files (CUE
        # slices, duplicate rips, the copy at the HQPlayer) to one row, a
        # file here first; a processed track gains a lyrics row or a
        # 'not_found' marker and drops out of the next batch.
        query_sql = """
            SELECT DISTINCT ON (t.id)
                   t.id as track_id, t.title,
                   a.name as artist,
                   al.title as album,
                   mf.duration_seconds
            FROM owned_files mf
            JOIN tracks t ON t.id = mf.track_id
            JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            JOIN artists a ON a.id = ta.artist_id
            JOIN album_variants av ON av.id = mf.album_variant_id
            JOIN albums al ON al.id = av.album_id
            WHERE NOT EXISTS (
                SELECT 1 FROM track_lyrics tl WHERE tl.track_id = t.id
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

            stats["processed"] += 1

            if progress_cb and i % 5 == 0:
                elapsed = time.time() - start
                eta_str = ""
                if i > 0:
                    eta = elapsed / i * (total - i)
                    eta_str = f", ETA {int(eta)}s"
                progress_cb(f"{i+1}/{total}{eta_str}")

            # Skip a lyrics source while it's rate-limited; stop the whole batch
            # only when BOTH available sources are cooling (nothing left to do).
            lrclib_ok = use_lrclib and lrclib_service and not cooling_down('lrclib')
            genius_ok = use_genius and genius_service and not cooling_down('genius')
            if not lrclib_ok and not genius_ok:
                break

            # An 'error' verdict does not take the track out of the candidate
            # set (only a not_found marker does), so it must count as an
            # error, not a not_found — the background drain reads a full
            # error-free batch as progress and would never back off from a
            # failing source otherwise.
            found = False
            failed = False
            if lrclib_ok:
                try:
                    result = lrclib_service.fetch_and_store(
                        db, row.track_id, row.title, row.artist,
                        album_name=row.album,
                        duration=int(row.duration_seconds) if row.duration_seconds else None,
                    )
                    status = result.get("status") if result else "not_found"
                    if status == "error":
                        failed = True
                    elif status != "not_found":
                        found = True
                    time.sleep(0.1)
                except Exception as e:
                    logger.warning("LRCLIB failed: %s", type(e).__name__)
                    logger.debug(f"LRCLIB failed for {row.artist} - {row.title}: {e}")
                    failed = True

            if not found and genius_ok:
                try:
                    result = genius_service.fetch_and_store(
                        db, row.track_id, row.title, row.artist,
                    )
                    status = result.get("status") if result else "not_found"
                    if status == "error":
                        failed = True
                    elif status != "not_found":
                        found = True
                    time.sleep(1.0)
                except Exception as e:
                    logger.warning("Genius failed: %s", type(e).__name__)
                    logger.debug(f"Genius failed for {row.artist} - {row.title}: {e}")
                    failed = True

            if found:
                stats["found"] += 1
            elif failed:
                stats["errors"] += 1
            else:
                stats["not_found"] += 1

            db.commit()

    return stats
