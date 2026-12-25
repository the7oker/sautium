"""Cover art endpoints.

Routes:

  GET /api/covers/{cover_id}             — direct UUID lookup, instant.
  GET /api/covers/by-media/{media_file_id}
                                          — what the file wears now: the
                                            cover it is known by, else one
                                            looked for on its disk
                                            (covers.look_on_disk), else what
                                            its album's other files wear, else
                                            the Cover Art Archive's front of
                                            its album.
  GET /api/covers/photo/{artist_id}      — the photo an artist wears
                                            (artist_photo). One this node has
                                            still to read from the owner's
                                            folders is answered at once ("not
                                            yet") and brought by the one
                                            worker (_fill_photos), whose word
                                            has the page ask again. One to
                                            fetch from Wikimedia Commons is
                                            asked for by a signed request
                                            (want_photos) alone.
  GET /api/covers/own-album/{artist_id}  — the sleeve that stands in the
                                            place of a photo he has not: his
                                            best-known own album's.
  GET /api/covers/caa/{rg_mbid}          — a phantom album's Cover Art
                                            Archive front image, fronted
                                            with a cache policy the browser
                                            can use (see _art_lookup).
  GET /api/covers/art?url=…              — any other outside cover the
                                            browser was handed (a streamed
                                            track's provider art), fetched
                                            only from covers.ART_SOURCES.

A cover by its own id carries an `immutable` Cache-Control. What a file or an
artist wears does not: another may come, so it is asked again each time and
answered 304 where it is the same. "None" is a 404 with a short max-age, so a
rescan / new disk file can unblock the next request. Every route here is
whitelisted from the request signature (auth_hmac.WHITELIST_PREFIX
"/api/covers/"): an <img> cannot sign.

So none of them reads the database or a disk but on the cover lanes (db_pool,
since 2026-12-23, DOORS-1): as many as ask, no more run at once than the lanes
have threads, and the player and the tracker have the rest. Nothing here runs
on the loop but the wait, no thread waits for the loop, and no connection is
held while a disk or the archive is asked.
"""

import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict
from itertools import count
from typing import Dict, List, NamedTuple, Optional, Tuple

from fastapi import APIRouter, HTTPException, Path as FPath, Query, Request
from fastapi.responses import Response
from sqlalchemy import text

import artist_photo
import commons
from api_cooldown import cooling_down
from caa import CAA_FRONT_URL
from covers import (
    SENTINEL_COVER_ID,
    art_source,
    fetch_art,
    ingest_cover,
    keep_front,
    look_on_disk,
    standing,
)
from database import get_db_context
from db_pool import db_query_one, in_covers_lane, in_looks_lane
from scanner import gone_prefixes

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/covers", tags=["covers"])

# The pace of the pictures asked of Wikimedia: one at a time, this long after
# the last one's end — a page of 30 artists asked at once would open them all.
# The one worker (_fill_photos) keeps it, so a picture is fetched once however
# many pages show the artist. This is rate-limiting, not polling: the worker
# runs on what the pages asked for and ends with it. A picture read from the
# owner's own disk is paced by nothing.
_PHOTO_MIN_INTERVAL = 0.5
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


def _serve_cover_bytes(cover_id: str) -> Response:
    """The cover of this id; a 404 with a short cache for the sentinel."""
    row = db_query_one("SELECT data, content_hash FROM covers WHERE id = %(id)s::uuid", {"id": cover_id})
    if not row:
        raise HTTPException(status_code=404, detail="cover not found")
    if cover_id == str(SENTINEL_COVER_ID) or not row["data"]:
        return _no_cover()
    return Response(
        content=bytes(row["data"]),
        media_type="image/webp",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": f'"{bytes(row["content_hash"]).hex()[:16]}"',
        },
    )


def _no_cover() -> Response:
    return Response(status_code=404, content=b"", headers={"Cache-Control": "public, max-age=300"})


# What a browser keeps of a cover or a photo asked for by who wears it: the
# picture, but it asks each time whether it is still the one (the ETag is the
# picture's: 304, no bytes). So a cover that follows its file, "Not this
# photo" and a photo the owner set hold at the next page on every device.
_WORN_CACHE = "private, no-cache"


