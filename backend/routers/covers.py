"""Cover art endpoints.

Routes:

  GET /api/covers/{cover_id}             — direct UUID lookup, instant.
  GET /api/covers/by-media/{media_file_id}
                                          — lazy resolution: extract from
                                            disk, fall back to the Cover
                                            Art Archive, cache result, mark
                                            sentinel on permanent failure.
  GET /api/covers/photo/{artist_id}      — an artist's photo: a redirect
                                            to Deezer's CDN, which the browser
                                            loads the picture from — the node
                                            keeps its address alone. One still
                                            to be picked is answered at once
                                            ("not yet") and picked by the one
                                            worker (_fill_photos), whose word
                                            has the page ask again.
  GET /api/covers/caa/{rg_mbid}          — a phantom album's Cover Art
                                            Archive front image, fronted
                                            with a cache policy the browser
                                            can use (see _art_lookup).
  GET /api/covers/art?url=…              — any other outside cover the
                                            browser was handed (a streamed
                                            track's provider art), fetched
                                            only from covers.ART_SOURCES.

Resolved album covers carry an `immutable` Cache-Control (an artist's
photo's redirect does not: it is picked again when the library moves). The sentinel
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
from itertools import count
from typing import Dict, NamedTuple, Optional, Tuple

import anyio
from fastapi import APIRouter, HTTPException, Path as FPath, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import text

import artist_photo
import deezer_photos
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

# The pace of the artist-photo picks (Deezer): one pick at a time, this long
# after the last one's end — a page of 30 artists asked at once would get the
# whole IP rate-limited. The one worker (_fill_photos) keeps it, so a pick is
# made once however many pages show the artist. This is rate-limiting, not
# polling: the worker runs on what the pages asked for and ends with it.
_PHOTO_MIN_INTERVAL = 1.0
_photo_last_call = 0.0


# Covers from outside the node: a phantom album's Cover Art Archive front
# (albums.cover_url is a CAA hotlink for the whole phantom layer) and a
# streamed track's provider art (playback.queue.resolved_artwork). The
# browser asks the node for every one of them, never the image host: a
# browser on the LAN would tell that host its address, and an app's web view
# loads only the node's origin. An artist's photo is the exception (B-328):
# Deezer's terms forbid the node any copy, so the browser loads it from
# Deezer's CDN itself, through /photo's redirect. Hotlinked, CAA also answers 307 →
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
_ART_CACHE_BYTES = 24 * 2**20   # ≈ 400 covers at CAA's front-500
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
    """Cover not resolved this time — its source's breaker open, its share
    of fetches taken, or a transient external failure. Short cache so the
    lazy <img> retries on a later render rather than every frame. The
    frontend overlays art on a placeholder and hides the <img> on 404, so
    the user sees the placeholder meanwhile."""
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


# The artist's photo: its pick's state, one indexed lookup — all a settled
# photo's showing reads
_PHOTO_SQL = text("""
    SELECT encode(p.picture, 'hex') AS picture, p.provider_artist_id,
           p.artist_id IS NOT NULL AS picked, COALESCE(p.moved, FALSE) AS moved
      FROM artists a
      LEFT JOIN artist_photo_picks p ON p.artist_id = a.id
     WHERE a.id = :id""")

# How long a browser keeps the redirect to a settled photo: a day, so a grid
# shown again costs the phone no request to the node, and a photo picked
# again shows within a day; a minute where its pick is due (marked) — the
# word of the new one names its picture, so the page asks for it past this
# answer. A pick that found none is asked again within five minutes, one the
# source's cooldown holds within one. A photo that is on its way is kept by
# no browser: it comes in seconds, and a page shown again asks again, which is
# how the queue hears what is on screen now.
_PHOTO_REDIRECT = "private, max-age=86400"
_PHOTO_REDIRECT_DUE = "private, max-age=60"
_PHOTO_COMING = "no-store"
_NO_PHOTO_YET = "public, max-age=60"
_NO_PHOTO = "public, max-age=300"


def _photo_state(artist_id: str):
    with get_db_context() as db:
        return db.execute(_PHOTO_SQL, {"id": artist_id}).first()


def _owes(row) -> bool:
    return artist_photo.owes_address(row.picked, row.moved, row.provider_artist_id, row.picture)


def _due(row) -> bool:
    return artist_photo.needs_pick(row.picked, row.moved) or _owes(row)


def _serve_photo(row, coming: bool = False) -> Response:
    """The photo the artist wears: a redirect to Deezer's CDN — the browser
    loads the picture from there and keeps it as long as the CDN says (150
    days); the node holds none of it (B-328). None: a 404, the initials'
    cue; `coming`: its pick is asked for. The redirect names no referrer for
    the CDN's request (the page names none either: index.html)."""
    due = _due(row)
    if row.picture is None:
        kept = _PHOTO_COMING if coming else _NO_PHOTO_YET if due else _NO_PHOTO
        return Response(status_code=404, content=b"", headers={"Cache-Control": kept})
    return Response(status_code=302, headers={
        "Location": deezer_photos.picture_url(row.picture),
        "Cache-Control": _PHOTO_REDIRECT_DUE if due else _PHOTO_REDIRECT,
        "Referrer-Policy": "no-referrer"})


