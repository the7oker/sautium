"""Background enrichment loop — since 2026-09-05 the ONLY path that fetches
metadata from public APIs ahead of a person (Last.fm, LRCLIB): what a person
plays, opens or is shown is asked by its own page or play (lastfm.ask_page,
lrclib.ask). Started/stopped by the
`enrichment.background_enabled` user_settings flag (settings.py); the
toggle in More → This machine › Background work flips the same key.

Each pass, in order:
  1. Lyrics (LRCLIB) for the owned tracks missing them, only while the
     owner's "Lyrics for the whole library" is on (off by default since
     2026-12-11, LYRICS-2: a played or opened track's are asked by lrclib.ask)
  2. Last.fm's full set for the top set's artists (sql_queries.LASTFM_TOP_SET)
  3. Last.fm similars for the top set's artists that never had them
  then the text half of the analysis, over what the steps above just wrote:
  4. Text embeddings (BGE-M3) for owned tracks
  5. Lyrics embeddings
  6. Artist-bio + genre-wiki embeddings
  then, on the interval timer only:
  7. Canonize the uncanonized residue (local MB dump, DB-only)
  8. Missing-album reconcile for canonized artists (local MB dump, DB-only)
  9. name_latin backfill for pre-0a phantom rows (pure Python)

Last.fm is asked through the network's Worker within this node's share of
its lookups (since LASTFM-WORKER-1; a fixed monthly budget of the node's own
from 2026-12-09, LASTFM-LAZY-1): the steps here stop at the background's
part of it (lastfm.BACKGROUND_SHARE), and every artist or genre outside the
top set is asked when a person is shown it (lastfm.ask_page / ask_shown /
ask_genre).

Listening statistics are not fetched here any more: since 2026-09-20 they
come from the ListenBrainz statistics dump (lb_dump_load) or arrive as
signed per-artist slices over P2P (desktop/p2p/lb_slice_cycle).

Steps 5-7 moved here on 2026-09-09. They used to belong to the manual
"Analyse library" run, which meant a person had to authorise embedding a
bio this loop had fetched itself — and had no way to know it was owed: the
first node to be asked was sitting on 7.3k unembedded bios. Nothing else
computes these vectors and no peer carries them, so the producer drains
them. The manual run keeps the AUDIO phase, which only a new file creates.

EVERY STEP WAITS WHILE HQPLAYER PLAYS ON THIS MACHINE (since 2026-11-28,
LISTEN-YIELD-1): at each item's seam (_seam) the pass holds on the one
switch, load_meter.listening, and goes on at the stop — never inside a
transaction, never under the canon's locks (the canonize step holds before
it enters algo_canon). HQPlayer's DSP wants the machine more than we do;
on 2026-11-28 this loop's backlog with the canon and the walks behind it
took a listening machine's headroom (B-175). Steps 5-7 also stop mid-run at
the play — within a layer of the model's forward since 2026-12-12
(LISTEN-YIELD-2, B-417: on a Pi's CPU a batch ran 56 s past the play; the
batch is computed again, device.cut_forwards) — and the stop wakes the next
pass at once. They give way to another heavy pass on the accelerator too —
the analysis run, a stream's analysis (device.heavy_pass) — and follow it
when it ends. They wait, too, for the wait after the music (the person's
setting, by default 30 min on a node with no accelerator): the network and
DB steps of the passes meanwhile go on, and the loop's idle wait ends at the
wait's end for them.

Two cadences. The network and model steps DRAIN: a step that came back with
a full batch has a longer queue behind it, so the next pass follows at once
instead of after the interval — a fresh library's bios take minutes, not
days, while the per-call delay still caps the request rate. A short batch
(queue empty, source unavailable, cooldown) hands control back to the
interval timer, which is the backoff. The premise is that every processed
row LEFT the queue; a step whose failed rows stay queued (the lyrics step's
`errors`, the model steps' `failed`) says so and never drains on them — see
_wants_more. The DB-only steps never drain: each is a bounded slice of a
table walk that the timer paces.

The loop ran behind the P2P sync from 2026-09-05 to 2026-09-22 — the first
pass waited for the first `sautium_sync_done`, every later one woke a pass
— while bios, stats and similars travelled between nodes. Since the Last.fm
layer became node-local (2026-09-19) nothing a sync imports is this loop's
input, so the wait and the wake went: the interval, the drain, the playback
falling edge and the canon wake are the cadence.

One-shot per entity: an artist already in its table, marked
`not_found`/`error` in `external_metadata`, or one this process's own code
failed on (lastfm.internal_failures — retried by the next process, never by
the same code) is skipped.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import text

import library_counts
from api_cooldown import cooling_down
from database import get_db_context
from sql_queries import (ARTIST_BIO_DUE, ARTIST_FULL_OWED, ARTIST_LASTFM_EXPIRED, ARTIST_LASTFM_LACKS,
                         LASTFM_TOP_SET)

logger = logging.getLogger(__name__)


# Tunables. These are intentionally module-level constants — there is
# no production reason to make them user-configurable until we have
# data showing the defaults are wrong.
_BATCH_INTERVAL_MIN = 30          # idle sleep between passes; also the DB-only steps' cadence
_DB_RETRY_S = 120                 # DB-only steps with work left (full batch, or blocked by a dump/slice load): retry soon, not next cycle
_LYRICS_PER_BATCH = 50            # tracks asked of LRCLIB per batch (one or two requests each)
_ARTISTS_PER_BATCH = 30           # top-set artists per batch (3 Last.fm requests each)
_SIMILAR_PER_BATCH = 25           # Last.fm artist.getSimilar calls per batch (engaged artists) — the cap that drains a radio-night's phantom qualifications at a bounded rate

_CANONIZE_PER_BATCH = 50          # uncanonized artists distilled per batch (Layer 2: content + phantom)
_DISCOGRAPHY_PER_BATCH = 50       # canonized artists reconciled per batch (local MB dump — DB-only)
_DISCOGRAPHY_STALE_DAYS = 30      # re-sync an artist's discography at most monthly

_NAME_LATIN_PER_BATCH = 50000     # phantom name_latin rows per batch (Phase 0a) — pure-Python transliteration, not API-bound, so far larger than the Last.fm steps

# The text half of the analysis. Model-bound, not API-bound, so the caps are
# batch sizes rather than rate limits — and the encoder is a process-wide
# singleton, so a drain pays its load once and not once per pass. Sized off
# measured throughput on a warm 4090: ~36 texts/s, so a pass spends tens of
# seconds on the GPU, not minutes. _LOCAL_MODEL_SCALE cuts them where that
# arithmetic does not hold.
_TEXT_EMB_PER_BATCH   = 500       # BGE-M3 over owned-track metadata
_LYRICS_EMB_PER_BATCH = 200       # a lyric is chunked into several vectors
_ENRICH_EMB_PER_BATCH = 500       # artist bios + genre wikis, chunked the same way
_LOCAL_MODEL_SCALE    = {"lite": 5}   # profile → batch divisor; CPU encoding is ~an order slower

# ============================================================
# Shared state
# ============================================================

_state_lock = threading.Lock()
_state: Dict[str, Any] = {
    "running": False,            # thread alive
    "cancel": False,             # stop requested
    "current_step": "",          # what the loop is doing right now
    "draining": False,           # network backlog: passes follow at once, no interval sleep
    "waiting": None,             # "listening": held at a seam while HQPlayer plays here
    "after_music": False,        # the text half left for the wait after the music, said in "waiting"
    "last_run_at": None,         # ISO timestamp of last batch end
    "next_run_at": None,         # ISO timestamp of next batch start
    "last_batch": None,          # counts dict from last run_once
    "total": {                   # cumulative counts since process start
        "lyrics": 0,
        "artists": 0,
        "similar": 0,
        "discography": 0,
    },
    "coverage": None,            # the text half's, by kind: {embedded, waiting} (_count_coverage)
}
_thread: Optional[threading.Thread] = None


def _set(**kwargs) -> None:
    with _state_lock:
        _state.update(kwargs)


def _bump(key: str, n: int) -> None:
    if n <= 0:
        return
    with _state_lock:
        _state["total"][key] = _state["total"].get(key, 0) + n


def _cancel_flag() -> bool:
    return bool(_state["cancel"])


def _waiting(held: bool) -> None:
    """The pass is held at a seam, or goes on. A drain held holds no model
    through it: the wait lasts as long as the listening, the time this
    machine's memory is the music's, and the next text half takes the
    encoder again (MODELS-ON-DEMAND-1, beside B-175)."""
    if held:
        _end_the_drain()
    else:
        # The music stopped inside the quiet hours: their line again
        from desktop.p2p import load_meter
        _set(waiting=load_meter.listening.wait_line(quiet=True))
        from routers.settings import notify_library_subscribers
        notify_library_subscribers()


def _said(line: str) -> None:
    """Why the pass waits, on the Sync screen's line through the Library
    channel (LISTENING_WAIT; the quiet hours' line is the loop's own)."""
    _set(waiting=line)
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def _seam() -> bool:
    """Between two items: wait while HQPlayer plays on this machine, then
    whether the loop was stopped. Every item loop of the pass calls it where
    no transaction is open."""
    from desktop.p2p import load_meter
    load_meter.listening.hold(stop=_cancel_flag, on_wait=_waiting, on_line=_said)
    return _cancel_flag()


def _quiet() -> bool:
    from desktop.p2p import load_meter
    return load_meter.listening.quiet


def _text_half_line() -> Optional[str]:
    """Why the text half waits now beside the music — the quiet hours, then
    the wait after the music — or None: the line an idle loop says for it."""
    from desktop.p2p import load_meter
    if not load_meter.listening.holds(quiet=True, tail=True):
        return None
    return load_meter.listening.wait_line(quiet=True, tail=True)


def _heavy_seam() -> bool:
    """A seam of the heavy halves — the text half, the DB steps: the music's,
    then whether the loop was stopped or the quiet hours are on. In the hours
    a heavy half ends there and the loop goes on with its network steps,
    which a night does not hold (QUIET-PI-1 § 0.4); the hours' end wakes it
    for the rest (_on_quiet)."""
    return _seam() or _quiet()


# A wake that lands while a pass is running stays set, so the next wait()
# returns at once and the following pass sees what the waker produced.
_pass_wake = threading.Event()


def wake(reason: str = "") -> None:
    """Run the next pass now instead of at the interval (any thread)."""
    logger.info(f"Background enrichment wake: {reason or 'requested'}")
    _pass_wake.set()


def _wake_on_idle() -> None:
    """The text half gave the accelerator way: its pass follows the others'."""
    wake("the accelerator is free")