def _worn(cover_id: str, seen: Optional[str] = None, etag: Optional[str] = None) -> Response:
    """The cover of this id as what somebody wears now. `seen`: the browser's
    If-None-Match, against the picture's `etag`."""
    if etag is not None and seen == f'"{etag}"':
        return Response(status_code=304, headers={"Cache-Control": _WORN_CACHE, "ETag": f'"{etag}"'})
    answer = _serve_cover_bytes(cover_id)
    if answer.status_code == 200:
        answer.headers["Cache-Control"] = _WORN_CACHE
    return answer


def _standing_sync(media_file_id: int, seen: Optional[str], looked: bool = False):
    """(what the file wears, the answer where that is a picture that is here)."""
    now = standing(media_file_id, gone_prefixes(), looked)
    if now is None or now.cover_id in (None, str(SENTINEL_COVER_ID)):
        return now, None
    return now, _worn(now.cover_id, seen, now.etag)


# The looks for covers under way, each asked once however many wait for it:
# one of a copy of an album on its disk, one for a release group's front. A
# look is a task of its own, so a browser that goes away strands nobody. Past
# the bound a cover is deferred like upstream trouble: the route takes no
# signature, and what it may leave waiting in the lane is not the asker's to
# say.
_LOOKS_MAX = 200
_looks: Dict[Tuple[str, object], asyncio.Task] = {}


async def _once(key, look):
    """What `look()` — a coroutine function — comes to, shared by everybody
    who asks for `key` meanwhile; None where too many are under way. One that
    ended is under way no more: it takes itself off as it ends."""
    async def looked():
        try:
            return await look()
        except Exception as e:
            logger.error("a look for a cover failed (%s %s): %s", *key, e, exc_info=True)
            raise
        finally:
            del _looks[key]
    task = _looks.get(key)
    if task is None:
        if len(_looks) >= _LOOKS_MAX:
            return None
        task = _looks[key] = asyncio.create_task(looked())
    return await asyncio.shield(task)


async def _looked_for(media_file_id: int, copy: int) -> Optional[str]:
    """The file's cover as its disk has it, the sentinel for none, by the one
    look of its copy; None where nobody can say now."""
    while True:
        found = await _once(("copy", copy), lambda: in_looks_lane(look_on_disk, get_db_context, media_file_id))
        if found is None:
            return None
        if media_file_id in found:
            cover_id = found[media_file_id]
            return str(cover_id) if cover_id else None
        # Another tile's look, of a part of a long copy this file is not in


async def _front(group: str) -> Tuple[int, Optional[str]]:
    """(status, cover) of the Cover Art Archive's front of a release group,
    kept for every file of its albums whose disk has none."""
    def kept(*image):
        with get_db_context() as db:
            return keep_front(db, group, *image)
    cover_id = await in_looks_lane(kept)
    if cover_id is None:
        status, _mime, image = await _art_lookup("caa", CAA_FRONT_URL.format(rg=group))
        if status != 200:
            return status, None
        cover_id = await in_looks_lane(kept, image)
    return (200, str(cover_id)) if cover_id else (404, None)


@router.get("/by-media/{media_file_id}")
async def get_cover_by_media(media_file_id: int, request: Request = None):
    """What the file wears. A cover known answers in one read. Else its disk
    is looked at — for the whole copy of its album, once however many tiles
    ask — and where that gives none, the album's other files are, and then the
    archive's front of the album is asked for. Nothing known now (the disk is
    away, the archive does not answer) is a deferred 404, and nothing is kept."""
    seen = request.headers.get("if-none-match") if request is not None else None
    now, answer = await in_covers_lane(_standing_sync, media_file_id, seen)
    if now is None:
        raise HTTPException(status_code=404, detail="media_file not found")
    if answer is not None:
        return answer
    cover_id = now.cover_id
    if cover_id is None and now.here:
        try:
            cover_id = await _looked_for(media_file_id, now.copy)
        except Exception as e:      # said in the log by the look itself
            raise HTTPException(status_code=500, detail="cover resolution failed") from e
    if now.cover_id is None and cover_id in (None, str(SENTINEL_COVER_ID)):
        _now, answer = await in_covers_lane(_standing_sync, media_file_id, seen, True)
        if answer is not None:
            return answer
    if not cover_id:
        return _defer_cover()
    if cover_id == str(SENTINEL_COVER_ID):
        if now.group is None:
            return _no_cover()
        status, cover_id = await _once(("front", now.group), lambda: _front(now.group)) or (503, None)
        if status != 200:
            return _no_cover() if status == 404 else _defer_cover()
    return await in_covers_lane(_worn, cover_id)


