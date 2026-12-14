"""Sautium's listens, submitted to the person's ListenBrainz account.

The tracker reports a listen where it scrobbles to Last.fm — the scrobble
rule's point (playback/tracker.py: half the track or four minutes, at least
30 s; or heard to its end) — and `playing_now` where it sends Last.fm's
now-playing. An excerpt opens no listen, so none is ever submitted.

A listen is not sent from the poller's thread: queue() writes it to the
outbox (`listenbrainz_outbox`) in one statement — the names, the MBIDs this
node holds for it, its length — gated by the person's switch, and wakes the
one consumer, which sends what waits: the one listen as `single`, a backlog
as `import` batches. A row leaves only when ListenBrainz said 200. The
consumer is woken by events alone — a listen queued, a token validated, the
switch turned on, the backend's start; a failure that is not about the
listen (no connection, a 5xx) leaves the rows for the next event, a 429 or a
spent window waits ListenBrainz's own Reset-In (its pace, not ours to
guess), a 401 marks the token refused and keeps the rows for the next one,
and a 400 drops the one listen ListenBrainz will never take. `playing_now`
is never queued: it is stale a moment later.

What is sent: the artist, title and release as the queue names them, the
listen's start, its length, the recording MBID of its file (else the one
recording the track is bound to), the release MBID of the file's copy, the
MBIDs of its primary artists (each where it has exactly one), and Sautium as
the media player and the submitting client with the version this node runs.
The track is the one the listen is of now, as its history row reads it — a
streamed listen of a track the canon rewrote meanwhile still names its
MBIDs.
"""

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from db_pool import db_execute, db_query, db_query_one
from play_stats import listen_track_sql

logger = logging.getLogger(__name__)

PLAYER = "Sautium"

_wake = threading.Event()
_started = False
_version: Optional[str] = None


def _running_version() -> str:
    global _version
    if _version is None:
        from config import running_version
        _version = running_version()
    return _version


# The switch on and a token kept (refused or not: the listens wait for the
# next token) — read in the statement that queues, so a listen is queued
# exactly when the switch is on as it is queued (the tracker asks again at
# every tick past the scrobble point and at the listen's end, as for Last.fm)
# — the token row FOR SHARE: a disconnect or another account's connect
# committing meanwhile is waited for and read, so no listen is queued for an
# account that is gone (listenbrainz_auth)
_GATE_SQL = """EXISTS (SELECT 1 FROM user_settings WHERE key = 'listenbrainz.submit'
                                                     AND value = 'true'::jsonb)
               AND EXISTS (SELECT 1 FROM user_settings WHERE key = 'listenbrainz.token' FOR SHARE)"""

# The track the listen is of now, whose binding and artists name it: its
# file's, else where the canon took its uuid — a streamed listen keeps the
# uuid it was queued with (play_stats.listen_track_sql, B-276)
_HEARD = f"{listen_track_sql('%(mf)s', '%(t)s::uuid')} AS id"


def queue(*, track_id: str, media_file_id: Optional[int], started_at, artist: str, title: str,
          album: Optional[str], duration: Optional[float]) -> bool:
    """One listen into the outbox, when the person's switch is on; wakes the
    consumer. Called by the tracker from the scrobble rule's point on. True
    once the listen is in the outbox (queued now, or before)."""
    if not (artist and title):
        return True
    row = db_execute(f"""
        INSERT INTO listenbrainz_outbox (listened_at, artist, title, release, recording_mbid,
                                         release_mbid, artist_mbids, duration_ms)
        SELECT %(at)s, %(artist)s, %(title)s, %(album)s,
               COALESCE((SELECT mf.recording_mbid FROM media_files mf WHERE mf.id = %(mf)s),
                        (SELECT min(tm.recording_mbid::text)::uuid FROM track_mbids tm
                          WHERE tm.track_id = heard.id HAVING count(*) = 1)),
               (SELECT av.release_mbid FROM media_files mf
                  JOIN album_variants av ON av.id = mf.album_variant_id WHERE mf.id = %(mf)s),
               -- an artist's one MBID, bound neither by a guess (phantom) nor
               -- by the AI canon's judgment: a listen is a public record
               -- under the person's name, and ListenBrainz maps a name itself
               ARRAY(SELECT min(am.mbid::text)::uuid FROM track_artists ta
                       JOIN artist_mbids am ON am.artist_id = ta.artist_id
                      WHERE ta.track_id = heard.id AND ta.role = 'primary'
                      GROUP BY ta.artist_id
                     HAVING count(*) = 1 AND bool_and(am.confidence NOT IN ('phantom', 'ai'))),
               %(ms)s
          FROM (SELECT {_HEARD}) heard
         WHERE {_GATE_SQL}
        ON CONFLICT (listened_at) DO UPDATE SET queued_at = listenbrainz_outbox.queued_at
        RETURNING 1 AS queued""",
        {"at": started_at, "artist": artist[:500], "title": title[:500],
         "album": (album or None) and album[:500], "mf": media_file_id, "t": track_id,
         "ms": round(duration * 1000) if duration and duration > 0 else None})
    if row:
        _wake.set()
    return bool(row)