# The DB-only steps run on the interval timer — except when something just
# created their work: a canon run that canonized artists leaves
# discographies to reconcile, and that reconcile is what mints the phantom
# albums the P2P sync then fills. Set by main._canon_trigger_worker.
_db_wake = threading.Event()


def wake_db_steps(reason: str = "") -> None:
    """Run the DB-only steps at the next pass, and start that pass now."""
    logger.debug(f"Background enrichment DB-steps wake: {reason or 'requested'}")
    _db_wake.set()
    _pass_wake.set()


def _sleep_until(seconds: int) -> None:
    """Idle until the interval elapses, a wake lands or cancel — stop() sets
    the same event, so it never waits out the interval."""
    if _pass_wake.wait(timeout=seconds):
        _pass_wake.clear()


# ============================================================
# Per-batch steps
# ============================================================

def _step_lyrics(limit: int) -> Dict[str, int]:
    """LRCLIB's lyrics for the owned tracks missing them — only while the
    owner's switch asks for the whole library (routers.settings
    .lyrics_whole_library_on, off unless he turns it on: LYRICS-2). A track
    played or opened has its own asked then (lrclib.ask), whatever the
    switch says."""
    from routers.settings import lyrics_whole_library_on
    if not lyrics_whole_library_on():
        return {}
    from track_enrichment import _fetch_lyrics_batch
    return _fetch_lyrics_batch(limit=limit, cancel_flag=_seam)


