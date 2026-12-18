"""Cover art endpoints.

Routes:

  GET /api/covers/{cover_id}             — direct UUID lookup, instant.
  GET /api/covers/by-media/{media_file_id}
                                          — lazy resolution: extract from
                                            disk, fall back to the Cover
                                            Art Archive, cache result, mark
                                            sentinel on permanent failure.
  GET /api/covers/photo/{artist_id}      — an artist's photo, picked
                                            lazily by artist_photo behind
                                            one throttle; revalidated at
                                            every showing (no-cache + ETag),
                                            so a photo picked again shows.
  GET /api/covers/caa/{rg_mbid}          — a phantom album's Cover Art
                                            Archive front image, fronted
                                            with a cache policy the browser
                                            can use (see _art_lookup).
  GET /api/covers/art?url=…              — any other outside cover the
                                            browser was handed (a streamed
                                            track's provider art), fetched
                                            only from covers.ART_SOURCES.

Resolved album covers carry an `immutable` Cache-Control (an artist's
photo does not: it is picked again when the library moves). The sentinel
404 is served with a short max-age so a manual rescan / new disk file can
unblock the next request. Every route here is whitelisted from the request
signature (auth_hmac.WHITELIST_PREFIX "/api/covers/"): an <img> cannot sign.
"""

import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict
from typing import Dict

import anyio
from fastapi import APIRouter, Header, HTTPException, Path as FPath, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import text

import artist_photo
import mb_answers
from api_cooldown import cooling_down
from caa import CAA_FRONT_URL
from covers import (
    SENTINEL_COVER_ID,
    art_source,
    fetch_art,
    resolve_cover_for_folder,
    _split_folder,
)
from database import get_db_context

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/covers", tags=["covers"])

# Single-flight: while one request is resolving covers for a folder, any
# concurrent /api/covers/by-media/<id> for siblings of the same folder
# waits on the same lock. After the leader finishes, the followers
# re-check the DB (cover_id is now populated) and serve directly.
_folder_locks: Dict[str, asyncio.Lock] = {}
_folder_locks_master = asyncio.Lock()

# Per-artist single-flight: two views of one artist at once (the page's hero
# and its tile) pick it once; the lock collapses concurrent requests for one
# artist into a single pick.
_artist_locks: Dict[str, asyncio.Lock] = {}
_artist_locks_master = asyncio.Lock()

# Global throttle for external artist-photo lookups (Deezer). Per-artist
# locks dedupe one artist, but 30 *different* chips still fire 30 concurrent
# external requests — enough to get the whole IP rate-limited. So every pick,
# regardless of artist, passes single-file through this semaphore, paced by a
# minimum interval. A request that can't be served within the wait budget
# answers with the photo the artist wears (or a short-cached 404 when it
# wears none) instead of holding the browser connection open (and starving
# the browser's ~6-connection pool); the next showing asks again. This is
# rate-limiting, not polling — the work is event-driven off the request, the
# interval only bounds the source's load.
_photo_sem = asyncio.Semaphore(1)
_PHOTO_MIN_INTERVAL = 1.0
_PHOTO_WAIT_BUDGET = 2.5
_photo_last_call = 0.0


# Covers from outside the node: a phantom album's Cover Art Archive front
# (albums.cover_url is a CAA hotlink for the whole phantom layer) and a
# streamed track's provider art (playback.queue.resolved_artwork). The
# browser asks the node for every one of them, never the image host: a
# browser on the LAN would tell that host its address, and an app's web view
# loads only the node's origin. Hotlinked, CAA also answers 307 →
# archive.org 302 → 200 with no Cache-Control (heuristic freshness only) and
# its 404s carry none either — so a shelf of phantom albums re-walked the
# redirects on every render and re-asked CAA for every artless release
# group. Fronted here, the browser keeps a cover for a month and a miss for
# a day, and so does the node. The bytes stay in a bounded process cache —
# the art is its source's, no covers row is minted for it. What the node
# fetches at all is covers.ART_SOURCES.
_ART_MAX_AGE = 30 * 86400       # CAA's URL is not content-addressed: no `immutable`
_ART_MISS_MAX_AGE = 86400
_ART_CACHE_ENTRIES = 512
_ART_CACHE_BYTES = 24 * 2**20   # ≈ 400 covers at CAA's front-500 and Deezer's 1000 px
_ART_MISS_ENTRIES = 4096        # kept apart from the covers: misses never evict one
# Upstream fetches at once, per source. The routes take no signature (an
# <img> cannot sign), so this bounds what anyone on the LAN can make the node
# open, and a source that stalls — before its breaker has heard enough to
# trip — leaves the others their share. A cover beyond it defers like
# upstream trouble.
_ART_MAX_FETCHES = 16

