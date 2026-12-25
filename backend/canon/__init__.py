"""Layer 2 — canonicalization.

One home for turning raw artists/albums (owned and out-of-catalog phantom) into
canonical MusicBrainz identities, organized by purpose:

  match      — general candidate-finding (name → MB MBIDs); shared by all algos
  identity   — deterministic UUID (re)writes / merges (the base primitives)
  split      — collaboration splitting (feat./vs./…)
  content    — content-overlap canon for OWNED artists (track verification)
  phantom    — genre-overlap canon for TRACKLESS phantom artists
  genres     — MB album-genre materialization (folded into canon)
  migrations — one-shot historical sweeps + Pass-1 normalization orchestrator
  pipeline   — distill_uncanonized(): the orchestrator entry point

Layer 1 (lastfm enrichment) feeds phantoms in; Layer 3 (discography) fills
missing albums for whatever this layer canonizes.
"""
import logging
import threading
from contextlib import contextmanager

# Canon-mutation concurrency. The algorithmic tiers (canonicalize_pending /
# distill_uncanonized) and the AI tier (ai_canonize) both rewrite the SAME
# uncanonized residue via recanonicalize_artist (DELETE source + cascade UUIDs +
# merge); run concurrently they deadlock or half-process an artist. Algorithmic has
# PRIORITY (it's fast + free; the AI tier is slow + paid), so it PREEMPTS the AI:
#   • algo_canon()   — algorithmic call sites run inside this. Flags intent (so the
#                      AI worker bails between batches) then holds _mutate_lock; it
#                      waits at most one AI batch's brief DB-write phase, never an
#                      LLM call, so it effectively goes first.
#   • ai_mutations() — the AI worker holds this ONLY around each batch's DB writes;
#                      the (slow) LLM call stays lock-free so algorithmic never
#                      waits on the network.
#   • ai_should_yield() — the AI worker checks this between batches and aborts the
#                      run when algorithmic wants to go.
# Used at the THREAD CALL SITES (scan, dump post-load, background loop) + inside the
# AI batch loop — never nested inside a held canon function, so no re-entrancy.
_mutate_lock = threading.Lock()
# Every release of _mutate_lock is told here, and so is a stop (wake_waiters):
# a waiter whose pass may be stopped (algo_canon's `stop`) waits on this, so the
# node's stop never waits out another party's whole canon run (B-293)
_mutate_released = threading.Condition()
_algo_wants = 0                       # how many algorithmic runs are waiting/active
_algo_wants_lock = threading.Lock()
# What runs when the last algorithmic run lets go, by name: the AI work it
# preempted (routers.settings resumes the artists a yielded AI run gave up).
_on_algo_released: dict = {}
_on_algo_wrote: dict = {}             # ... and what only a run that wrote something is a word to
_algo_passes = 0                      # passes of several runs under way (algo_pass)
_let_go = _wrote = False              # a run let go, one of them wrote, since those were last called


def on_algo_released(name: str, fn, *, wrote: bool = False) -> None:
    """`fn` follows the last algorithmic run's end (a pass's, algo_pass);
    `wrote`: only where a run wrote something."""
    (_on_algo_wrote if wrote else _on_algo_released)[name] = fn


class _Run:
    """What algo_canon gives its block: true where the run may go. `wrote` is
    True until the run says otherwise, so one that says nothing is a word to
    everyone."""

    def __init__(self, may: bool) -> None:
        self.may = self.wrote = may

    def __bool__(self) -> bool:
        return self.may


def _released() -> None:
    """What follows a run's end, called once the last run and the last pass
    are over: on the thread that ends them, its locks let go. A failure there
    is its own, never the caller's."""
    global _let_go, _wrote
    with _algo_wants_lock:
        if not _let_go or _algo_wants or _algo_passes:
            return
        due = {**_on_algo_released, **(_on_algo_wrote if _wrote else {})}
        _let_go = _wrote = False
    for name, fn in due.items():
        try:
            fn()
        except Exception:
            logging.getLogger(__name__).exception("on_algo_released %s failed", name)


@contextmanager
def algo_pass():
    """Runs that are one pass's, the canon's lock let go between them (a batch
    of imported names): what follows a run's end follows the pass's, once —
    the pictures' re-check alone is a second on a library with thousands."""
    global _algo_passes
    with _algo_wants_lock:
        _algo_passes += 1
    try:
        yield
    finally:
        with _algo_wants_lock:
            _algo_passes -= 1
        _released()