def _step_missing_artists(limit: int) -> Dict[str, int]:
    """Fetch what Last.fm's full set (getInfo, getTopTags, getSimilar) still
    lacks (sql_queries.ARTIST_LASTFM_LACKS) for the TOP SET
    (sql_queries.LASTFM_TOP_SET, LASTFM-LAZY-1): the artists of the person's
    own recent listening, then of the owned duration — whose bio is due, of
    whom a passive show fetched only the bio (the `info` row), or a part of
    whose answer is past the Worker's word on how long it may be kept
    (ARTIST_LASTFM_EXPIRED, LASTFM-WORKER-2): the set's copy is refreshed on
    its due, never kept static.
    Everyone else is asked when a person is shown him (lastfm.ask_page,
    ask_shown): the node's share of the network's lookups cannot fetch
    every engaged artist ahead, and the 2026-08-28 rule that every page of the discovery graph
    has a bio before anyone opens it is gone (the owner's word, 2026-12-09).
    In the top set's order; a history import's artists enter it only by
    their recent listening.

    Every row counted in `processed` left the queue: a bio row, a marker,
    or — for a failure in our own code — this process's exclusion list
    (lastfm.internal_failures). An unavailable source, or the background's
    part of the node's share spent, ends the batch with the row unmarked,
    for the next pass.
    """
    from lastfm import (ARTIST_PARTS, BACKGROUND, LastFmService, budget_left, claim,
                        internal_failures, note_internal_failure, release)

    stats = {"processed": 0, "success": 0, "not_found": 0, "errors": 0, "by_mbid": 0}
    lastfm = LastFmService(BACKGROUND)

    sql = text(f"""
        SELECT a.id, a.name
        FROM ({LASTFM_TOP_SET}) top
        JOIN artists a ON a.id = top.artist_id
        WHERE ({ARTIST_BIO_DUE} OR {ARTIST_FULL_OWED} OR {ARTIST_LASTFM_EXPIRED})
        AND a.id <> ALL(CAST(:skip AS uuid[]))
        ORDER BY top.rank
        LIMIT :batch
    """)

    # What he lacks is read under his claim: a page may have fetched him
    # since the batch was read
    lacking = text(f"""
        SELECT ({ARTIST_BIO_DUE} OR {ARTIST_FULL_OWED} OR {ARTIST_LASTFM_EXPIRED}) AS due, {ARTIST_LASTFM_LACKS}
        FROM artists a WHERE a.id = :id
    """)

    with get_db_context() as db:
        rows = db.execute(sql, {"batch": int(limit),
                                "skip": internal_failures("artist")}).fetchall()
        if not rows:
            return stats
        logger.info(f"Background: {len(rows)} top-set artists queued for Last.fm")
        db.commit()     # the candidates' read ends: no transaction at a seam

        for row in rows:
            if _seam():
                break
            entity = ("artist", str(row.id))
            if not claim(entity):
                continue        # a page or playback is fetching him
            try:
                now = db.execute(lacking, {"id": row.id}).first()
                db.commit()
                parts = (tuple(p for p in ARTIST_PARTS if now._mapping[p])
                         if now is not None and now.due else ())
                if not parts:
                    continue    # a page fetched him, or a sweep removed him, since the batch was read
                # An artist's lacking calls are begun only whole
                left = budget_left(BACKGROUND)
                if left is not None and left < len(parts):
                    stats["unavailable"] = True
                    break
                try:
                    result = lastfm.enrich_artist(db, row.id, row.name, parts)
                except Exception as e:
                    logger.error(f"Background artist failed for {row.name}: {e}", exc_info=True)
                    db.rollback()
                    note_internal_failure("artist", row.id)
                    stats["errors"] += 1
                    result = None
            finally:
                release(entity)
            if result is not None:
                if result["status"] == "unavailable":
                    logger.info("Background artists: Last.fm unavailable — ending batch")
                    stats["unavailable"] = True
                    break
                if result["status"] == "success":
                    stats["success"] += 1
                    stats["by_mbid"] += result["by_mbid"]
                elif result["status"] == "not_found":
                    stats["not_found"] += 1
                else:
                    stats["errors"] += 1
            stats["processed"] += 1

    return stats


def _step_similar_artists(limit: int) -> Dict[str, int]:
    """Fetch Last.fm similar-artist lists for the top set's artists that
    never had them. Delegates to lastfm.backfill_similar — one source of
    truth for the candidate rule."""
    from lastfm import backfill_similar

    try:
        return backfill_similar(limit=int(limit), cancel_flag=_seam)
    except Exception as e:
        logger.error(f"Background similar backfill failed: {e}")
        return {"processed": 0, "stored": 0, "errors": 1}


def _step_canonize(limit: int) -> Dict[str, int]:
    """Distill the uncanonized residue (Layer 2 entry point): owned artists via
    content overlap, trackless phantoms via genre overlap. Runs before
    discography so freshly-canonized artists get their shelves the same batch."""
    from canon import distill_uncanonized

    try:
        out = distill_uncanonized(limit=int(limit))
    except Exception as e:
        logger.error(f"Background canonize failed: {e}")
        return {"canonized": 0, "errors": 1}
    ph = out.get("phantom") or {}
    out["canonized"] = ph.get("canonized", 0)
    # A full batch on either layer means more residue behind it — a fresh
    # node lands hundreds of slice-fed phantoms at once.
    if (ph.get("phantoms", 0) >= limit
            or (out.get("content") or {}).get("pending", 0) >= limit):
        out["retry_soon"] = True
    return out