_art_cache: "OrderedDict[str, tuple[float, str, bytes]]" = OrderedDict()   # url -> (until, mime, body)
_art_misses: "OrderedDict[str, float]" = OrderedDict()                    # url -> until
_art_cache_bytes = 0
_art_inflight: Dict[str, tuple[str, asyncio.Task]] = {}   # url -> (source, its fetch)
_refused_hosts: set = set()     # logged once each; capped — the route is open to the LAN

# Circuit breaker per source. CAA's images live on archive.org, which goes
# offline for hours at a time (2026-09-12: 503 "Temporarily Offline", 30 s
# connect stalls). Without a breaker every phantom cover on a cold node cost
# a 10 s upstream timeout, held one of the browser's ~6 connections to the
# origin meanwhile (artist photos share that pool), and was retried a minute
# later. Tripped by _ART_TRIP_FAILURES failures in a row — archive.org
# throws sporadic 503s while healthy, one proves nothing — the breaker lets
# ONE request through at a time as the probe and answers every other miss
# at once with the deferred 404; the first definite answer closes it. No
# timer and no api_cooldown row: a probe is the recovery signal here,
# whereas a rate-limit ban is what api_cooldown waits out.
_ART_TRIP_FAILURES = 3
_art_failures: Dict[str, int] = {}  # source -> consecutive upstream failures; a definite answer resets
_art_open: set = set()              # sources whose breaker is open


def _art_settle(source: str, status: int) -> None:
    """Feed one upstream outcome to the source's breaker."""
    if status in (200, 404):
        if source in _art_open:
            logger.info("%s reachable again after %d failed fetches", source, _art_failures[source])
            _art_open.discard(source)
        _art_failures[source] = 0
        return
    failures = _art_failures[source] = _art_failures.get(source, 0) + 1
    if source not in _art_open and failures >= _ART_TRIP_FAILURES:
        _art_open.add(source)
        logger.warning("%s unreachable (%d fetches failed in a row) — "
                       "probing one request at a time", source, failures)


def _art_remember(url: str, result: tuple[int, str, bytes]) -> None:
    """Keep a definite answer — a cover for a month, a miss for a day — each
    in its own bounded store, in place of what the URL had."""
    global _art_cache_bytes
    status, mime, body = result
    old = _art_cache.pop(url, None)
    if old is not None:
        _art_cache_bytes -= len(old[2])
    _art_misses.pop(url, None)
    now = time.monotonic()
    if status == 200:
        _art_cache[url] = (now + _ART_MAX_AGE, mime, body)
        _art_cache_bytes += len(body)
        while len(_art_cache) > _ART_CACHE_ENTRIES or _art_cache_bytes > _ART_CACHE_BYTES:
            _art_cache_bytes -= len(_art_cache.popitem(last=False)[1][2])
    else:
        _art_misses[url] = now + _ART_MISS_MAX_AGE
        while len(_art_misses) > _ART_MISS_ENTRIES:
            _art_misses.popitem(last=False)


async def _art_fetch_settled(source: str, url: str) -> tuple[int, str, bytes]:
    try:
        result = await fetch_art(source, url, quiet=source in _art_open)
    finally:
        del _art_inflight[url]
    _art_settle(source, result[0])
    if result[0] in (200, 404):
        _art_remember(url, result)
    return result


async def _art_lookup(source: str, url: str) -> tuple[int, str, bytes]:
    """Cached, single-flight: a shelf on two devices asks the source once per
    cover. Only definite answers (200/404) are remembered. The fetch is a
    task of its own, so a browser that goes away mid-fetch strands no one
    waiting on the same cover."""
    now = time.monotonic()
    hit = _art_cache.get(url)
    if hit is not None and hit[0] > now:
        _art_cache.move_to_end(url)
        return 200, hit[1], hit[2]
    if _art_misses.get(url, 0.0) > now:
        return 404, "", b""
    pending = _art_inflight.get(url)
    if pending is None:
        asked = sum(s == source for s, _ in _art_inflight.values())
        if asked >= _ART_MAX_FETCHES or (asked and source in _art_open):
            return 503, "", b""     # enough is asked of the source, or its probe is out: defer
        pending = _art_inflight[url] = (source, asyncio.create_task(_art_fetch_settled(source, url)))
    return await asyncio.shield(pending[1])