# The artists whose photo a page showed and the node has still to pick
# (PHOTO-FILL-1, 2026-12-22). Until then the request itself waited its turn up
# to 2.5 s and then forgot it: a page of 30 tiles held the browser's six
# connections and filled over five or six loads. In memory alone: a restart
# forgets it, and each page asks for what it still misses as its stream
# reconnects. Everything here is the event loop's.
_PHOTO_ASKS_MAX = 200      # a page's tiles and the ones before it; ~5 minutes of picks


class _Ask(NamedTuple):
    page: bool      # the artist page's own photo, the person's act
    round: int      # how many picks had ended when it was asked
    turn: int       # its place among all asks

    @property
    def order(self) -> tuple:
        return (0, -self.turn, 0) if self.page else (1, -self.round, self.turn)


class _PhotoAsks:
    """What is asked, each artist once: the artist page's own photo first,
    then what was shown last. Tiles shown together — asked between two picks'
    ends — go in the order their page asked for them, top first. Past
    _PHOTO_ASKS_MAX the tile asked longest ago falls out: its next showing
    asks again."""

    def __init__(self) -> None:
        self._asked: Dict[str, _Ask] = {}
        # an artist whose pick waits for MusicBrainz's answer about an MBID
        # (artist_photo.Waits) -> that MBID, and the ask, which keeps its place
        self._waiting: Dict[str, Tuple[str, _Ask]] = {}
        self._round = 0
        self._turns = count()

    def __len__(self) -> int:
        return len(self._asked)

    def ask(self, artist_id: str, page: bool) -> None:
        waited = self._waiting.pop(artist_id, None)
        old = self._asked.get(artist_id) or (waited and waited[1])
        turn = next(self._turns)
        if old is not None:
            page = page or old.page
            if old.round == self._round:
                turn = old.turn     # one page asking twice (its stream connected): its order stands
        self._put(artist_id, _Ask(page, self._round, turn))

    def ask_back(self, artist_id: str, ask: _Ask) -> None:
        """Asked for again in his old place — or in the one he was shown in
        since."""
        self._put(artist_id, self._asked.get(artist_id, ask))

    def _put(self, artist_id: str, ask: _Ask) -> None:
        self._asked[artist_id] = ask
        if len(self._asked) > _PHOTO_ASKS_MAX:
            del self._asked[min(self._asked, key=lambda i: (self._asked[i].page, self._asked[i].turn))]

    def take(self) -> Tuple[str, _Ask]:
        artist_id = min(self._asked, key=lambda i: self._asked[i].order)
        return artist_id, self._asked.pop(artist_id)

    def pick_ended(self) -> None:
        self._round += 1

    def wait(self, artist_id: str, ask: _Ask, mbid: str) -> None:
        if artist_id in self._asked:
            return                          # shown again meanwhile: planned anew
        self._waiting[artist_id] = (mbid, ask)
        if len(self._waiting) > _PHOTO_ASKS_MAX:
            del self._waiting[min(self._waiting, key=lambda i: self._waiting[i][1].turn)]

    def answered(self, mbid: str) -> bool:
        """MusicBrainz answered for `mbid`: who waited for it is asked for
        again. Whether anyone did."""
        back = [i for i, (m, _) in self._waiting.items() if m == mbid]
        for artist_id in back:
            self.ask_back(artist_id, self._waiting.pop(artist_id)[1])
        return bool(back)

    def clear(self) -> None:
        self._asked.clear()


_photo_asks = _PhotoAsks()
_photo_worker: Optional[asyncio.Task] = None
# The loop it runs on; None until its first run and once the node stops
_photo_loop: Optional[asyncio.AbstractEventLoop] = None
# The MBIDs answered while a pick's plan is read (_plan_photo), else None
_photo_answers: Optional[set] = None


def _work_photos() -> None:
    """The worker runs while anything is asked for: started by the first ask,
    it ends with the last."""
    global _photo_worker, _photo_loop
    if _photo_worker is None or _photo_worker.done():
        _photo_loop = asyncio.get_running_loop()
        _photo_worker = _photo_loop.create_task(_fill_photos())


def _photo_answered(mbid: str) -> None:
    if _photo_answers is not None:
        _photo_answers.add(mbid)
    if _photo_asks.answered(mbid):
        _work_photos()


def _on_mb_item_end(kind: str, mbid: str) -> None:
    """MusicBrainz's queue is done with an item (its consumer's thread)."""
    loop = _photo_loop          # read once: the node's stop unsets it on another thread
    if kind == "artist" and loop is not None:
        try:
            loop.call_soon_threadsafe(_photo_answered, mbid)
        except RuntimeError:
            pass        # the loop is closed: the node is stopping


mb_answers.on_item_end(_on_mb_item_end)


def _plan_sync(artist_id: str, priority: int):
    with get_db_context() as db:
        return artist_photo.plan(db, artist_id, priority)