def _step_sync_discographies(limit: int) -> Dict[str, int]:
    """Reconcile missing-album discovery for canonized artists whose data
    is stale (`_DISCOGRAPHY_STALE_DAYS`), in `stale_canonized_artists`
    priority order: listened artists first, then artists similar to them,
    then the rest — relevant shelves refresh first after a dump reload
    un-stamps everyone. With the MB dump loaded this is pure local-DB
    work; `mb_loading` (a dump reload holds the advisory lock) ends the
    batch early. On a node with slices an artist's sync may wait for
    MusicBrainz's answers (`waiting`): the batch goes on, and the answers'
    arrival wakes the DB steps for it (main._register_mb_wakers).
    """
    from discography import stale_canonized_artists, sync_artist_discography

    # `retry_soon`: work is left — the step could not do it (API cooldown,
    # a dump or slice load holding the lock) or a full batch says more is
    # queued — so the loop comes back in _DB_RETRY_S instead of leaving
    # the reconcile to the next interval. A fresh node canonizes hundreds
    # of artists in minutes; at 50 per interval their shelves took hours.
    stats = {"processed": 0, "new_albums": 0, "errors": 0}

    # A node with slices confirms each shelf with MusicBrainz, which answers
    # nothing while its cooldown holds — the step waits it out whole. A dump
    # node never asks, so never arms it.
    if cooling_down('musicbrainz'):
        stats["retry_soon"] = True
        return stats

    rows = stale_canonized_artists(limit=int(limit),
                                   stale_days=_DISCOGRAPHY_STALE_DAYS)
    if not rows:
        return stats
    logger.info(f"Background: {len(rows)} canonized artists queued for discography reconcile")

    for row in rows:
        if _heavy_seam():
            break
        stats["processed"] += 1
        try:
            result = sync_artist_discography(row["id"], row["name"])
            if result.get("status") == "mb_loading":
                logger.info("Background discography: a dump load holds the tables — ending batch")
                stats["retry_soon"] = True
                break
            stats["new_albums"] += result.get("new", 0)
        except Exception as e:
            logger.error(f"Background discography failed for {row['name']}: {e}")
            stats["errors"] += 1

    # Drain only while the batch still carried WANTED artists (listened,
    # seeded, similar to listened). Tier 3 — every other canonized artist —
    # is the ungated fan-out: each reconciled discography credits more
    # artists, whose canon mints more names, whose discographies credit
    # more. Its only bound is the interval, so it keeps it: 50 per 30 min,
    # never 50 per 2 min (a fresh node went 21k → 94k phantom tracks in 40
    # minutes when it did).
    if (stats["processed"] >= int(limit)
            and any(int(r.get("tier", 3)) < 3 for r in rows)):
        stats["retry_soon"] = True
    return stats


# ============================================================
# Loop
# ============================================================

def _step_lastfm_cap() -> Dict[str, int]:
    """The Last.fm layer's cap (lastfm_layer.keep_to_cap, LASTFM-WORKER-2):
    the node's copy of Last.fm held to the Worker's clock and to 50 MB. A
    whole step at each pass, as the selection and the cap read the layer
    whole: idempotent, so a pass that finds nothing past its time removes
    nothing. Its one long part, the first pass's pins of the vectors made
    before 121, waits for the music between its batches."""
    import lastfm_layer
    with get_db_context() as db:
        return lastfm_layer.keep_to_cap(db, stop=_heavy_seam)


def _step_backfill_name_latin(limit: int) -> Dict[str, int]:
    """Backfill name_latin/title_latin for phantom rows minted before Phase 0a.

    Pure-Python transliteration + DB write (no external API), so it runs in
    large batches. NULL-gated, and a row read under the current reading rule
    is never read again (`latin_read_rev`), so it's idempotent and a name with
    no Latin form costs one read. Owned rows are handled once by the backfill_name_latin CLI;
    new rows are filled at write time (models event + raw choke-points)."""
    from backfill_name_latin import backfill_phantom, backfill_aliases, backfill_filetag_aliases

    out: Dict[str, int] = {}
    for tbl in ("artists", "albums", "tracks"):
        if _heavy_seam():
            break
        try:
            out[tbl] = backfill_phantom(tbl, limit=limit)
        except Exception as e:
            logger.error(f"name_latin backfill failed for {tbl}: {e}")
            out[tbl] = 0
    if not _heavy_seam():
        try:
            out["aliases"] = backfill_aliases(limit=limit)                   # 0b: CJK alt readings
            out["filetag_aliases"] = backfill_filetag_aliases(limit=limit)   # 0b: human file tags
        except Exception as e:
            logger.error(f"alias backfill failed: {e}")
            out["aliases"] = 0
    return out


_NETWORK_STEPS = (
    # (state key, step, batch cap, stats key folded into the running totals,
    #  gated on the Last.fm cooldown, stats keys whose rows STAY queued —
    #  see _wants_more)
    ("lyrics",      _step_lyrics,          _LYRICS_PER_BATCH,      "found",   False, ("errors",)),
    ("artists",     _step_missing_artists, _ARTISTS_PER_BATCH,     "success", True,  ()),
    # The top set's similars that never had getSimilar. Last of the network
    # steps, so the stubs it mints go straight into canonize when the DB
    # steps follow in the same pass. A genre's text is asked by its page
    # alone (lastfm.ask_genre, LASTFM-LAZY-1).
    ("similar",     _step_similar_artists, _SIMILAR_PER_BATCH,     "stored",  True,  ()),
)