def _art_response(result: tuple[int, str, bytes]) -> Response:
    status, mime, body = result
    if status == 200:
        return Response(content=body, media_type=mime,
                        headers={"Cache-Control": f"public, max-age={_ART_MAX_AGE}",
                                 "X-Content-Type-Options": "nosniff"})
    if status == 404:
        return _no_art()
    return _defer_cover()   # upstream trouble: the lazy <img> retries on a later render


def _no_art() -> Response:
    return Response(status_code=404, content=b"",
                    headers={"Cache-Control": f"public, max-age={_ART_MISS_MAX_AGE}"})


@router.get("/caa/{rg_mbid}")
async def get_cover_caa(rg_mbid: str = FPath(..., min_length=36, max_length=36)):
    try:
        rg = str(uuid.UUID(rg_mbid))
    except ValueError:
        raise HTTPException(status_code=404, detail="not a release group id")
    return _art_response(await _art_lookup("caa", CAA_FRONT_URL.format(rg=rg)))


@router.get("/art")
async def get_cover_art(url: str = Query(...)):
    """An outside cover the browser was handed — a streamed track's provider
    art, any phantom cover — fetched by the node if its URL has one of
    covers.ART_SOURCES' shapes; any other is no art, and nothing is fetched."""
    source = art_source(url)
    if source is None:
        host = re.match(r"[a-z]+://([a-z0-9.-]{1,100})", url, re.IGNORECASE | re.ASCII)
        host = host.group(1).lower() if host else "?"
        if host not in _refused_hosts and len(_refused_hosts) < 32:
            _refused_hosts.add(host)
            logger.info("cover refused: %s is not an image host the node fetches from", host)
        return _no_art()
    return _art_response(await _art_lookup(source, url))


def _defer_cover() -> Response:
    """Cover/photo not resolved this time — cooldown active, throttle
    queue busy, or a transient external failure. Short cache so the lazy
    <img> retries on a later render rather than every frame. The frontend
    overlays art on a placeholder and removes the <img> on 404, so the
    user sees the placeholder meanwhile."""
    return Response(
        status_code=404,
        content=b"",
        headers={"Cache-Control": "public, max-age=60"},
    )


async def _get_folder_lock(folder_key: str) -> asyncio.Lock:
    async with _folder_locks_master:
        lock = _folder_locks.get(folder_key)
        if lock is None:
            lock = asyncio.Lock()
            _folder_locks[folder_key] = lock
        return lock


async def _get_artist_lock(artist_id: str) -> asyncio.Lock:
    async with _artist_locks_master:
        lock = _artist_locks.get(artist_id)
        if lock is None:
            lock = asyncio.Lock()
            _artist_locks[artist_id] = lock
        return lock


def _serve_cover_bytes(cover_id: str) -> Response:
    """Look up cover bytes by UUID; raise 404 with short cache on sentinel /
    missing, return Response with immutable cache on success."""
    with get_db_context() as db:
        row = db.execute(
            text("SELECT data, content_hash FROM covers WHERE id = :id"),
            {"id": cover_id},
        ).first()

    if not row:
        raise HTTPException(status_code=404, detail="cover not found")

    data, content_hash = row

    # Sentinel row carries empty bytes — serve as 404 with short cache.
    if cover_id == str(SENTINEL_COVER_ID) or not data:
        # Headers on HTTPException don't propagate easily; raise with a
        # custom Response instead.
        return Response(
            status_code=404,
            content=b"",
            headers={"Cache-Control": "public, max-age=300"},
        )

    etag = f'"{content_hash.hex()[:16]}"'
    return Response(
        content=bytes(data),
        media_type="image/webp",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": etag,
        },
    )