def _choices(artist_id: str):
    """What he may wear, what he wears, and whether a picture of the owner's
    own folders ahead of that is still to be read."""
    with get_db_context() as db:
        found = artist_photo.choices(db, artist_id)
    return found, artist_photo.worn(found or []), bool(found) and found[0].cover_id is None


def _wanting(artist_ids: List[str]) -> set:
    with get_db_context() as db:
        return artist_photo.wanting(db, artist_ids)


# The artists whose photo a page showed and this node has still to bring
# (PHOTO-FILL-1, 2026-12-22): a request that waited its turn held the
# browser's six connections, and a page of 30 tiles filled over five or six
# loads. In memory alone: a restart forgets it, and each page asks for what it
# still misses as its stream reconnects. Everything here is the event loop's.
_PHOTO_ASKS_MAX = 200      # a page's tiles and the ones before it


class _Ask(NamedTuple):
    page: bool              # the artist page's own photo, the person's act
    commons: bool           # asked for by a signer: Commons may be asked too
    round: int              # how many pictures had been brought when it was asked
    turn: int               # its place among all asks

    @property
    def order(self) -> tuple:
        return (0, -self.turn, 0) if self.page else (1, -self.round, self.turn)


class _PhotoAsks:
    """What is asked, each artist once: the artist page's own photo first,
    then what was shown last. Tiles shown together — asked between two
    pictures' ends — go in the order their page asked for them, top first.
    Past _PHOTO_ASKS_MAX the tile asked longest ago falls out: its next
    showing asks again."""

    def __init__(self) -> None:
        self._asked: Dict[str, _Ask] = {}
        self._round = 0
        self._turns = count()

    def __len__(self) -> int:
        return len(self._asked)

    def ask(self, artist_id: str, page: bool, commons: bool = False) -> None:
        old = self._asked.get(artist_id)
        turn = next(self._turns)
        if old is not None:
            page, commons = page or old.page, commons or old.commons
            if old.round == self._round:
                turn = old.turn     # one page asking twice (its stream connected): its order stands
        self._asked[artist_id] = _Ask(page, commons, self._round, turn)
        if len(self._asked) > _PHOTO_ASKS_MAX:
            del self._asked[min(self._asked, key=lambda i: (self._asked[i].page, self._asked[i].turn))]

    def take(self) -> Tuple[str, bool]:
        """The next artist, and whether Commons may be asked for him."""
        artist_id = min(self._asked, key=lambda i: self._asked[i].order)
        return artist_id, self._asked.pop(artist_id).commons

    def ended(self) -> None:
        self._round += 1

    def clear(self) -> None:
        self._asked.clear()


_photo_asks = _PhotoAsks()
_photo_worker: Optional[asyncio.Task] = None
_photos_stopped = False


def _work_photos() -> None:
    """The worker runs while anything is asked for: started by the first ask,
    it ends with the last."""
    global _photo_worker
    if _photo_worker is None or _photo_worker.done():
        _photo_worker = asyncio.get_running_loop().create_task(_fill_photos())


def _bring_sync(artist_id: str) -> Tuple[Optional[str], Optional[str], Optional[tuple]]:
    """(what he wore, what he wears once his folders' pictures ahead of it
    are read, what to fetch from Commons where that is nothing)."""
    with get_db_context() as db:
        before = artist_photo.name_of(artist_photo.worn(artist_photo.choices(db, artist_id) or []))
        fetch = artist_photo.bring(db, artist_id)
        now = artist_photo.name_of(artist_photo.worn(artist_photo.choices(db, artist_id) or []))
    return before, now, fetch