def playing_now(*, artist: str, title: str, album: Optional[str], duration: Optional[float]) -> None:
    """ListenBrainz's now-playing for a listen that began: sent once, off
    the poller's thread, never kept."""
    import listenbrainz_auth
    if not (artist and title) or not listenbrainz_auth.held() or not listenbrainz_auth.submitting():
        return
    token, gen = listenbrainz_auth.credentials()
    listen = _listen({"artist": artist, "title": title, "release": album, "recording_mbid": None,
                      "release_mbid": None, "artist_mbids": [],
                      "duration_ms": round(duration * 1000) if duration and duration > 0 else None},
                     with_time=False)

    def _send():
        import listenbrainz_api as api
        if not listenbrainz_auth.current(gen):
            return
        try:
            api.submit(token, "playing_now", [listen])
        except api.Unauthorized:
            listenbrainz_auth.token_refused(gen)
        except (api.Unavailable, api.Refused) as e:
            logger.info("ListenBrainz now-playing not sent: %s", e)

    threading.Thread(target=_send, daemon=True, name="listenbrainz-now").start()


def wake() -> None:
    """Something changed that may let waiting listens go out: a token
    validated, the switch turned on."""
    _wake.set()


def start() -> None:
    """The consumer (backend startup); listens a last run left are sent at
    once."""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_consume, daemon=True, name="listenbrainz-submit").start()
    if db_query_one("SELECT 1 AS x FROM listenbrainz_outbox LIMIT 1"):
        _wake.set()


def _consume() -> None:
    while True:
        _wake.wait()
        _wake.clear()
        try:
            drain()
        except Exception as e:
            logger.error("ListenBrainz submission failed: %s", e, exc_info=True)


def _listen(r: Dict[str, Any], with_time: bool = True) -> Dict[str, Any]:
    info: Dict[str, Any] = {"media_player": PLAYER, "media_player_version": _running_version(),
                            "submission_client": PLAYER, "submission_client_version": _running_version()}
    if r["recording_mbid"]:
        info["recording_mbid"] = str(r["recording_mbid"])
    if r["release_mbid"]:
        info["release_mbid"] = str(r["release_mbid"])
    if r["artist_mbids"]:
        info["artist_mbids"] = [str(a) for a in r["artist_mbids"]]
    if r["duration_ms"]:
        info["duration_ms"] = int(r["duration_ms"])
    meta: Dict[str, Any] = {"artist_name": r["artist"], "track_name": r["title"], "additional_info": info}
    if r["release"]:
        meta["release_name"] = r["release"]
    listen: Dict[str, Any] = {"track_metadata": meta}
    if with_time:
        listen["listened_at"] = int(r["listened_at"].timestamp())
    return listen


def _waiting(limit: int) -> List[Dict[str, Any]]:
    # uuid[] as text[]: psycopg2 reads an array of a type it has no adapter
    # for as the array's literal
    return db_query("""SELECT listened_at, artist, title, release, recording_mbid, release_mbid,
                              artist_mbids::text[] AS artist_mbids, duration_ms
                         FROM listenbrainz_outbox ORDER BY listened_at LIMIT %(n)s""", {"n": limit})


def _sent(rows: List[Dict[str, Any]]) -> None:
    db_execute("DELETE FROM listenbrainz_outbox WHERE listened_at = ANY(%s)",
               ([r["listened_at"] for r in rows],))


def drain() -> None:
    """Send what waits, oldest first, until the outbox is empty or a send
    fails; the next event takes it from there."""
    import listenbrainz_api as api
    import listenbrainz_auth
    while listenbrainz_auth.submitting():
        token, gen = listenbrainz_auth.credentials()
        rows = _waiting(api.SUBMIT_BATCH)
        if not rows:
            return
        pause = api.paused_for()
        if pause > 0:
            # ListenBrainz's own word on when its window opens again
            time.sleep(pause)
            continue
        if not listenbrainz_auth.current(gen):
            # Replaced or disconnected since the rows were read: read again
            continue
        try:
            api.submit(token, "single" if len(rows) == 1 else "import", [_listen(r) for r in rows])
        except api.RateLimited:
            continue
        except api.Unauthorized:
            listenbrainz_auth.token_refused(gen)
            return
        except api.Unavailable as e:
            logger.info("ListenBrainz did not take %d listen(s) now (%s) — they wait for the next one",
                        len(rows), e)
            return
        except api.Refused as e:
            if len(rows) > 1:
                if _one_by_one(token, gen, rows) or api.paused_for() > 0:
                    continue
                return
            logger.error("ListenBrainz refused a listen for good (%s) — it is dropped", e)
        _sent(rows)


def _one_by_one(token: str, gen: int, rows: List[Dict[str, Any]]) -> bool:
    """A batch ListenBrainz refused: each listen alone, the refused one
    dropped, the rest sent. False when a send failed otherwise (the rest
    waits, as in drain); True (read again) when the account changed."""
    import listenbrainz_api as api
    import listenbrainz_auth
    for r in rows:
        if not listenbrainz_auth.current(gen):
            return True
        try:
            api.submit(token, "import", [_listen(r)])
        except api.Refused as e:
            logger.error("ListenBrainz refused a listen for good (%s) — it is dropped", e)
        except api.Unauthorized:
            listenbrainz_auth.token_refused(gen)
            return False
        except api.Unavailable:
            return False
        _sent([r])
    return True