def _ask_art_from_worker(source: str, url: str) -> tuple[int, str, bytes]:
    """Outside art for a folder resolving in a worker thread, through the
    one policy the phantom covers take (_art_lookup: cache, single flight,
    per-source cap and breaker) on the event loop: an archive.org outage
    defers a folder at once instead of holding a worker for a timeout."""
    return anyio.from_thread.run(_art_lookup, source, url)


def _resolve_sync(media_file_id: int):
    """Folder-level resolution under one DB transaction. Runs in a worker
    thread so the FastAPI event loop is not blocked on I/O."""
    with get_db_context() as db:
        cover_id = resolve_cover_for_folder(db, media_file_id, _ask_art_from_worker)
        # get_db_context auto-commits on clean exit.
    return cover_id


@router.get("/by-media/{media_file_id}")
async def get_cover_by_media(media_file_id: int):
    """Lazy cover resolution for a media_file.

    Fast path: media_files.cover_id is already set → serve bytes.
    Slow path: cover_id is NULL → enter folder-wide resolution under a
    per-folder lock; first caller does the work, siblings benefit from
    the populated cover_id and serve fast on retry.
    """
    # Fast path — single round-trip if cover already resolved.
    with get_db_context() as db:
        row = db.execute(
            text("SELECT cover_id, file_path FROM media_files WHERE id = :id"),
            {"id": media_file_id},
        ).first()

    if not row:
        raise HTTPException(status_code=404, detail="media_file not found")

    cover_id, file_path = row
    if cover_id is not None:
        return _serve_cover_bytes(str(cover_id))

    # Slow path — single-flight per folder.
    folder_prefix, _ = _split_folder(file_path or "")
    lock_key = folder_prefix or f"mf:{media_file_id}"
    lock = await _get_folder_lock(lock_key)

    async with lock:
        # Re-check after acquiring lock — sibling request may have just
        # finished resolution and populated our cover_id.
        with get_db_context() as db:
            row = db.execute(
                text("SELECT cover_id FROM media_files WHERE id = :id"),
                {"id": media_file_id},
            ).first()
        if row and row[0] is not None:
            return _serve_cover_bytes(str(row[0]))

        try:
            resolved = await run_in_threadpool(_resolve_sync, media_file_id)
        except Exception as e:
            logger.error(f"cover resolution failed for media_file {media_file_id}: {e}")
            raise HTTPException(status_code=500, detail="cover resolution failed")

    if resolved is None:
        # The Cover Art Archive did not answer (or its breaker is open): the
        # cover is left unresolved (NULL, not SENTINEL). Defer so a later
        # request retries once it answers.
        return _defer_cover()

    return _serve_cover_bytes(str(resolved))


# The artist's photo, its pick and the bytes' identity: one indexed lookup,
# all a settled photo's showing reads
_PHOTO_SQL = text("""
    SELECT a.photo_cover_id, c.content_hash, p.artist_id IS NOT NULL AS picked,
           COALESCE(p.moved, FALSE) AS moved
      FROM artists a
      LEFT JOIN covers c ON c.id = a.photo_cover_id
      LEFT JOIN artist_photo_picks p ON p.artist_id = a.id
     WHERE a.id = :id""")


def _photo_state(artist_id: str):
    with get_db_context() as db:
        return db.execute(_PHOTO_SQL, {"id": artist_id}).first()


def _serve_photo(cover_id, content_hash, if_none_match: str) -> Response:
    """The photo the artist wears, revalidated at every showing: `no-cache`
    with its bytes' identity as the ETag, so a photo picked again replaces
    the old one at the next showing and an unchanged one costs a 304. None
    or the sentinel: a 404 (a short max-age — nothing to revalidate)."""
    if cover_id is None or str(cover_id) == str(SENTINEL_COVER_ID) or not content_hash:
        return Response(status_code=404, content=b"",
                        headers={"Cache-Control": "public, max-age=300" if cover_id else "public, max-age=60"})
    etag = f'"{bytes(content_hash).hex()}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if etag in [t.strip() for t in (if_none_match or "").split(",")]:
        return Response(status_code=304, headers=headers)
    with get_db_context() as db:
        data = db.execute(text("SELECT data FROM covers WHERE id = :id"), {"id": cover_id}).scalar()
    if not data:
        return _defer_cover()
    return Response(content=bytes(data), media_type="image/webp", headers=headers)