@contextmanager
def _dump_lock_held():
    """Hold MB_LOAD_LOCK_KEY SHARED for the block on a dedicated connection, so
    the dump loader's BLOCKING exclusive pg_advisory_lock waits for us before it
    TRUNCATEs the mb_* tables — while other readers (a discography reconcile, a
    slice import) go on beside us. Yields True if acquired, False if a dump load
    currently holds it (the caller must not read mb_* — skip/abort). Autocommit
    so the held connection isn't idle-in-transaction."""
    from db_pool import get_conn
    from mb_dump_load import MB_LOAD_LOCK_KEY
    with get_conn() as conn:
        prev = conn.autocommit
        conn.autocommit = True
        got = False
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (MB_LOAD_LOCK_KEY,))
                got = bool(cur.fetchone()[0])
            yield got
        finally:
            if got:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock_shared(%s)", (MB_LOAD_LOCK_KEY,))
                except Exception:
                    pass
            try:
                conn.autocommit = prev
            except Exception:
                pass


def _release_mutate() -> None:
    _mutate_lock.release()
    with _mutate_released:
        _mutate_released.notify_all()


def wake_waiters() -> None:
    """A pass was stopped: its wait for the lock reads its stop now."""
    with _mutate_released:
        _mutate_released.notify_all()


def _take_mutate(stop) -> bool:
    """The canon's lock, waited for until it is free — or, with `stop`, until
    the pass is stopped (False: not taken)."""
    if stop is None:
        return _mutate_lock.acquire()
    with _mutate_released:
        while not _mutate_lock.acquire(blocking=False):
            if stop():
                return False
            _mutate_released.wait()
    return True


@contextmanager
def algo_canon(stop=None):
    """Algorithmic canon: priority over the AI tier (preempts it) AND holds the dump
    lock for its whole (short) run so a dump load started mid-run waits. Yields its
    _Run, true if it may run, false if a dump load holds the lock (caller skips — the
    dump's own post-load canon covers it) or `stop` said the pass is stopped while it
    waited for another canon run (wake_waiters)."""
    global _algo_wants, _let_go, _wrote
    run = _Run(False)
    with _algo_wants_lock:
        _algo_wants += 1
    try:
        if not _take_mutate(stop):
            yield run
            return
        try:
            with _dump_lock_held() as got:
                run = _Run(got)
                yield run
        finally:
            _release_mutate()
    finally:
        with _algo_wants_lock:
            _algo_wants -= 1
            _let_go = True
            _wrote = _wrote or run.wrote
        _released()


@contextmanager
def ai_mutations():
    """One AI batch's mb_* reads + DB writes, under the in-process mutex (vs
    algorithmic) AND the dump lock (vs the loader's TRUNCATE) — held only for the
    batch (ms), never across the LLM call. Yields True if it may proceed, False if a
    dump load holds the dump lock (caller aborts the run)."""
    _mutate_lock.acquire()
    try:
        with _dump_lock_held() as got:
            yield got
    finally:
        _release_mutate()


def ai_should_yield() -> bool:
    """True when an algorithmic canon run wants the lock — the AI worker aborts."""
    with _algo_wants_lock:
        return _algo_wants > 0


from canon import (
    match, identity, split, genres, phantom, content, migrations, pipeline,
)

from canon.pipeline import distill_uncanonized
from canon.content import (
    resolve_artist, apply_artist, canonicalize_trackonly, canonicalize_pending,
    merge_collisions, apply_editions, rename_to_canonical,
)
from canon.phantom import canonize_phantom_similars
from canon.split import detect_compound_type, normalize_compound_artist
from canon.identity import (
    recanonicalize_artist, recanonicalize_album, recanonicalize_album_variants,
)
from canon.genres import refresh_album_mb_genres, materialize_album_genres
from canon.migrations import normalize_artists

__all__ = [
    "algo_canon", "ai_mutations", "ai_should_yield",
    "distill_uncanonized",
    "resolve_artist", "apply_artist", "canonicalize_trackonly",
    "canonicalize_pending", "merge_collisions", "apply_editions",
    "rename_to_canonical",
    "canonize_phantom_similars",
    "detect_compound_type", "normalize_compound_artist",
    "recanonicalize_artist", "recanonicalize_album", "recanonicalize_album_variants",
    "refresh_album_mb_genres", "materialize_album_genres",
    "normalize_artists",
]
