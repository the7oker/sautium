"""
LRCLIB API integration for Sautium.
Fetches plain and synced (LRC) lyrics from lrclib.net.

Within LRCLIB's rules (its docs and API terms § 2, read 2026-12-11; LYRICS-2):
one pace for every request this process makes — at most one begins each
PACE_S, under the ~90 a minute LRCLIB allows an identified client and past
its 200–500 ms between requests — and its `Retry-After` honoured: a 429 or a
5xx pauses every request of the process until the time it names, with a
little jitter. The waits are the pace's alone (`_turn`), never a sleep in a
caller's loop.

A text is asked for when a person plays or opens a track (`ask`,
`ask_later`); the whole library only by the owner's switch
(routers.settings.lyrics_whole_library_on, the background's lyrics step) or
the CLI's fetch-lyrics, since 2026-12-11 (LYRICS-2, the owner's decision on
LYRICS-1's R3).
"""

import email.utils
import logging
import random
import re
import threading
import time
from concurrent.futures import Future
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

import httpx
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

import api_cooldown
from desktop import tls_trust
from models import TrackLyrics, ExternalMetadata

logger = logging.getLogger(__name__)

LRCLIB_BASE_URL = "https://lrclib.net"
# LRCLIB asks a client to name itself (API terms § 2): the application and
# where it lives, nothing of the person running it
USER_AGENT = "Sautium (+https://github.com/the7oker/sautium)"

# One request begins at most every PACE_S in this process: ~86 a minute.
PACE_S = 0.7
# A Retry-After this short is waited out inside the call, in the pace; a
# longer one ends the call (the caller records a retryable 'error') and the
# pause holds every later request until it ends.
WAIT_MAX_S = 10.0
# The most a pause's jitter adds to the wait LRCLIB named
_JITTER_MAX_S = 1.0
# A Retry-After past this is read as a fault of the header, not a schedule
RETRY_AFTER_CAP_S = 24 * 3600.0
# A 429 whose Retry-After is longer than this, or that names none, arms the
# persistent cooldown too (api_cooldown, 30 min and up): a restart must not
# ask before LRCLIB's time. A shorter one is the in-process pause alone, so
# a play after it is asked as soon as LRCLIB allows.
_COOLDOWN_OVER_S = 30 * 60.0
# What LRCLIB's rules leave a client to choose on a 5xx or a transport
# failure that names no Retry-After: 1, 2 and 4 s, then the call ends
_BACKOFF_S = 1.0

_pace_lock = threading.Lock()
_next_at = 0.0          # time.monotonic() before which no request begins
_paused_until = 0.0     # the latest Retry-After (or backoff) LRCLIB asked for


class Paused(Exception):
    """LRCLIB asked this process to wait longer than a call waits: nothing
    is sent until `left` seconds pass."""

    def __init__(self, left: float):
        super().__init__(f"LRCLIB asked to wait {left:.0f} s")
        self.left = left


def _turn(not_before: float = 0.0) -> None:
    """Take the next slot of the pace, not before `not_before` (a call's own
    backoff). The lock is held through the wait, which queues the callers
    onto the pace: it spaces the STARTS. A pause LRCLIB asked for longer
    than a call waits is not waited out here."""
    global _next_at
    with _pace_lock:
        now = time.monotonic()
        left = _paused_until - now
        if left > WAIT_MAX_S + _JITTER_MAX_S:
            raise Paused(left)
        start = max(now, _next_at, _paused_until, not_before)
        if start > now:
            time.sleep(start - now)
        _next_at = start + PACE_S


def _pause(seconds: float) -> float:
    """Hold every request of the process `seconds` from now, with jitter
    (no two clients LRCLIB paused together come back in step); the pause
    only ever lengthens. Returns the seconds held."""
    global _paused_until
    held = seconds + random.uniform(0.0, min(_JITTER_MAX_S, seconds * 0.1))
    with _pace_lock:
        _paused_until = max(_paused_until, time.monotonic() + held)
    return held


def retry_after(resp: "httpx.Response") -> Optional[float]:
    """The seconds a Retry-After names — a number of seconds or an HTTP
    date — or None when the answer names none it can be read by."""
    value = resp.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return min(RETRY_AFTER_CAP_S, max(0.0, seconds))