def _forward_stop() -> bool:
    """What leaves a model step's forward at its next module
    (device.cut_forwards; on a CPU a batch is minutes, B-417): the loop's
    own cancel, HQPlayer starting to play here, the quiet hours or the wait
    after the music (load_meter.listening). A forward cut so writes nothing
    of its batch, which the next pass computes again. Another heavy pass
    waiting for the accelerator is not among them: it is given the lane at
    the batch's seam, so a stream's analysis every few minutes never keeps a
    batch from its end."""
    from desktop.p2p import load_meter
    return _cancel_flag() or load_meter.listening.holds(quiet=True, tail=True)


def _model_cancel() -> bool:
    """Stop signal for the model steps, read at each batch's seam: what
    cuts a forward (_forward_stop), or another heavy pass waiting for the
    accelerator (the analysis run, a stream's analysis)."""
    import device
    return _forward_stop() or device.heavy_pass_wanted()


def _step_text_embeddings(limit: int) -> Dict[str, Any]:
    from text_embeddings import generate_text_embeddings
    return generate_text_embeddings(limit=limit, cancel_flag=_model_cancel)


def _step_lyrics_embeddings(limit: int) -> Dict[str, Any]:
    from lyrics_embeddings import generate_lyrics_embeddings
    return generate_lyrics_embeddings(limit=limit, cancel_flag=_model_cancel)


def _step_enrichment_embeddings(limit: int) -> Dict[str, int]:
    """Artist bios + genre wikis. The generator caps EACH of the two, so the
    pair reports up to 2 x limit and the drain check reads it as one batch —
    over-eager by at most one extra pass, which the next short batch ends."""
    from enrichment_embeddings import generate_all_enrichment_embeddings
    out: Dict[str, int] = {}
    for part in generate_all_enrichment_embeddings(
            limit=limit, cancel_flag=_model_cancel).values():
        for key, value in part.items():
            if isinstance(value, int):
                out[key] = out.get(key, 0) + value
    return out


_LOCAL_MODEL_STEPS = (
    # (state key, step, batch cap)
    ("text_emb",   _step_text_embeddings,       _TEXT_EMB_PER_BATCH),
    ("lyrics_emb", _step_lyrics_embeddings,     _LYRICS_EMB_PER_BATCH),
    ("enrich_emb", _step_enrichment_embeddings, _ENRICH_EMB_PER_BATCH),
)


def _wants_more(stats: Dict[str, int], limit: int,
                stuck: Tuple[str, ...] = ()) -> bool:
    """A full batch means the queue behind it is longer than the batch, so
    the next pass follows at once; a short one (queue drained, source
    unavailable, cancel) hands control back to the timer.

    The premise is that every processed row LEFT the queue, or the next
    pass drains on the same rows forever. The Last.fm steps guarantee it: a
    written row, a not_found/error marker, a `last_similar_sync` stamp, or
    — for a failure in our own code — lastfm.internal_failures, which their
    candidate queries exclude. `stuck` names the stats keys of a step that
    cannot: the lyrics step's `errors` (a failed track keeps its place) and
    the model steps' `failed` (an unembedded track likewise). A batch
    holding any of those waits out the interval — the timer is the backoff
    from a failing source or model. Reading `errors` for every step was
    what let one bug of ours, uncached and alphabetically first, end every
    artist batch and hold the step to a batch per interval."""
    if stats.get("processed", 0) < limit:
        return False
    return not any(stats.get(key) for key in stuck)


def _background_spent() -> bool:
    """Nothing for the background to ask Last.fm by: the node has no birth
    certificate for the Worker, or the background's part of its share is
    spent."""
    from lastfm import BACKGROUND, available, budget_left
    if not available():
        return True
    left = budget_left(BACKGROUND)
    return left is not None and left < 1


def _run_network_steps() -> Tuple[Dict[str, Any], bool]:
    """One batch of every network step, in order. Returns the per-step
    stats and whether any step still has a backlog behind it."""
    summary: Dict[str, Any] = {}
    backlog = False
    lastfm_down = False
    for key, step, limit, total_key, lastfm_gated, stuck in _NETWORK_STEPS:
        if _seam():
            break
        # One verdict on Last.fm per pass: a step that found it unavailable
        # spares the steps behind it their own retries, and a background
        # whose part of the node's share is spent begins none
        # (lastfm.BACKGROUND_SHARE).
        if lastfm_gated and (lastfm_down or cooling_down('lastfm') or _background_spent()):
            summary[key] = {}
            continue
        _set(current_step=key)
        stats = step(limit)
        summary[key] = stats
        _bump(key, stats.get(total_key, 0))
        backlog = backlog or _wants_more(stats, limit, stuck)
        if lastfm_gated and stats.get("unavailable"):
            lastfm_down = True
    return summary, backlog