def _plan_sync(artist_id: str, priority: int):
    with get_db_context() as db:
        return artist_photo.plan(db, artist_id, priority)


def _pick_sync(artist_id: str, plan) -> None:
    with get_db_context() as db:
        artist_photo.pick(db, artist_id, plan)


@router.get("/photo/{artist_id}")
async def get_artist_photo(artist_id: str = FPath(..., min_length=36, max_length=36),
                           shown: str = Query("tile", pattern="^(tile|page)$"),
                           if_none_match: str = Header("")):
    """An artist's photo, picked lazily (artist_photo.plan, then .pick).

    A settled photo is served from one lookup (a 304 when the browser holds
    it) and never reaches Deezer. A row with no photo yet, one pinned before
    PHOTO-ID-1 or a pick whose input moved is picked here, once, behind the
    global photo throttle and the source's cooldown; while either holds, the
    photo the artist wears is served and the next showing asks again. A row
    that wears a photo (but on the artist page itself) never waits for the
    throttle: it is picked only when the throttle is free. A pick that waits
    for MusicBrainz's answer asks Deezer nothing and takes no pace.
    `shown=page`: the artist page's own photo, the person's act — a
    MusicBrainz answer it waits for is asked first in the queue; a tile in a
    grid or list asks at the background's priority."""
    try:
        artist_id = str(uuid.UUID(artist_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="artist not found")
    inm = if_none_match
    row = _photo_state(artist_id)
    if not row:
        raise HTTPException(status_code=404, detail="artist not found")
    if not artist_photo.needs_pick(row.photo_cover_id, row.picked, row.moved) or cooling_down('deezer'):
        return _serve_photo(row.photo_cover_id, row.content_hash, inm)

    priority = mb_answers.PRIORITY_PERSON if shown == "page" else mb_answers.PRIORITY_DISCOVERY
    lock = await _get_artist_lock(artist_id)
    async with lock:
        row = _photo_state(artist_id)
        if not artist_photo.needs_pick(row.photo_cover_id, row.picked, row.moved):
            return _serve_photo(row.photo_cover_id, row.content_hash, inm)
        # A row that wears a photo never waits for the throttle (a grid of them
        # would hold the browser's few connections 2.5 s each): it takes the
        # semaphore only when it is free — the check and the take with no turn
        # of the loop between. The artist page's own photo and a row that
        # wears nothing wait the budget, then are served as they are.
        waits = row.photo_cover_id is None or shown == "page"
        if waits:
            try:
                await asyncio.wait_for(_photo_sem.acquire(), timeout=_PHOTO_WAIT_BUDGET)
            except asyncio.TimeoutError:
                return _serve_photo(row.photo_cover_id, row.content_hash, inm)
        elif _photo_sem.locked():
            return _serve_photo(row.photo_cover_id, row.content_hash, inm)
        else:
            await _photo_sem.acquire()
        try:
            if cooling_down('deezer'):
                # Cooldown was armed while we queued — don't fire.
                return _serve_photo(row.photo_cover_id, row.content_hash, inm)
            # The database's reads first: a pick that waits for MusicBrainz's
            # answer (or for a dump load) asks Deezer nothing and takes no pace
            plan = await run_in_threadpool(_plan_sync, artist_id, priority)
            if plan is None:
                return _serve_photo(row.photo_cover_id, row.content_hash, inm)
            global _photo_last_call
            gap = time.monotonic() - _photo_last_call
            if gap < _PHOTO_MIN_INTERVAL:
                await asyncio.sleep(_PHOTO_MIN_INTERVAL - gap)
            try:
                await run_in_threadpool(_pick_sync, artist_id, plan)
            finally:
                _photo_last_call = time.monotonic()
        except Exception as e:
            logger.error(f"artist photo resolution failed for {artist_id}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="photo resolution failed")
        finally:
            _photo_sem.release()
        row = _photo_state(artist_id)
    return _serve_photo(row.photo_cover_id, row.content_hash, inm)


@router.get("/{cover_id}")
async def get_cover(cover_id: str = FPath(..., min_length=36, max_length=36)):
    """Serve WebP cover bytes by UUID. Long-cache headers."""
    try:
        return _serve_cover_bytes(cover_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"cover lookup failed for {cover_id}: {e}")
        raise HTTPException(status_code=500, detail="cover lookup failed")