# /api/get refuses the whole lookup with a 400 for a duration outside this
# range (seconds, both ends taken), though LRCLIB holds longer records — its
# publish takes any length. A DJ mix or a long suite is therefore asked by its
# names alone (title, artist, the album when there is one), and LRCLIB then
# answers its oldest record of those names, whatever its length. No length
# check follows: lyrics are kept per track, and a track is every edition of
# the song (uuid5 of artist and title) — one file's length cannot judge it.
DURATION_RANGE = (1, 3600)


class LrclibService:
    """Service for fetching and storing lyrics from LRCLIB."""

    def __init__(self):
        self.client = httpx.Client(
            base_url=LRCLIB_BASE_URL,
            headers={"User-Agent": USER_AGENT},
            timeout=10.0,
            verify=tls_trust.context(),
        )
        logger.info("LRCLIB service initialized")

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _get_with_retry(self, path: str, params: dict, max_retries: int = 3) -> "httpx.Response":
        """GET in the process's pace, again on transient failures (timeouts,
        network errors, 429, 5xx) after the wait LRCLIB names (Retry-After)
        or, where it names none, 1, 2 and 4 s — every wait the pace's. A 404
        (no record now) and a 400 (the request refused) return immediately,
        for the caller to judge: a retry within seconds would not change
        either. Any other 4xx raises. A transient error that outlasts the
        retries, or a Retry-After longer than a call waits, propagates, so
        the caller records a retryable 'error' rather than poisoning the
        negative cache with a permanent not_found for what was only a blip
        (LRCLIB read-times-out on niche/Cyrillic queries — those must be
        retried, not cached as missing)."""
        not_before = 0.0
        for attempt in range(max_retries + 1):
            last = attempt == max_retries
            _turn(not_before)
            try:
                resp = self.client.get(path, params=params)
            except httpx.TransportError:
                # One query's failure (a read time-out on a niche query): its
                # own retry waits, never another caller's
                if not last:
                    not_before = time.monotonic() + _BACKOFF_S * (2 ** attempt)
                    continue
                raise
            if resp.status_code in (400, 404):
                api_cooldown.clear('lrclib')   # lrclib responded — not banned
                return resp
            if resp.status_code == 429 or resp.status_code >= 500:
                asked = retry_after(resp)
                # LRCLIB's word, or its trouble, holds every request of the
                # process; after the last try only its word does
                if asked is not None:
                    _pause(asked)
                elif not last:
                    _pause(_BACKOFF_S * (2 ** attempt))
                if not last and (asked is None or asked <= WAIT_MAX_S):
                    continue
                if resp.status_code == 429 and (asked is None or asked > _COOLDOWN_OVER_S):
                    api_cooldown.arm('lrclib', f"HTTP 429, Retry-After {asked:.0f} s"
                                     if asked is not None else "HTTP 429")
            resp.raise_for_status()
            api_cooldown.clear('lrclib')
            return resp

    def get_lyrics(
        self,
        track_name: str,
        artist_name: str,
        album_name: Optional[str] = None,
        duration: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch lyrics from LRCLIB via exact match (/api/get).

        Returns dict with id, plainLyrics, syncedLyrics, instrumental, etc.
        Returns None if not found, or if LRCLIB refused the lookup — the
        caller's search fallback runs either way.
        """
        params = {
            "track_name": track_name,
            "artist_name": artist_name,
        }
        if album_name:
            params["album_name"] = album_name
        if duration is not None and DURATION_RANGE[0] <= duration <= DURATION_RANGE[1]:
            params["duration"] = duration

        # A 404 (no record) and a 400 (refused) return None. Rate-limit (429),
        # 5xx, timeouts and network errors must propagate so the caller records a
        # retryable 'error' — swallowing them as None used to poison the negative
        # cache, marking tracks lyric-less forever after a transient blip.
        resp = self._get_with_retry("/api/get", params)
        if resp.status_code == 400:
            logger.warning("LRCLIB refused the exact lookup as invalid (HTTP 400)")
            logger.debug(f"LRCLIB 400 on /api/get: {resp.text[:200]}")
            return None
        if resp.status_code == 404:
            return None
        return resp.json()

    def search_lyrics(
        self,
        track_name: str,
        artist_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fallback search via /api/search: the first record of this title by
        this artist, or None. The fields go structured, each matched in its
        own column — with `q` LRCLIB ignores artist_name and matches the
        title's words anywhere, so another artist's song came first.
        """
        params = {"track_name": track_name}
        if artist_name:
            params["artist_name"] = artist_name

        resp = self._get_with_retry("/api/search", params)
        if resp.status_code in (400, 404):
            # LRCLIB's search neither validates nor misses with a 404 (a miss is
            # []): either came from in front of it and says nothing about this
            # track, so it is stored as a retryable 'error', never a miss
            resp.raise_for_status()
        results = resp.json()
        return results[0] if results else None

    def fetch_and_store(
        self,
        db: Session,
        track_id: str,
        track_name: str,
        artist_name: str,
        album_name: Optional[str] = None,
        duration: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Fetch lyrics from LRCLIB and store in track_lyrics + external_metadata.

        Returns dict with:
          - status: 'synced' | 'plain' | 'instrumental' | 'not_found' | 'error'
          - data: the lyrics dict (if found)
        """
        track_id_str = str(track_id)

        # Try exact match first, then the search fallback. A transient failure
        # (429/5xx/network/timeout) propagates out of get_lyrics/search_lyrics and
        # is recorded as a retryable 'error'; only LRCLIB's own answer — no
        # record from either lookup — becomes not_found below.
        # This keeps the negative cache free of transient blips.
        try:
            data = self.get_lyrics(track_name, artist_name, album_name, duration)
            if data is None:
                data = self.search_lyrics(track_name, artist_name)
        except Exception as e:
            # The track looked up, and the request URL an HTTP error names it
            # in, are the listener's: the WARNING says only what failed
            status = getattr(getattr(e, "response", None), "status_code", None)
            logger.warning("LRCLIB transient failure: %s",
                           f"HTTP {status}" if status else type(e).__name__)
            logger.debug(f"LRCLIB transient failure for {artist_name} - {track_name}: {e}")
            self._store_external_metadata(db, track_id_str, "error", None)
            return {"status": "error", "error": str(e)}

        if data is None:
            # A miss: neither lookup found this song
            self._store_external_metadata(db, track_id_str, "not_found", None)
            return {"status": "not_found"}

        # Determine status
        is_instrumental = data.get("instrumental", False)
        has_synced = bool(data.get("syncedLyrics"))
        has_plain = bool(data.get("plainLyrics"))

        if is_instrumental:
            status = "instrumental"
        elif has_synced:
            status = "synced"
        elif has_plain:
            status = "plain"
        else:
            # Empty response — treat as not found
            self._store_external_metadata(db, track_id_str, "not_found", None)
            return {"status": "not_found"}

        # An upsert, never read-then-insert: the whole-library pass and a
        # play's ask may store the same track at once
        fields = dict(
            plain_lyrics=data.get("plainLyrics"),
            synced_lyrics=data.get("syncedLyrics"),
            instrumental=is_instrumental,
            external_id=data.get("id"),
        )
        db.execute(
            pg_insert(TrackLyrics)
            .values(track_id=track_id, source="lrclib", **fields)
            .on_conflict_do_update(
                index_elements=[TrackLyrics.track_id, TrackLyrics.source],
                set_={**fields, "updated_at": func.now()},
            )
        )
        self._store_external_metadata(db, track_id_str, "success", data.get("id"))
        # the Lyrics rows of Settings › Library and the Streaming library
        import library_counts
        library_counts.moved()
        return {"status": status, "data": data}

    def _store_external_metadata(
        self, db: Session, track_id_str: str, fetch_status: str, external_id: Optional[int]
    ):
        """Store this track's verdict (an upsert) and commit the ask."""
        meta_data = {"external_id": external_id} if external_id else {}
        db.execute(
            pg_insert(ExternalMetadata)
            .values(entity_type="track", entity_id=track_id_str, source="lrclib",
                    metadata_type="lyrics", data=meta_data, fetch_status=fetch_status)
            .on_conflict_do_update(
                constraint="uq_external_metadata",
                set_={"data": meta_data, "fetch_status": fetch_status,
                      "updated_at": func.now()},
            )
        )
        db.commit()

    @staticmethod
    def parse_lrc(lrc_text: str) -> List[Dict[str, Any]]:
        """
        Parse LRC format text into a list of {time_ms, text} objects.

        LRC format: [mm:ss.xx] lyrics text
        """
        if not lrc_text:
            return []

        lines = []
        pattern = re.compile(r"\[(\d{2}):(\d{2})\.(\d{2,3})\]\s*(.*)")

        for line in lrc_text.strip().split("\n"):
            match = pattern.match(line.strip())
            if match:
                minutes = int(match.group(1))
                seconds = int(match.group(2))
                centis = match.group(3)
                # Handle both .xx (centiseconds) and .xxx (milliseconds)
                if len(centis) == 2:
                    ms = int(centis) * 10
                else:
                    ms = int(centis)
                time_ms = (minutes * 60 + seconds) * 1000 + ms
                text = match.group(4)
                lines.append({"time_ms": time_ms, "text": text})

        return lines


def paused_for() -> float:
    """Seconds left of a wait LRCLIB asked of this process, 0 when none."""
    return max(0.0, _paused_until - time.monotonic())


def waits_long() -> bool:
    """LRCLIB asked this process to wait longer than a call waits."""
    return paused_for() > WAIT_MAX_S + _JITTER_MAX_S


# The tracks whose ask is under way: a second caller (a stream's lyrics
# enricher and the play of the same track) gets the first's answer
_asking: Dict[str, Future] = {}
_asking_lock = threading.Lock()


def ask(track_id, title: str, artist: str, album: Optional[str] = None,
        duration: Optional[float] = None,
        svc: Optional[LrclibService] = None) -> str:
    """A track a person plays or opens: its lyrics from LRCLIB, stored,
    unless the track holds a lyrics row or LRCLIB's recorded miss. Never
    waits for the music (a person's own act, CLAUDE.md); waits only for its
    slot in the pace. Returns 'held', 'missing' (a recorded miss), 'waiting'
    (LRCLIB asked this process to wait, or the source cools down: nothing
    sent, nothing recorded — the track is asked again at its next play) or
    the fetch's status (LrclibService.fetch_and_store). The whole-library
    pass asks through here too, with its one client (`svc`), so a track is
    never asked twice at once."""
    tid = str(track_id)
    with _asking_lock:
        running = _asking.get(tid)
        if running is None:
            mine = _asking[tid] = Future()
    if running is not None:
        return running.result()
    try:
        status = _ask(tid, title, artist, album, duration, svc)
    except BaseException as e:
        mine.set_exception(e)
        raise
    finally:
        with _asking_lock:
            _asking.pop(tid, None)
    mine.set_result(status)
    return status


def _ask(tid: str, title: str, artist: str, album: Optional[str],
         duration: Optional[float], svc: Optional[LrclibService]) -> str:
    import uuid
    from sqlalchemy import text
    from database import SessionLocal
    with SessionLocal() as db:
        held, verdict = db.execute(text("""
            SELECT EXISTS (SELECT 1 FROM track_lyrics WHERE track_id = CAST(:t AS uuid)),
                   (SELECT fetch_status::text FROM external_metadata
                     WHERE entity_type = 'track' AND entity_id = :t
                       AND source = 'lrclib' AND metadata_type = 'lyrics')"""),
            {"t": tid}).one()
    if held:
        return "held"
    if verdict == "not_found":
        return "missing"
    if api_cooldown.cooling_down("lrclib") or waits_long():
        return "waiting"
    # The caller's client stays open for its next ask
    with (nullcontext(svc) if svc else LrclibService()) as client, SessionLocal() as db:
        result = client.fetch_and_store(
            db, track_id=uuid.UUID(tid), track_name=title, artist_name=artist,
            album_name=album or None, duration=int(duration) if duration else None)
    logger.debug("lyrics asked for a track: %s", result.get("status"))
    return result.get("status")


def ask_later(track_id, title: str, artist: str, album: Optional[str] = None,
              duration: Optional[float] = None) -> None:
    """`ask`, off the caller's thread: playback's status thread calls it
    for the track that plays."""
    if not track_id or not title or not artist:
        return

    def run() -> None:
        try:
            ask(track_id, title, artist, album, duration)
        except Exception:
            logger.exception("lyrics ask for a playing track failed")
    threading.Thread(target=run, daemon=True, name="lrclib-ask").start()