def _run_local_model_steps() -> Tuple[Dict[str, Any], bool]:
    """The text half of the analysis: embeddings for track metadata, lyrics,
    artist bios and genre wikis.

    It belongs here because it is work THIS loop creates. The bio was fetched
    two steps up, the lyric one step up; no peer carries these vectors (they
    are not sync categories) and nothing else computes them. Before the loop
    drained them, the pool grew silently until a human happened to press
    "Analyse library" — 7.3k unembedded bios on the first node that looked,
    and no way for its owner to know. Asking a person to authorise work the
    machine created and knows how to do is not a decision, it is a chore.

    Model-bound rather than network-bound, but the same drain contract: a
    full batch means more behind it, and the encoder is a process-wide
    singleton (text_embedder.get_text_embedder), so consecutive passes pay
    the load once. A node with no ML runtime has nothing
    to run at all."""
    summary: Dict[str, Any] = {}
    import hardware_profile
    profile = hardware_profile.resolve()
    if not profile.ml_available:
        return summary, False
    if _heavy_seam():
        return summary, False
    # The profile governs compute (CLAUDE.md): lite encodes on the CPU,
    # where the same slice costs an order of magnitude more wall-clock.
    # Smaller slices there — same queue, more passes, a machine that stays
    # usable while it drains.
    scale = _LOCAL_MODEL_SCALE.get(profile.name, 1)

    # The accelerator is one heavy pass's at a time, and this half is the one
    # that gives way: it never waits behind the analysis run, and it stops at
    # its next batch when another pass asks (_model_cancel). Either way the
    # pass after the others is woken, not timed.
    import device
    with device.heavy_pass("the background text half", wait=False) as held:
        if not held:
            device.call_when_idle(_wake_on_idle)
            logger.debug("text half yields: the accelerator is busy")
            return {"text_half": {"held": "accelerator"}}, False
        _hold_text_for_the_drain()
        backlog = False
        with device.cut_forwards(_forward_stop):
            for key, step, cap in _LOCAL_MODEL_STEPS:
                if _model_cancel():
                    break
                limit = max(20, cap // scale)
                _set(current_step=key)
                stats = step(limit)
                summary[key] = stats
                backlog = backlog or _wants_more(stats, limit, ("failed",))
        if device.heavy_pass_wanted():
            device.call_when_idle(_wake_on_idle)
    return summary, backlog


# The text encoder's hold for a drain of the loop: from the first pass whose
# text half runs to the first pass that leaves no backlog, a seam held while
# HQPlayer plays (_waiting) or the loop's stop.
# Not each pass: while the network steps drain, every pass embeds the few
# bios it fetched, and a give-back per pass would load BGE-M3 again at each
# (MODELS-ON-DEMAND-1 Q6). The loop's thread alone touches it.
_drain_hold = None


def _count_coverage() -> Dict[str, Dict[str, int]]:
    """The text half's coverage, by kind: what is embedded and what its step
    would take next — counted by each step's own pick (`pending_sql`), so
    "waiting" is the step's queue and never a second guess of it."""
    import enrichment_embeddings
    import lyrics_embeddings
    import text_embeddings
    with get_db_context() as db:
        return {"tracks": text_embeddings.coverage(db), "lyrics": lyrics_embeddings.coverage(db),
                **enrichment_embeddings.coverage(db)}


_recount_lock = threading.Lock()


def recount() -> None:
    """Count the text half's coverage again for This machine's rows, where
    the text model runs here; the caller's Library wake says it. About 0.2 s
    on a library of 38k tracks (BG-ROWS-1), so it is counted where vectors
    are made (a pass's end, an analysis run's end) and when the owned set
    changes (_LIBRARY_CHANGED) — never at a page's read, which a
    scan asks for several times a second. A read for the page, as the page's
    own: it does not wait for the music. Two at once count in turn, so the
    later count's figures are the ones kept. A count that fails leaves the
    figures it would have replaced and the work of its caller, the loop's DB
    steps above all, as they were."""
    import hardware_profile
    if not hardware_profile.resolve().ml_available:
        return
    try:
        _count_now()
    except Exception as e:
        logger.error(f"Counting the text embeddings failed: {e}", exc_info=True)


def _count_now() -> None:
    with _recount_lock:
        _set(coverage=_count_coverage())


# The library's own word that its owned set changed (library_counts'
# listener): a scan's end (every exit of the scan queue — an import, a prune,
# a copy set aside as away — and an HQPlayer library's import that added
# files) and files removed (the media_files and hqp_library_files delete
# triggers, a copy set aside, a track's id the canon rewrote); and each
# (re)connect, which sweeps what was said while nobody listened.
_LIBRARY_CHANGED = ("sautium_scan_done", "sautium_files_removed")


def models_arrived() -> None:
    """The text model runs here — from the loop's start, or from the moment a
    launcher's model stack attached (ml_stack.attach): the library's word from
    here on, then the loop's first figures — before a first pass a listen may
    hold for hours — said; a word during this count is counted again. A
    stopped loop takes none: its start does this."""
    if not _state["running"]:
        return
    library_counts.subscribe(_recount_and_say, _LIBRARY_CHANGED)
    recount()
    from routers.settings import notify_library_subscribers
    notify_library_subscribers()


def _recount_and_say() -> None:
    """The count at the library's word, on its listener's thread: a failure
    is recount's to log, never the shared listener's to end on; the next
    word or pass's end counts again."""
    from routers.settings import notify_library_subscribers
    recount()
    notify_library_subscribers()


def _hold_text_for_the_drain() -> None:
    global _drain_hold
    if _drain_hold is None:
        import model_cache
        _drain_hold = model_cache.Hold("text", "the background text half's drain")


def _end_the_drain() -> None:
    global _drain_hold
    hold, _drain_hold = _drain_hold, None
    if hold is not None:
        hold.end()


def _run_db_steps() -> Dict[str, Any]:
    """The DB-only steps — canonize, discography reconcile, name_latin
    backfill. Timer-paced regardless of network backlog: each is a bounded
    slice of a table walk, not a queue with an end."""
    summary: Dict[str, Any] = {}
    # Held here, before algo_canon: never inside it, where the wait would
    # hold the canon's lock and the dump's across the whole listen
    if _heavy_seam():
        return summary

    # Layer 2: distill uncanonized artists (content + phantom) BEFORE
    # discography, so a freshly-canonized artist gets its shelf this pass.
    # Defer canon while a dump op is downloading/loading — it would read a stale or
    # half-TRUNCATEd dump and watermark artists out of the dump's own fresh pass.
    try:
        from routers.settings import mb_load_active
        _dump_busy = mb_load_active()
    except Exception:
        _dump_busy = False
    if _dump_busy:
        summary["retry_soon"] = True
    else:
        from canon import algo_canon
        # priority over AI; holds the dump lock for the run. Another canon run
        # holding it is waited for until the loop's stop, never past it
        with algo_canon(stop=_cancel_flag) as _ok:
            if _ok and not _cancel_flag():
                _set(current_step="canonize")
                summary["canonize"] = _step_canonize(_CANONIZE_PER_BATCH)
                _bump("canonize", summary["canonize"].get("canonized", 0))
                if summary["canonize"].get("retry_soon"):
                    summary["retry_soon"] = True

    if _heavy_seam():
        return summary

    # NOTE: the AI canonization tier is NOT run on this timer — it's LLM-slow
    # and re-attempting the same residue every cycle would burn tokens. It is
    # EVENT-triggered instead (once per dump load + once per scan, new files
    # only), async in the background via routers.settings.start_aicanon_job,
    # plus the manual "Run now" button. See the AI assistant screen.

    # Re-enabled 2026-06-12: discography moved from Deezer to the local MB
    # dump — the "no automatic crawling" reason for the 2026-06-02 disable is
    # gone (reconcile is DB-only; dump-less nodes end the batch on the first
    # MB API rate limit).
    _set(current_step="discography")
    summary["discography"] = _step_sync_discographies(_DISCOGRAPHY_PER_BATCH)
    _bump("discography", summary["discography"].get("new_albums", 0))
    if summary["discography"].get("retry_soon"):
        summary["retry_soon"] = True

    if _heavy_seam():
        return summary

    # Phase 0a: drain pre-0a phantom rows into name_latin so cross-script search
    # reaches them too. Runs last — canonize/discography mint new phantoms (already
    # filled at write time); this catches up the millions minted before 0a landed.
    _set(current_step="name_latin")
    summary["name_latin"] = _step_backfill_name_latin(_NAME_LATIN_PER_BATCH)
    _bump("name_latin", sum(summary["name_latin"].values()))

    if _heavy_seam():
        return summary

    # After the network steps of the same pass, which refresh the top set's
    # copy and store what pages asked: what is left past its 30 days goes
    _set(current_step="lastfm_cap")
    summary["lastfm_cap"] = _step_lastfm_cap()

    # MB canonicalization is NOT a background step — it runs at its real trigger
    # points (post-scan, post-MB-dump-load) against the local dump. The background
    # loop is reserved for the future P2P-carrier canon (a node without the dump
    # asking a carrier peer); add it here when that lands.

    return summary


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _on_listening(active: bool) -> None:
    """HQPlayer stopped playing here: the next pass runs now. A pass held at
    a seam goes on by itself; this is for the text half a play cut short
    and for a pass that came to the interval meanwhile — without it a node
    played in half-hour stretches would embed almost nothing. A play while
    an idle loop says the wait after the music ends that wait: a pass now,
    held at its first seam, says the music's line instead (the loop's line
    is its own thread's to set)."""
    if not active:
        wake("HQPlayer stopped")
    elif _state["after_music"]:
        wake("HQPlayer plays: the wait after the music is over")


def _on_tail() -> None:
    """The person changed the wait after the music: a pass now reads it."""
    wake("the wait after the music changed")


def _on_quiet(on: bool) -> None:
    """The quiet hours' line changed: the loop's says it from now, an idle
    loop's too — until when, or nothing once they ended. At their end the
    text half and the DB steps they deferred run now, not at the interval."""
    from desktop.p2p import load_meter
    from routers.settings import notify_library_subscribers
    _set(waiting=load_meter.listening.wait_line(quiet=True))
    notify_library_subscribers()
    if not on:
        _db_wake.set()
        wake("the quiet hours ended")


def _loop() -> None:
    """One pass = a batch of every network step, then — when the interval
    timer says so — the DB-only steps. A pass that left a network backlog
    behind is followed by the next one at once (drain); otherwise the loop
    idles until the interval elapses or a wake lands. Exits when cancel is
    set."""
    logger.info("Background enrichment loop started")
    from desktop.p2p import load_meter
    db_due_at = 0.0        # the first pass runs the DB steps too
    minted = False         # canon work created since the last NOTIFY
    grew = False           # new phantom tracks minted since the last sync request
    try:
        # Inside the try: a loop that cannot begin ends as one that stopped
        import hardware_profile
        hardware_profile.into_the_share()
        # A stopped loop's figures are not this one's
        _set(coverage=None)
        if hardware_profile.resolve().ml_available:
            models_arrived()
        load_meter.listening.subscribe(_on_listening)
        load_meter.listening.subscribe_quiet(_on_quiet)
        load_meter.listening.subscribe_tail(_on_tail)
        while not _cancel_flag():
            backlog = False
            db_ran = False
            try:
                # Once a day, on a node with a host agent: newer releases
                from routers import host as host_router
                host_router.check_if_due()
                batch, backlog = _run_network_steps()
                # In the quiet hours the heavy halves wait for their end, and
                # the text half for the wait after the music's: the encoder
                # goes back meanwhile, and the line says until when
                quiet = _quiet()
                held = _text_half_line()
                if held is not None:
                    _end_the_drain()
                _set(waiting=held, after_music=held is not None and not quiet)
                # After the network steps, so a bio or lyric fetched in this
                # pass is embedded in this pass.
                if not _cancel_flag() and held is None:
                    local, local_backlog = _run_local_model_steps()
                    batch.update(local)
                    backlog = backlog or local_backlog
                if not _cancel_flag() and not quiet and (time.time() >= db_due_at
                                                         or _db_wake.is_set()):
                    _db_wake.clear()
                    batch.update(_run_db_steps())
                    db_due_at = time.time() + (
                        _DB_RETRY_S if batch.get("retry_soon")
                        else _BATCH_INTERVAL_MIN * 60)
                    db_ran = True
                # What the text half embedded and what the steps fetched for
                # it, said at the pass's end below
                if not _cancel_flag():
                    recount()
            except Exception as e:
                logger.error(f"Background batch failed: {e}", exc_info=True)
                batch = {"error": str(e)}
            # What the pass fetched, embedded, canonized and minted moves the
            # screens' figures, a cancelled or failed pass's too
            library_counts.moved()

            next_at = None if backlog else datetime.fromtimestamp(
                time.time() + _BATCH_INTERVAL_MIN * 60, tz=timezone.utc,
            ).isoformat()
            _set(last_batch=batch, last_run_at=_now_iso(), next_run_at=next_at,
                 draining=backlog)

            # Wake the Library channel: this pass changed what the UI reads
            # from it — the Sync screen's background-enrichment block, and
            # the guidance trail, which has to learn that the pool of work
            # grew without anyone touching the library. A producer that
            # mutates state and tells nobody is exactly what forces a client
            # onto a timer. notify_* swallows a closed subscriber loop.
            from routers.settings import notify_library_subscribers
            notify_library_subscribers()

            # The DB steps shed seals (canon re-keys) and bind tracks to
            # recordings. The network steps write nothing signable since the
            # Last.fm layer became node-local (2026-09-19), so only a pass
            # with DB steps is a producer.
            if db_ran:
                import notary
                notary.wake("background pass")

            # A pass that minted artists (similars, streaming stubs) just
            # created canon work that a dump-less node can only do with
            # peer slices. Tell the launcher instead of letting the freshly
            # minted names sit out its 6-hour timer — at most once per DB
            # cycle while draining, not once per pass: the launcher's slice
            # fetch has no dedupe of its own.
            minted = minted or bool((batch.get("artists") or {}).get("success")
                                    or (batch.get("similar") or {}).get("stored"))
            # New phantom albums (discography reconcile on the MB dump) mint
            # tracklists: tracks the P2P sync has never asked about — on a
            # fresh node a seed's 500 tracks become 20k within minutes. Ask
            # for a sync now rather than at the interval; the launcher merges
            # and serialises concurrent requests. A similar-artist stub has no
            # track: nothing of it is in a gap set, and no peer could answer
            # for it (its canon work wakes the slice cycle above).
            grew = grew or bool((batch.get("discography") or {}).get("new_albums"))
            if (minted or grew) and (db_ran or not backlog):
                try:
                    from db_pool import db_execute
                    if minted:
                        db_execute("NOTIFY sautium_enrich_done")
                    if grew:
                        db_execute("NOTIFY sautium_sync_request")
                except Exception as e:
                    logger.debug(f"enrich notify failed: {e}")
                minted = grew = False

            # A text half the wait after the music held, and the wait ended
            # while the DB steps ran (minutes on a Pi): its pass now, never
            # at the next interval
            if backlog or (_state["after_music"] and _text_half_line() is None):
                continue

            _end_the_drain()
            _set(current_step="idle")
            # The wait after the music ends at a time, which no one else
            # says: the idle wait's own timeout, for the text half it held
            left = load_meter.listening.tail_left()
            _sleep_until(_BATCH_INTERVAL_MIN * 60 if left is None
                         else min(_BATCH_INTERVAL_MIN * 60, left))
    finally:
        library_counts.unsubscribe(_recount_and_say)
        _end_the_drain()
        load_meter.listening.unsubscribe(_on_listening)
        load_meter.listening.unsubscribe_quiet(_on_quiet)
        load_meter.listening.unsubscribe_tail(_on_tail)
        _set(running=False, current_step="", next_run_at=None, draining=False, waiting=None,
             after_music=False)
        logger.info("Background enrichment loop stopped")


# ============================================================
# Public API
# ============================================================

def start() -> bool:
    """Start the loop in a daemon thread. No-op if already running."""
    global _thread
    with _state_lock:
        if _state["running"]:
            return False
        _state["running"] = True
        _state["cancel"] = False
        _state["current_step"] = "starting"

    _thread = threading.Thread(
        target=_loop, name="background-enrichment", daemon=True,
    )
    _thread.start()
    logger.info("Background enrichment thread spawned")
    return True


def stop() -> bool:
    """Request loop shutdown. Returns immediately; the thread exits at its
    next seam — at once from the interval's wait, a hold on the music or a
    wait for another canon run's lock. No-op if not running."""
    with _state_lock:
        if not _state["running"]:
            return False
        _state["cancel"] = True
    from desktop.p2p import load_meter
    _pass_wake.set()
    load_meter.listening.interrupt()
    canon = sys.modules.get("canon")
    if canon is not None:           # no canon imported: no wait for its lock
        canon.wake_waiters()
    logger.info("Background enrichment stop requested")
    return True


def join() -> None:
    """The node's stop, after stop(): wait for the loop's thread to end at
    its seam — a model's forward is left at its next module (_forward_stop)
    — with no timeout: a thread still inside torch when the interpreter
    finalizes aborts the process (B-293). Said first, with the step it is on,
    when one is under way."""
    thread = _thread
    if thread is None or not thread.is_alive():
        return
    step = _state["current_step"]
    if step not in ("", "idle"):
        logger.info("Stopping: waiting for the background enrichment to finish its batch (%s)", step)
    thread.join()


def is_running() -> bool:
    return bool(_state["running"])


def status() -> Dict[str, Any]:
    """Snapshot of loop state for the UI."""
    import hardware_profile
    text_model = hardware_profile.resolve().models
    with _state_lock:
        return {
            "running":      _state["running"],
            "current_step": _state["current_step"],
            "draining":     _state["draining"],
            "waiting":      _state["waiting"],
            "last_run_at":  _state["last_run_at"],
            "next_run_at":  _state["next_run_at"],
            "last_batch":   _state["last_batch"],
            "totals":       dict(_state["total"]),
            "interval_min": _BATCH_INTERVAL_MIN,
            # The text half: whether its model runs here (on, or the owner's
            # switch off, or absent), and its coverage at the last pass
            "text_model":   text_model,
            "coverage":     _state["coverage"],
        }
