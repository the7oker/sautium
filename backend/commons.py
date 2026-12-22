"""Artist pictures from Wikimedia Commons (PHOTO-FREE-2, B-560).

THE LIST. Which picture Commons has of an artist, by whom and under what
licence, a node reads from one published file: every artist Wikidata has a
MusicBrainz id and an image for, built by scripts/commons-list.py and pinned
by its SHA-256 in commons_list.json (docs/RELEASING.md). It is taken whole at
the first start and again when the pin moves. So nobody is ever asked about
an artist, by name or by MBID: Wikidata and Commons learn nothing of whose
music this node holds.

THE PICTURE is fetched from Wikimedia's image host by the node itself, once,
when a page first shows the artist (routers/covers' one worker), at one of
its standard widths, one at a time with a pause between, under our own name;
and it is kept as a cover is. The browser asks the node alone. What refuses
us or cannot be reached is left alone for a while (api_cooldown,
'wikimedia'); a wait it names is waited out.

THE CREDIT is not optional: CC BY and BY-SA end with the first showing that
names nobody. A picture hangs on its row of the list by a foreign key
(artist_photos_credited), so none can be shown that has no credit here, and
one that leaves the list — deleted on Commons, its licence withdrawn — goes
from this node at the next list.
"""

import hashlib
import json
import logging
import tempfile
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import httpx
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values

import api_cooldown
from db_pool import db_query_one, transaction
from desktop import commons_list, tls_trust
from musicbrainz import USER_AGENT

logger = logging.getLogger(__name__)

COOLDOWN_SOURCE = "wikimedia"

PIN_PATH = Path(__file__).resolve().parent / "commons_list.json"
LIST_KEY = "commons.list"       # user_settings: the SHA-256 of the list this node holds
_LIST_TIMEOUT_S = 60
# A list that could not be had is tried again by the next page that misses a
# photo, no sooner than this
_LIST_AGAIN_S = 1800.0

_PICTURE_TIMEOUT_S = 20.0
_PICTURE_MAX_BYTES = 16 * 2**20     # a 960 px PNG is a megabyte or two

_loading = threading.Lock()
_starting = threading.Lock()
_loader: Optional[threading.Thread] = None
_list_failed_at: Optional[float] = None


# ── the list ─────────────────────────────────────────────────────────────────

def pin() -> Optional[dict]:
    """The list this release reads: its address, SHA-256 and size; None in a
    tree that pins none."""
    return json.loads(PIN_PATH.read_text(encoding="utf-8")) if PIN_PATH.exists() else None


def held() -> Optional[str]:
    row = db_query_one("SELECT value #>> '{}' AS sha FROM user_settings WHERE key = %(k)s", {"k": LIST_KEY})
    return row["sha"] if row else None


def ensure_list() -> bool:
    """The pinned list is in this node's table; fetched and read where it is
    not. True once it is here."""
    global _list_failed_at
    wanted = pin()
    if wanted is None:
        return False
    if held() == wanted["sha256"]:
        return True
    if not _loading.acquire(blocking=False):
        return False            # another thread is at it
    try:
        with tempfile.TemporaryDirectory(prefix="commons-list-") as folder:
            path = Path(folder) / "list.tsv.gz"
            _download(wanted, path)
            stats = load_list(path, wanted["sha256"])
    except (httpx.HTTPError, OSError, ValueError, psycopg2.Error) as e:
        _list_failed_at = time.monotonic()
        logger.warning("Wikimedia Commons' list of artist pictures (%s) could not be read, tried again "
                       "later: %s: %s", wanted["built"], type(e).__name__, e)
        return False
    finally:
        _loading.release()
    _list_failed_at = None
    logger.info("Wikimedia Commons' list of artist pictures of %s: %s", wanted["built"], stats)
    from routers.settings import tell_photos
    tell_photos({})             # the pages ask again for the photos they miss
    return True


def start() -> None:
    """The list, read beside the node's start; not while music plays here. One
    look at a time, one that waits for the music's end included."""
    global _loader

    def run() -> None:
        from desktop.p2p import load_meter
        load_meter.listening.hold()
        ensure_list()
    with _starting:
        if _loader is None or not _loader.is_alive():
            _loader = threading.Thread(target=run, daemon=True, name="commons-list")
            _loader.start()


def missed() -> None:
    """A page misses a photo: a list the start could not have (no network, a
    release whose file was not up yet) is tried again."""
    if _list_failed_at is not None and time.monotonic() - _list_failed_at >= _LIST_AGAIN_S:
        start()


def _download(wanted: dict, path: Path) -> None:
    digest, size = hashlib.sha256(), 0
    with httpx.Client(timeout=_LIST_TIMEOUT_S, follow_redirects=True, verify=tls_trust.context(),
                      headers={"User-Agent": USER_AGENT}) as client, \
            client.stream("GET", wanted["url"]) as resp, open(path, "wb") as out:
        resp.raise_for_status()
        for chunk in resp.iter_bytes():
            size += len(chunk)
            if size > wanted["size"]:
                raise ValueError(f"longer than the {wanted['size']} bytes this release names")
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != wanted["sha256"]:
        raise ValueError(f"its SHA-256 is {digest.hexdigest()}, not the one this release names")