def _fetch_sync(artist_id: str, mbid: str, file: str) -> Optional[str]:
    """His picture from Commons, fetched where no other artist's row brought
    it before, and kept with its credit in one transaction."""
    with get_db_context() as db:
        cover_id = db.execute(text("SELECT cover_id FROM artist_photos WHERE source = 'commons' AND file = :f LIMIT 1"),
                              {"f": file}).scalar()
    data = None
    if cover_id is None:
        try:
            data = commons.fetch(file)
        except commons.NotNow as e:
            logger.info("artist photo: Wikimedia gives none now: %s", e)
            return None
        except commons.Gone as e:
            logger.info("artist photo: Wikimedia has no picture %r: %s", file, e)
    with get_db_context() as db:
        if data is not None:
            cover_id = ingest_cover(db, data, source_type="external", source_path=f"commons:{file}")
        if cover_id is None:
            # none at its address, or nothing that decodes: not asked again
            # until the next list says the file is there
            db.execute(text("UPDATE commons_pictures SET gone = TRUE WHERE file = :f"), {"f": file})
            return None
        artist_photo.put_commons(db, artist_id, mbid, file, cover_id)
        return artist_photo.name_of(artist_photo.worn(artist_photo.choices(db, artist_id) or []))


async def _bring_photo(artist_id: str, ask_commons: bool) -> None:
    """One artist's turn: his folders' picture read, else — for a signer —
    Commons' fetched at the pace; what he wears now is said to the pages where
    it is another than before. A miss is no news."""
    global _photo_last_call
    before, now, fetch = await in_looks_lane(_bring_sync, artist_id)
    if fetch is not None and ask_commons and cooling_down(commons.COOLDOWN_SOURCE) is None:
        pause = _photo_last_call + _PHOTO_MIN_INTERVAL - time.monotonic()
        if pause > 0:
            await asyncio.sleep(pause)
        if _photos_stopped:
            return
        try:
            now = await in_looks_lane(_fetch_sync, artist_id, *fetch)
        finally:
            _photo_last_call = time.monotonic()
    if now != before:
        from routers.settings import tell_photos
        tell_photos({artist_id: now})


async def _fill_photos() -> None:
    """The one worker of the artist photos: what the pages asked for, one at a
    time, until nothing is left or the node stops (stop_photos). One artist's
    failure never stops the rest: he is asked for again at his next showing."""
    while _photo_asks and not _photos_stopped:
        artist_id, ask_commons = _photo_asks.take()
        try:
            await _bring_photo(artist_id, ask_commons)
        except Exception as e:
            logger.error(f"artist photo not brought for {artist_id}: {e}", exc_info=True)
        _photo_asks.ended()


async def want_photos(shown: List[Tuple[str, bool]]) -> None:
    """The artists a page shows with no photo, each (id, whether it is his
    own page's), as a signed request names them (routers/artists): the one
    way Wikimedia Commons is asked for a picture: the photo route takes no
    signature, so it names nobody outside. The order is the page's; what
    comes is said to the pages (`photos`)."""
    commons.missed()
    if cooling_down(commons.COOLDOWN_SOURCE) is not None:
        return      # Wikimedia told the node to wait: the next showing asks
    wanting = await in_covers_lane(_wanting, [artist_id for artist_id, _page in shown])
    if not wanting or _photos_stopped:
        return
    for artist_id, page in shown:
        if artist_id in wanting:
            _photo_asks.ask(artist_id, page, commons=True)
    _work_photos()


async def stop_photos() -> None:
    """The node is stopping (its lifespan's end): no picture is begun, and the
    one in flight ends — never cancelled: its thread would write to a database
    that is gone."""
    global _photos_stopped
    _photos_stopped = True
    _photo_asks.clear()
    if _photo_worker is not None:
        await asyncio.gather(_photo_worker, return_exceptions=True)