def _pick_sync(artist_id: str, plan) -> None:
    with get_db_context() as db:
        artist_photo.pick(db, artist_id, plan)


def _readdress_sync(artist_id: str, provider_artist_id: int) -> None:
    with get_db_context() as db:
        artist_photo.readdress(db, artist_id, provider_artist_id)


async def _plan_photo(artist_id: str, ask: _Ask) -> Optional[artist_photo.Plan]:
    """The pick's reads of the database, or None where nothing is picked now:
    a dump load holds MusicBrainz's tables (the next showing asks again), or
    the pick waits for MusicBrainz's answer, whose arrival asks for it again."""
    global _photo_answers
    priority = mb_answers.PRIORITY_PERSON if ask.page else mb_answers.PRIORITY_DISCOVERY
    answers = _photo_answers = set()
    try:
        plan = await run_in_threadpool(_plan_sync, artist_id, priority)
    finally:
        _photo_answers = None
    if not isinstance(plan, artist_photo.Waits):
        return plan
    # The answer's word comes through this loop: one that arrived while the
    # plan was read is noted already, a later one finds the artist waiting
    if plan.mbid in answers:
        _photo_asks.ask_back(artist_id, ask)
    else:
        _photo_asks.wait(artist_id, ask, plan.mbid)
    return None


async def _pick_photo(artist_id: str, ask: _Ask) -> None:
    """One artist's turn: his photo picked, or a kept pick's owed address
    asked, where that is still due; what he wears now is said to the pages
    where it is another than before: a photo that came, or none where the one
    he wore was a namesake's (artist_photo.pick, B-507). A miss is no news."""
    global _photo_last_call
    row = await run_in_threadpool(_photo_state, artist_id)
    if row is None or not _due(row):
        return
    owes = _owes(row)
    plan = None
    if not owes:
        plan = await _plan_photo(artist_id, ask)
        if plan is None:
            return
    try:
        if owes:
            await run_in_threadpool(_readdress_sync, artist_id, row.provider_artist_id)
        else:
            await run_in_threadpool(_pick_sync, artist_id, plan)
    finally:
        _photo_last_call = time.monotonic()
        _photo_asks.pick_ended()
    now = await run_in_threadpool(_photo_state, artist_id)
    if now is None:
        return
    if now.picture != row.picture:
        from routers.settings import tell_photos
        tell_photos({artist_id: now.picture})
    elif owes and artist_photo.needs_pick(now.picked, now.moved):
        _photo_asks.ask_back(artist_id, ask)    # Deezer has him or his picture no more: picked whole


async def _fill_photos() -> None:
    """The one worker of the artist photos: what the pages asked for, one pick
    at a time at the pace, until nothing is left. While the source cools down
    nothing is asked of it: what is left goes, each asked for again at its
    next showing — and so it goes as the node stops (stop_photos). One
    artist's failure never stops the rest: he too is asked for again at his
    next showing."""
    while _photo_asks:
        pause = _photo_last_call + _PHOTO_MIN_INTERVAL - time.monotonic()
        if pause > 0:
            await asyncio.sleep(pause)
        if _photo_loop is None or cooling_down('deezer'):
            _photo_asks.clear()
            return
        artist_id, ask = _photo_asks.take()
        try:
            await _pick_photo(artist_id, ask)
        except Exception as e:
            logger.error(f"artist photo resolution failed for {artist_id}: {e}", exc_info=True)


async def stop_photos() -> None:
    """The node is stopping (its lifespan's end): no pick begins, and the one
    in flight ends — never cancelled: its thread would write to a database
    that is gone."""
    global _photo_loop
    _photo_loop = None
    if _photo_worker is not None:
        await asyncio.gather(_photo_worker, return_exceptions=True)


@router.get("/photo/{artist_id}")
async def get_artist_photo(artist_id: str = FPath(..., min_length=36, max_length=36),
                           shown: str = Query("tile", pattern="^(tile|page)$")):
    """An artist's photo, answered at once from one lookup.

    A settled photo never reaches Deezer. A row with no pick yet, a pick
    whose input moved or a kept pick that owes its picture's address (B-328's
    step) is served as it is — the photo it wears, or "not yet" — and asked
    of the one worker (_fill_photos), which picks lazily, only for the
    artists a page showed; the photo that comes is said to every page
    (`photos`, routers/settings.py), whose <img> of the artist asks again.
    While the source cools down nothing is asked for: the next showing asks.
    `shown=page`: the artist page's own photo, the person's act — picked
    first, and a MusicBrainz answer it waits for is asked first in the
    queue; a tile's in a grid or list asks at the background's priority.
    A page that heard the word asks with `picture=`, the picture it names:
    a name for the browser's cache alone, read by nobody here."""
    try:
        artist_id = str(uuid.UUID(artist_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="artist not found")
    row = _photo_state(artist_id)
    if not row:
        raise HTTPException(status_code=404, detail="artist not found")
    if not _due(row) or cooling_down('deezer'):
        return _serve_photo(row)
    _photo_asks.ask(artist_id, shown == "page")
    _work_photos()
    return _serve_photo(row, coming=True)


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