def load_list(path: Path, sha256: str) -> dict:
    """The list in place of the one before, whole or not at all: a picture
    this node keeps whose file is no longer the artist's in it goes, with its
    bytes where nothing else wears them."""
    from covers import DROP_ORPHAN_PHOTOS_SQL
    licences, pictures = commons_list.read(path)
    with transaction(cursor_factory=RealDictCursor) as cur:
        cur.execute("""CREATE TEMP TABLE commons_new (mbid UUID PRIMARY KEY, file TEXT NOT NULL,
                           licence_id SMALLINT NOT NULL, credit TEXT, title TEXT) ON COMMIT DROP""")
        # A licence keeps its number here whatever the file calls it
        cur.execute("SELECT name, id FROM commons_licences")
        ids = {r["name"]: r["id"] for r in cur.fetchall()}
        number = {}
        for lic in licences.values():
            number[lic.number] = ids.setdefault(lic.name, max(ids.values(), default=0) + 1)
        execute_values(cur, """INSERT INTO commons_licences (id, name, url) VALUES %s
                               ON CONFLICT (id) DO UPDATE SET url = EXCLUDED.url""",
                       [(number[lic.number], lic.name, lic.url or None) for lic in licences.values()])
        execute_values(cur, "INSERT INTO commons_new VALUES %s",
                       ((p.mbid, p.file, number[p.licence], p.credit or None, p.title or None) for p in pictures),
                       page_size=500)
        cur.execute("SELECT count(*) AS n FROM artist_photos WHERE source = 'commons'")
        kept = cur.fetchone()["n"]
        cur.execute("""DELETE FROM commons_pictures p
                        WHERE NOT EXISTS (SELECT 1 FROM commons_new n WHERE n.mbid = p.mbid AND n.file = p.file)""")
        cur.execute("SELECT count(*) AS n FROM artist_photos WHERE source = 'commons'")
        left = kept - cur.fetchone()["n"]
        cur.execute(DROP_ORPHAN_PHOTOS_SQL)
        cur.execute("""
            INSERT INTO commons_pictures (mbid, file, licence_id, credit, title) SELECT * FROM commons_new
            ON CONFLICT (mbid) DO UPDATE
               SET licence_id = EXCLUDED.licence_id, credit = EXCLUDED.credit, title = EXCLUDED.title, gone = FALSE
             WHERE (commons_pictures.licence_id, commons_pictures.credit, commons_pictures.title, commons_pictures.gone)
                   IS DISTINCT FROM (EXCLUDED.licence_id, EXCLUDED.credit, EXCLUDED.title, FALSE)""")
        cur.execute("DELETE FROM commons_licences l WHERE NOT EXISTS "
                    "(SELECT 1 FROM commons_pictures p WHERE p.licence_id = l.id)")
        cur.execute("SELECT count(*) AS n FROM commons_pictures")
        n = cur.fetchone()["n"]
        cur.execute("""INSERT INTO user_settings (key, value) VALUES (%s, to_jsonb(%s::text))
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (LIST_KEY, sha256))
        cur.execute("ANALYZE commons_pictures")
    return {"pictures": n, "licences": len(licences), "taken_back": left}


# ── a picture ────────────────────────────────────────────────────────────────

class Gone(Exception):
    """Wikimedia has no picture at the file's address."""


class NotNow(Exception):
    """Wikimedia refused, or could not be reached: its cooldown is armed."""


# When a file's own request last failed at Wikimedia's side, and when any was
# last served: a file that fails again though others came between is one it
# cannot serve; in an outage none comes, and none is given up
_broken: dict = {}
_served_at = float("-inf")


def _asked_wait(retry_after: str) -> int:
    """The seconds a Retry-After names, as a number or a date; 0 for none."""
    if retry_after.isdigit():
        return int(retry_after)
    try:
        until = parsedate_to_datetime(retry_after)
    except (TypeError, ValueError):
        return 0
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return max(0, int((until - datetime.now(timezone.utc)).total_seconds()))


def fetch(file: str) -> bytes:
    """The picture's bytes, once, from Wikimedia's image host. An answer about
    this file (none, moved, none it can draw) is Gone; a refusal of us, a
    failure of theirs or no answer is NotNow and arms the cooldown."""
    global _served_at
    url = commons_list.picture_url(file)
    try:
        with httpx.Client(timeout=_PICTURE_TIMEOUT_S, verify=tls_trust.context(),
                          headers={"User-Agent": USER_AGENT}) as client, client.stream("GET", url) as resp:
            status = resp.status_code
            if status == 200:
                if not resp.headers.get("content-type", "").startswith("image/"):
                    raise Gone(f"it is {resp.headers.get('content-type')!r}")
                data = bytearray()
                for chunk in resp.iter_bytes():
                    data += chunk
                    if len(data) > _PICTURE_MAX_BYTES:
                        raise Gone(f"past {_PICTURE_MAX_BYTES} bytes")
                api_cooldown.clear(COOLDOWN_SOURCE)
                _served_at = time.monotonic()
                _broken.pop(file, None)
                return bytes(data)
            after = resp.headers.get("retry-after", "")
    except httpx.HTTPError as e:
        api_cooldown.arm(COOLDOWN_SOURCE, f"{type(e).__name__}: {e}", escalate=False)
        raise NotNow(str(e)) from e
    if status < 500 and status not in (403, 429):
        raise Gone(f"HTTP {status}")
    if status >= 500:
        before, _broken[file] = _broken.get(file), time.monotonic()
        if before is not None and _served_at > before:
            raise Gone(f"HTTP {status}, twice, while others are served")
    api_cooldown.arm(COOLDOWN_SOURCE, f"HTTP {status}", escalate=status < 500, at_least=_asked_wait(after))
    raise NotNow(f"HTTP {status}")