def _artist_uuid(artist_id: str) -> str:
    try:
        return str(uuid.UUID(artist_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="artist not found")


@router.get("/photo/{artist_id}")
async def get_artist_photo(request: Request, artist_id: str = FPath(..., min_length=36, max_length=36),
                           shown: str = Query("tile", pattern="^(tile|page)$")):
    """The photo an artist wears (artist_photo's one order), answered at once.

    Where a picture of the owner's own folders is still to be read, the one
    worker (_fill_photos) is asked for it, and what he wears meanwhile — or
    "none" — is the answer; the photo that comes is said to every page
    (`photos`, routers/settings.py), whose <img> of the artist asks again. A
    page that is told "none" asks for more itself, signed (want_photos).
    `shown=page`: the artist page's own photo, the person's act — brought
    first. A page that heard the word asks with `picture=`, the picture it
    names: a name for the browser's cache alone, read by nobody here."""
    artist_id = _artist_uuid(artist_id)
    found, wears, unread = await in_covers_lane(_choices, artist_id)
    if found is None:
        raise HTTPException(status_code=404, detail="artist not found")
    if unread and not _photos_stopped:
        _photo_asks.ask(artist_id, shown == "page")
        _work_photos()
    if wears is None:
        return Response(status_code=404, content=b"", headers={"Cache-Control": _WORN_CACHE})
    answer = await in_covers_lane(_worn, wears.cover_id, request.headers.get("if-none-match"), wears.cover_id)
    answer.headers["ETag"] = f'"{wears.cover_id}"'
    return answer


# A day: which album of his is best known changes slowly, and a photo that
# comes for him is another address (/photo)
_OWN_ALBUM_CACHE = "private, max-age=86400"


# No request waits for the Cover Art Archive: a page of sleeves would hold the
# browser's six connections, and the next page its own answer. What is not
# here within this is looked for on, and said to the pages once it is
_SLEEVE_PATIENCE = 0.5
_SLEEVES_MAX = 200
# Of the archive's share of fetches (_ART_MAX_FETCHES) what the sleeves may
# take: the albums a page shows are drawn from the same share, and come first
_sleeve_fetches = asyncio.Semaphore(4)
_sleeves: Dict[str, asyncio.Task] = {}      # artist -> the look for his sleeve
_sleeves_late: set = set()                  # those a page was told to do without meanwhile


def _own_albums_sync(artist_id: str) -> list:
    with get_db_context() as db:
        return artist_photo.own_albums(db, artist_id)


async def _find_sleeve(artist_id: str) -> tuple[int, str, bytes]:
    """The sleeve of his best-known own album that has one: the owner's
    files', else the Cover Art Archive's front, by the routes above and under
    their policy. 404 where none has, 503 where nobody can say now."""
    try:
        albums = await in_covers_lane(_own_albums_sync, artist_id)
        if albums is None:
            return 503, "", b""
        for album in albums:
            if album.media_file_id is not None:
                try:
                    answer = await get_cover_by_media(album.media_file_id)
                except HTTPException as e:
                    logger.info("no sleeve from file %s: %s", album.media_file_id, e.detail)
                else:
                    if answer.status_code == 200:
                        return 200, answer.media_type, answer.body
            url = album.cover_url or (CAA_FRONT_URL.format(rg=album.rg) if album.rg else None)
            source = art_source(url) if url else None
            if source is None:
                continue
            async with _sleeve_fetches:
                found = await _art_lookup(source, url)
            if found[0] != 404:
                break
        else:
            found = 404, "", b""
        if found[0] == 200 and artist_id in _sleeves_late:
            from routers.settings import SLEEVE, tell_photos
            tell_photos({artist_id: SLEEVE})
        return found
    finally:
        _sleeves_late.discard(artist_id)
        del _sleeves[artist_id]


@router.get("/own-album/{artist_id}")
async def get_own_album_cover(artist_id: str = FPath(..., min_length=36, max_length=36)):
    """The sleeve that stands in the place of a photo the artist has not
    (_find_sleeve); a 404, the initials' cue, where there is none or none yet:
    one that comes is said to the pages (`photos`), which ask again."""
    artist_id = _artist_uuid(artist_id)
    look = _sleeves.get(artist_id)
    if look is None:
        if len(_sleeves) >= _SLEEVES_MAX:
            return _defer_cover()
        look = _sleeves[artist_id] = asyncio.create_task(_find_sleeve(artist_id))
    done, _ = await asyncio.wait({look}, timeout=_SLEEVE_PATIENCE)
    if not done:
        _sleeves_late.add(artist_id)
        return Response(status_code=404, content=b"", headers={"Cache-Control": "no-store"})
    status, mime, body = look.result()
    if status == 200:
        return Response(content=body, media_type=mime,
                        headers={"Cache-Control": _OWN_ALBUM_CACHE, "X-Content-Type-Options": "nosniff"})
    if status == 404:
        return Response(status_code=404, content=b"", headers={"Cache-Control": "private, max-age=300"})
    return _defer_cover()       # nobody can say now: a later render asks


@router.get("/{cover_id}")
async def get_cover(cover_id: str = FPath(..., min_length=36, max_length=36)):
    """Serve WebP cover bytes by UUID. Long-cache headers."""
    try:
        cover_id = str(uuid.UUID(cover_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="cover not found")
    return await in_covers_lane(_serve_cover_bytes, cover_id)
