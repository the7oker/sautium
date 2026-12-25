"""
Cover art: a file's cover, looked for when it is first shown.

Resolution order for a single media_file:
  1. the picture embedded in the file (FLAC PICTURE type 3, ID3's APIC, MP4's
     covr) — preferred source
  2. a sleeve in its folder (cover > folder > front > ...)
  3. what the album's other files wear (sql_queries.shown_cover), read at each
     showing and never kept as this file's
  4. the Cover Art Archive's front of the album's release group, where the
     canon bound one

Each source is hashed (BLAKE2b-256) for dedup, resized to 1024px WebP q=85 and
stored as a blob. Perceptual hash (imagehash.phash) is computed for future
near-duplicate detection (different encodings / re-rips of same art).

THREE ANSWERS OF A DISK (since 2026-12-23, DOORS-1). A picture; none; and
"not now": a file, a folder or a picture that could not be read — a disk that
is away for a moment, a share that stalls — says nothing of what it holds
(NotNow), so nothing is kept and the next showing looks again; the next best
picture that can be read is shown meanwhile. "None" is the
SENTINEL_COVER_ID, a singleton row of `covers` (`00000000-…`), and means the
disk alone: the archive is asked apart from it, at the showing, under the
policy every outside cover has (routers/covers._art_lookup), so an album the
canon binds later, or a front that is added later, is found.

A COVER FOLLOWS ITS DISK. `media_files.cover_id` NULL is "to look for": a file
with another picture in it is there again as the scan reads it
(scanner._REREAD_SQL), and so is every file of a folder whose sleeve came,
changed or went as the walk hands it in (folder_pictures.saw). The picture they
took off goes with them where nothing else wears it (let_go), as a removed
file's does. A look keeps what it found only while
both stand as it read them (_keep). No cover of an album is chosen by hand:
the owner's own pictures are an artist's photo and his avatar, elsewhere.

A look is of one copy of an album — the files of an album in one folder — so
showing one of its tracks warms the covers of the whole album, and a folder of
a thousand loose files is not read for one of them.

Public entry points:
  standing(media_file_id, gone) -> Optional[Standing]      # what it wears now
  look_on_disk(sessions, media_file_id) -> {media_file_id: cover_id or None}
  keep_front(db, group[, image]) -> Optional[UUID]         # the archive's
  art_source(url) / fetch_art(source, url)   # outside art, by ART_SOURCES only
"""

import asyncio
import errno
import hashlib
import io
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Callable, ContextManager, Dict, List, NamedTuple, Optional, Sequence, Tuple

import httpx
import imagehash
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from PIL import EpsImagePlugin, Image
from sqlalchemy import text
from sqlalchemy.orm import Session

from caa import CAA_FRONT_URL
from config import settings
from db_pool import db_query_one
from desktop import tls_trust
from sql_queries import HERE, NO_COVER, shown_cover
from uuid_utils import NAMESPACE


SENTINEL_COVER_ID = uuid.UUID(NO_COVER)

logger = logging.getLogger(__name__)

# An artist's photo is kept here as a cover is (artist_photo.py says whose):
# the same bounded reader, the same WebP, its own reference.

# What a cover is decoded as — the raster formats covers come in, nothing a
# Pillow plugin reads beyond them (EPS through Ghostscript, WMF/EMF through
# the OS): a picture comes from music files and outside hosts the node does
# not vouch for. Ghostscript is off for the process all the same.
COVER_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
EpsImagePlugin.gs_binary = False

TARGET_MAX_DIM = 1024
WEBP_QUALITY = 85

# Filename priority (higher rank = earlier in tuple).
_NAME_PRIORITY: Tuple[str, ...] = ("cover", "folder", "front", "albumart", "album")
# A file named one of these is an album's sleeve, never an artist's photo
# (folder_pictures)
SLEEVE_NAMES = frozenset(_NAME_PRIORITY)

# Extension priority — prefer lossless masters since we re-encode to WebP anyway.
_EXT_PRIORITY = {
    ".tiff": 5, ".tif": 5,
    ".png": 4,
    ".webp": 3,
    ".jpg": 2, ".jpeg": 2,
    ".bmp": 1,
}


def _cover_uuid(content_hash: bytes) -> uuid.UUID:
    """Deterministic UUID v5 from content hash."""
    return uuid.uuid5(NAMESPACE, f"cover:{content_hash.hex()}")


def _phash_to_signed_int64(unsigned: int) -> int:
    """Reinterpret an unsigned 64-bit bit pattern as signed int64 for BIGINT storage.

    imagehash returns 0..2^64-1; PostgreSQL BIGINT is signed (-2^63..2^63-1).
    Bit pattern is preserved — equality and bit-level ops (xor / popcount) still work.
    """
    if unsigned >= (1 << 63):
        return unsigned - (1 << 64)
    return unsigned


class NotNow(Exception):
    """A file, its folder or a picture could not be read now: it says nothing
    of whether there is a cover."""


def sleeve_rank(name: str) -> int:
    """How good a sleeve a file of this name is, 0 for none. The name's rank
    before the extension's: a `front.png` beats `cover.jpg` only where `cover`
    is absent; TIFF/PNG beats JPEG at equal name rank."""
    stem, dot, ext = name.lower().rpartition(".")
    ext_rank = _EXT_PRIORITY.get(dot + ext)
    if not stem or ext_rank is None:
        return 0
    return next(((len(_NAME_PRIORITY) - i) * 10 + ext_rank
                 for i, start in enumerate(_NAME_PRIORITY) if stem.startswith(start)), 0)


def sleeve_order(name: str) -> tuple:
    """What sorts sleeves of one folder, the best first; of two alike the
    shorter name (`cover.jpg`, not `cover-back.jpg`)."""
    return (-sleeve_rank(name), len(name), name)


def sleeves_in(folder: Path) -> List[Path]:
    """The sleeves lying in the folder, the best first."""
    try:
        with os.scandir(folder) as entries:
            found = [entry.name for entry in entries if sleeve_rank(entry.name) and entry.is_file()]
    except OSError as e:
        raise NotNow(f"{folder}: {e}") from e
    return [folder / name for name in sorted(found, key=sleeve_order)]


class _File(io.FileIO):
    """An audio file as mutagen reads it. A read or a seek that failed is kept
    here: mutagen takes one for the file's end or for a damaged tag, and goes
    on. EINVAL is no failure of the disk's: a short file has no place so far
    before its end."""

    failed: Optional[OSError] = None

    def _noted(self, act, *args):
        try:
            return act(*args)
        except OSError as e:
            if e.errno != errno.EINVAL:
                self.failed = e
            raise

    def readinto(self, buffer):
        return self._noted(super().readinto, buffer)

    def readall(self):
        return self._noted(super().readall)

    def seek(self, *where):
        return self._noted(super().seek, *where)


def extract_embedded_cover(audio_path: Path) -> Optional[bytes]:
    """Return raw bytes of an embedded front-cover image, or None.

    Format-agnostic via mutagen.File auto-detection. Supports:
      - FLAC PICTURE blocks       (type 3 preferred, else first)
      - MP3 ID3v2 APIC frames     (type 3 preferred, else first)
      - MP4 / M4A 'covr' atom     (first cover)

    None where the file has no tags, tags no reader takes, or no embedded
    picture; NotNow where the file itself could not be read. Picture type 3 is
    "Cover (front)" per the ID3v2/FLAC spec; we fall back to whatever picture
    exists when the encoder didn't tag a type, which is common in older rips.
    """
    try:
        raw = _File(str(audio_path))
    except OSError as e:
        raise NotNow(f"{audio_path}: {e}") from e
    with io.BufferedReader(raw) as f:
        try:
            # by its content alone, a FLAC behind an ID3v2 is an MP3 to mutagen
            audio = FLAC(f) if audio_path.suffix.lower() == ".fla" else MutagenFile(f)
        except Exception as e:
            logger.debug(f"audio read failed {audio_path}: {e}")
            audio = None
        if raw.failed is not None:
            raise NotNow(f"{audio_path}: {raw.failed}") from raw.failed
    return None if audio is None else _picture_in(audio)


def embedded_id(audio) -> Optional[str]:
    """The covers(id) of the picture embedded in the file mutagen read as
    `audio`, kept here or not; None for a file with none."""
    data = _picture_in(audio)
    return str(_cover_uuid(hashlib.blake2b(data, digest_size=32).digest())) if data else None


def _picture_in(audio) -> Optional[bytes]:
    # FLAC (and any format exposing .pictures: also Vorbis comments
    # in Ogg containers when mutagen surfaces them this way).
    pics = getattr(audio, "pictures", None)
    if pics:
        for pic in pics:
            if getattr(pic, "type", None) == 3:
                return bytes(pic.data)
        return bytes(pics[0].data)

    tags = getattr(audio, "tags", None)
    if tags is None:
        return None

    # ID3v2 APIC frames (MP3, also WAV/AIFF when ID3-tagged).
    apic_frames = []
    try:
        for key in tags.keys():
            if isinstance(key, str) and key.startswith("APIC"):
                apic_frames.append(tags[key])
    except Exception:
        pass
    if apic_frames:
        for frame in apic_frames:
            if getattr(frame, "type", None) == 3:
                return bytes(frame.data)
        return bytes(apic_frames[0].data)

    # MP4 / M4A 'covr' atom.
    try:
        covers = tags.get("covr")
        if covers:
            return bytes(covers[0])
    except Exception:
        pass

    return None


def open_cover(data: bytes) -> Optional[Image.Image]:
    """`data` decoded as a cover (COVER_FORMATS), or None. Its size is read
    from the header and judged before a pixel is decoded: past Pillow's own
    bound (MAX_IMAGE_PIXELS, ~89 MP — a booklet scanned for print is ~50)
    it is refused, never decoded. Whatever Pillow raises on a picture it
    cannot read — and a damaged one makes it raise near anything — the
    picture is no cover: this is the boundary where outside bytes become a
    cover or none."""
    try:
        img = Image.open(BytesIO(data), formats=COVER_FORMATS)
        if img.width * img.height > Image.MAX_IMAGE_PIXELS:
            logger.debug("cover of %dx%d refused undecoded", img.width, img.height)
            return None
        img.load()
    except Exception as e:
        logger.debug("cover refused undecodable: %s: %s", type(e).__name__, e)
        return None
    return img


def _phash(img: Image.Image) -> Optional[int]:
    try:
        return _phash_to_signed_int64(int(str(imagehash.phash(img)), 16))
    except Exception as e:
        logger.debug(f"phash failed: {e}")
        return None


# EXIF's orientation: how the camera says the picture is turned to be seen
_TURNS = {2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180, 4: Image.Transpose.FLIP_TOP_BOTTOM,
          5: Image.Transpose.TRANSPOSE, 6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
          8: Image.Transpose.ROTATE_90}


def _turn(img: Image.Image) -> Optional[int]:
    """The orientation to turn the picture by; None for one that stands as it
    is, or whose EXIF is damaged and says nothing."""
    try:
        turn = img.getexif().get(0x0112)
    except Exception as e:
        logger.debug("no orientation read: %s: %s", type(e).__name__, e)
        return None
    return turn if turn in _TURNS else None


def _encode_and_hash(data: bytes):
    """Decode source bytes → (webp_bytes, w, h, orig_w, orig_h, orig_format, phash).

    phash is computed from the original (resize-invariant anyway). What the
    file says of itself — the place, the camera — is not kept: the WebP holds
    the pixels alone. Returns None if the bytes are no cover open_cover takes.
    """
    img = open_cover(data)
    if img is None:
        return None

    orig_w, orig_h = img.size
    orig_format = (img.format or "").lower()
    turn = _turn(img)
    if turn is not None:
        # once it is small: a second copy of a picture of 89 MP is what a
        # small board has no memory for
        img.thumbnail((TARGET_MAX_DIM, TARGET_MAX_DIM), Image.LANCZOS)
        img = img.transpose(_TURNS[turn])
        if turn >= 5:
            orig_w, orig_h = orig_h, orig_w

    phash_int = _phash(img)

    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")

    if max(orig_w, orig_h) > TARGET_MAX_DIM:
        img.thumbnail((TARGET_MAX_DIM, TARGET_MAX_DIM), Image.LANCZOS)

    img.info = {}
    buf = BytesIO()
    img.save(buf, "WEBP", quality=WEBP_QUALITY, method=6)
    webp_bytes = buf.getvalue()
    webp_w, webp_h = img.size

    return webp_bytes, webp_w, webp_h, orig_w, orig_h, orig_format, phash_int


def ingest_cover(
    db: Session,
    data: bytes,
    source_type: str,
    source_path: str,
    source_mtime: Optional[float] = None,
) -> Optional[uuid.UUID]:
    """Hash, dedup, encode + insert cover. Returns cover UUID or None on failure."""
    content_hash = hashlib.blake2b(data, digest_size=32).digest()

    existing = db.execute(
        text("SELECT id FROM covers WHERE content_hash = :h"),
        {"h": content_hash},
    ).first()
    if existing:
        return existing[0]

    encoded = _encode_and_hash(data)
    if encoded is None:
        return None
    webp_bytes, w, h, orig_w, orig_h, orig_format, phash_int = encoded

    # A picture of the disk (`source_mtime`) that has other bytes is another
    # one, however alike: a larger scan of the same sleeve put in its place
    if phash_int is not None and source_mtime is None:
        # Byte-identical dedup does not survive a round trip through a CDN
        # that re-encodes on the fly: the same picture came back 194,650
        # bytes one minute and 196,274 the next — a fresh row every refetch,
        # orphaning the last (1,560 of them, 153 MB, in 2026-06). The
        # perceptual hash is identical across that re-encode, which is what
        # makes it the right key here.
        #
        # Scoped to the same source_path on purpose: this dedups REFETCHES of
        # one asset, and never merges two different images that happen to
        # hash alike — a real risk between album editions that differ only by
        # a sticker.
        same = db.execute(
            text("""SELECT id FROM covers
                     WHERE perceptual_hash = :ph AND source_path = :sp
                     LIMIT 1"""),
            {"ph": phash_int, "sp": source_path},
        ).first()
        if same:
            return same[0]

    cover_id = _cover_uuid(content_hash)
    mtime_dt = (
        datetime.fromtimestamp(source_mtime, tz=timezone.utc)
        if source_mtime is not None
        else None
    )

    db.execute(
        text(
            """
            INSERT INTO covers (
                id, content_hash, perceptual_hash,
                source_type, source_path, source_mtime,
                orig_width, orig_height, orig_format, orig_bytes,
                width, height, data, bytes
            ) VALUES (
                :id, :ch, :ph,
                :st, :sp, :smt,
                :ow, :oh, :of, :ob,
                :w, :h, :d, :b
            )
            ON CONFLICT (content_hash) DO NOTHING
            """
        ),
        {
            "id": cover_id,
            "ch": content_hash,
            "ph": phash_int,
            "st": source_type,
            "sp": source_path,
            "smt": mtime_dt,
            "ow": orig_w,
            "oh": orig_h,
            "of": orig_format or None,
            "ob": len(data),
            "w": w,
            "h": h,
            "d": webp_bytes,
            "b": len(webp_bytes),
        },
    )
    return cover_id


# What wears a cover: every column that refers to covers(id)
# (tests/test_artist_photo_db.py holds this to the schema), and the stored
# queue, whose rows show the picture they were queued with
_WORN_BY = (("media_files", "cover_id"), ("listening_sessions", "cover_id"), ("user_profile", "avatar_cover_id"),
            ("friends", "avatar_cover_id"), ("library_pictures", "cover_id"), ("artist_photos", "cover_id"))
UNWORN_SQL = " AND ".join([*(f"NOT EXISTS (SELECT 1 FROM {t} WHERE {c} = covers.id)" for t, c in _WORN_BY), """
           NOT EXISTS (SELECT 1 FROM user_settings us CROSS JOIN LATERAL jsonb_array_elements(
                           CASE WHEN jsonb_typeof(us.value -> 'items') = 'array' THEN us.value -> 'items' ELSE '[]' END) slot
                        WHERE us.key = 'player.queue' AND slot ->> 'cover_id' = covers.id::text)"""])


# The photos kept for an artist who is no more (merged, swept, gone with his
# files) or whose list no longer names them: nothing else refers to these
DROP_ORPHAN_PHOTOS_SQL = f"""
    DELETE FROM covers
     WHERE (starts_with(source_path, 'commons:') OR starts_with(source_path, 'artist-own:'))
       AND {UNWORN_SQL}"""


def let_go(db: Session, cover_ids) -> int:
    """These pictures, where nothing wears them any more: an artist's photo
    replaced, refused or gone from the folder it lay in; what a file wore that
    was tagged with another, whose folder's sleeve changed, or that left the
    library. In the transaction of the event that took them off, and those
    alone: a picture nobody wears may be one a look has just found. Returns how
    many."""
    ids = [str(c) for c in cover_ids if str(c) != str(SENTINEL_COVER_ID)]
    if not ids:
        return 0
    # Held first, asked in a statement of its own: a transaction that just put
    # one on is waited for, and seen
    db.execute(text("SELECT id FROM covers WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"), {"ids": ids})
    return db.execute(text(f"DELETE FROM covers WHERE id = ANY(CAST(:ids AS uuid[])) AND {UNWORN_SQL}"),
                      {"ids": ids}).rowcount


# Outside art, fetched by the node for whichever client shows it — the Web UI
# through /api/covers/caa and /api/covers/art (routers/covers.py), a DLNA
# renderer through its /art/ (playback/dlna_backend.py): a phantom album's
# Cover Art Archive front, a streamed track's provider art. Each source by
# the one URL shape the node hands out, matched whole, and the hosts its
# redirects may lead to (None: a redirect is no art). Nothing else is
# fetched, whoever asks: no open proxy. A provider plugin whose art lives
# elsewhere shows no cover until its host is added here.
#
# An artist's picture from Wikimedia Commons is no hotlink of anybody's: the
# node fetches it once for itself (commons.py).
_caa_prefix, _caa_suffix = CAA_FRONT_URL.split("{rg}")
ART_SOURCES = {
    # The URL the node mints for a phantom (caa.CAA_FRONT_URL). Cover Art
    # Archive is a redirector to its storage at the Internet Archive: a 307
    # to archive.org, a 302 to one of its data nodes.
    "caa": (re.compile(re.escape(_caa_prefix)
                       + r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                       + re.escape(_caa_suffix)),
            re.compile(r"coverartarchive\.org|(?:[a-z0-9-]+\.)*archive\.org")),
    # The demo channel's matched video (streaming/youtube.py builds the URL).
    "youtube": (re.compile(r"https://i\.ytimg\.com/vi/[A-Za-z0-9_-]{11}/hqdefault\.jpg"), None),
}
_ART_MAX_BYTES = 2 * 2**20      # one image; a provider's largest is ~0.3 MB
_ART_MAX_HOPS = 3               # CAA takes two
_ART_DEADLINE = 10.0            # seconds for the whole chain; CAA's takes about 2
_RASTER = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})


def art_source(url: str) -> Optional[str]:
    """The source whose URL shape this is, or None — not one the node fetches."""
    for name, (shape, _hops) in ART_SOURCES.items():
        if shape.fullmatch(url):
            return name
    return None


async def fetch_art(source: str, url: str, quiet: bool = False,
                    deadline: float = _ART_DEADLINE) -> Tuple[int, str, bytes]:
    """(status, mime, body) for a URL of `source`'s shape: 200 with the
    image; 404 for no art at that URL — the host's 404, a redirect off the
    source's hosts, an image over the size cap; 502 for anything else
    (unreachable, a 5xx, a body that is no raster image, no answer within
    `deadline` seconds for the whole chain) — never raises. Nothing of the
    client goes upstream: the node asks with no cookie, no referrer and its
    own address. `quiet` logs the upstream's failures at debug: the caller's
    breaker is open, its opening was the warning."""
    hops = ART_SOURCES[source][1]
    level = logging.DEBUG if quiet else logging.WARNING
    try:
        async with asyncio.timeout(deadline), httpx.AsyncClient(
                timeout=deadline, verify=tls_trust.context()) as client:
            for _ in range(_ART_MAX_HOPS + 1):
                async with client.stream("GET", url) as resp:
                    nxt = resp.next_request
                    if nxt is not None:
                        if hops is None or nxt.url.scheme != "https" or not hops.fullmatch(nxt.url.host):
                            logger.log(logging.DEBUG if hops is None else logging.WARNING,
                                       "%s redirects %s off its hosts, to %s", source, url, nxt.url)
                            return 404, "", b""
                        url = str(nxt.url)
                        continue
                    if resp.status_code in (404, 410):
                        return 404, "", b""
                    mime = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if resp.status_code != 200 or mime not in _RASTER:
                        logger.log(level, "%s answered %s %r for %s", source, resp.status_code, mime, url)
                        return 502, "", b""
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > _ART_MAX_BYTES:
                            logger.warning("%s cover over %d bytes: %s", source, _ART_MAX_BYTES, url)
                            return 404, "", b""
                    if not body:
                        logger.log(level, "%s answered an empty image for %s", source, url)
                        return 502, "", b""
                    return 200, mime, bytes(body)
    except TimeoutError:
        logger.log(level, "%s gave no cover within %.0f s for %s", source, deadline, url)
        return 502, "", b""
    except httpx.HTTPError as e:
        logger.log(level, "%s fetch failed for %s: %s %s", source, url, type(e).__name__, e)
        return 502, "", b""
    logger.warning("%s redirects more than %d times for %s", source, _ART_MAX_HOPS, url)
    return 404, "", b""


# ── a file's cover ───────────────────────────────────────────────────────────

class Standing(NamedTuple):
    """What a file wears now."""
    cover_id: Optional[str]     # None: to look for; the sentinel: neither its disk nor its album has one
    etag: Optional[str]         # its picture's
    copy: int                   # the album's copy it is of (album_variants)
    here: bool                  # it opens now (sql_queries.HERE)
    group: Optional[str]        # the release group whose front the archive may have


# Never a group the AI canon gave: a judgment nothing derives from
_GROUP = "al.musicbrainz_id IS NOT NULL AND al.mb_match_confidence IS DISTINCT FROM 'ai'"


def standing(media_file_id: int, gone: Sequence[str], looked: bool = False) -> Optional[Standing]:
    """What the file wears (sql_queries.shown_cover), None for no such file.
    `gone`: the folders this node knows unreachable (scanner.gone_prefixes).
    `looked`: its disk was asked and gave nothing, so what its album's other
    files wear stands in, kept or not."""
    row = db_query_one(f"""
        SELECT w.cover_id::text, left(encode(c.content_hash, 'hex'), 16) AS etag, mf.album_variant_id AS copy,
               {HERE} AS here, CASE WHEN {_GROUP} THEN al.musicbrainz_id::text END AS "group"
          FROM media_files mf
          JOIN album_variants av ON av.id = mf.album_variant_id
          JOIN albums al ON al.id = av.album_id
         CROSS JOIN LATERAL (SELECT {shown_cover(bare='%(looked)s')} AS cover_id) w
          LEFT JOIN covers c ON c.id = w.cover_id
         WHERE mf.id = %(id)s""", {"id": media_file_id, "gone": list(gone), "looked": looked})
    return Standing(**row) if row else None


# One look reads this many files at most, the one that was asked for first:
# the rest of a copy of thousands (somebody's loose tracks in one folder) is
# looked for as it is shown
LOOK_FILES_MAX = 200

# The copy the asked file is of, but for one a Rescan set aside: its files
# cannot be read now. The asked file also where a look that ended meanwhile
# found its cover
_TO_LOOK_FOR = text("""
    SELECT mf.id, mf.file_path, mf.stat_mtime_ns, mf.stat_ctime_ns, mf.file_size_bytes, mf.cover_id
      FROM media_files asked
      JOIN album_variants av ON av.id = asked.album_variant_id AND av.absent_since IS NULL
      JOIN media_files mf ON mf.album_variant_id = av.id AND (mf.cover_id IS NULL OR mf.id = asked.id)
     WHERE asked.id = :id
     ORDER BY mf.file_path <> asked.file_path, mf.file_path, mf.id LIMIT :n""")

# The scan's word on the folder's sleeves, as it stands: folder_pictures.saw
# writes it, and has the folder's files looked for again, under this same lock
_SLEEVES_KNOWN = text("""
    SELECT path, bytes, mtime_ns FROM library_pictures
     WHERE EXISTS (SELECT 1 FROM unnest(CAST(:folders AS text[])) f
                    WHERE starts_with(path, f) AND strpos(substr(path, length(f) + 1), '/') = 0)
     ORDER BY path""")
_NO_WALK_NOW = text("SELECT pg_try_advisory_xact_lock_shared(hashtext('sautium.library_pictures'))")

_KEEP = text("""
    WITH found AS (
        SELECT * FROM unnest(CAST(:ids AS int[]), CAST(:covers AS uuid[]), CAST(:mtimes AS bigint[]),
                             CAST(:ctimes AS bigint[]), CAST(:sizes AS bigint[])) AS f(id, cover_id, mtime, ctime, size)
    ), held AS MATERIALIZED (
        SELECT mf.id, f.cover_id FROM media_files mf JOIN found f USING (id) JOIN covers c ON c.id = f.cover_id
         WHERE mf.cover_id IS NULL
           AND (mf.stat_mtime_ns, mf.stat_ctime_ns, mf.file_size_bytes) IS NOT DISTINCT FROM (f.mtime, f.ctime, f.size)
         ORDER BY mf.id FOR NO KEY UPDATE OF mf SKIP LOCKED FOR KEY SHARE OF c SKIP LOCKED)
    UPDATE media_files mf SET cover_id = held.cover_id FROM held WHERE held.id = mf.id""")


def _folders(files) -> List[str]:
    return sorted({f.file_path.rpartition("/")[0] + "/" for f in files})


def _sleeves_known(db: Session, files) -> list:
    return [r for r in db.execute(_SLEEVES_KNOWN, {"folders": _folders(files)}).fetchall()
            if sleeve_rank(r.path.rpartition("/")[2])]


def _keep(db: Session, files, found: Dict[int, uuid.UUID], sleeves: list) -> None:
    """What the look found is each file's cover from now on — of a file that
    is still the one that was read, in a folder whose sleeves are still the
    ones the scan knew then: a scan that met another meanwhile has the file
    looked for again, and an answer read before it would stand in its way.
    Nobody is waited for (the scan's hand, a row being written): what is not
    kept now is looked for at the next showing."""
    if not db.execute(_NO_WALK_NOW).scalar() or _sleeves_known(db, files) != sleeves:
        return
    read = [f for f in files if f.id in found]
    db.execute(_KEEP, {"ids": [f.id for f in read], "covers": [str(found[f.id]) for f in read],
                       "mtimes": [f.stat_mtime_ns for f in read], "ctimes": [f.stat_ctime_ns for f in read],
                       "sizes": [f.file_size_bytes for f in read]})


class _Found(NamedTuple):
    """The best picture of those that could be read, and what could not be
    read of the better ones: with that, `cover` None is no "none"."""
    cover: Optional[uuid.UUID]
    unread: Optional[Exception]


def _missing(unread: Exception) -> bool:
    return isinstance(unread.__cause__ if isinstance(unread, NotNow) else unread, FileNotFoundError)


def look_on_disk(sessions: Callable[[], ContextManager[Session]],
                 media_file_id: int) -> Dict[int, Optional[uuid.UUID]]:
    """The covers of the copy the file is of, as its disk has them now: the
    sentinel for none, None where it cannot be read now. A file past
    LOOK_FILES_MAX is not in the answer; the one asked for always is. What is
    found is kept (_keep), but where a better source could not be read: the
    next best is shown this once, and the next showing looks again.
    `sessions`: each read and write is a transaction of its own — none is held
    while a disk is waited for."""
    with sessions() as db:
        files = db.execute(_TO_LOOK_FOR, {"id": media_file_id, "n": LOOK_FILES_MAX}).fetchall()
        known = _sleeves_known(db, files)
    pictures: Dict[bytes, Optional[uuid.UUID]] = {}      # by content: an album's tracks embed one picture
    sleeves: Dict[Path, _Found] = {}                     # by folder

    def ingested(data: bytes, source_type: str, source_path: str, mtime: float) -> Optional[uuid.UUID]:
        digest = hashlib.blake2b(data, digest_size=32).digest()
        if digest not in pictures:
            with sessions() as db:
                pictures[digest] = ingest_cover(db, data, source_type=source_type, source_path=source_path,
                                                source_mtime=mtime)
        return pictures[digest]

    def sleeve_of(folder: Path) -> _Found:
        unread = None
        try:
            names = sleeves_in(folder)
        except NotNow as e:
            return _Found(None, e)
        for sleeve in names:
            try:
                data, mtime = sleeve.read_bytes(), sleeve.stat().st_mtime
            except OSError as e:
                unread = e
                continue
            cover = ingested(data, "external", settings.translate_to_host_path(str(sleeve)), mtime)
            if cover is not None:
                return _Found(cover, unread)
        return _Found(None, unread)

    def cover_of(file_path: str) -> _Found:
        local = Path(settings.translate_to_local_path(file_path))
        unread = None
        try:
            data = extract_embedded_cover(local)
            mtime = local.stat().st_mtime if data else None
        except (NotNow, OSError) as e:
            data, unread = None, e
        if data:
            suffix = local.suffix.lower().lstrip(".") or "audio"
            cover = ingested(data, "embedded", f"{suffix}:{file_path}#0", mtime)
            if cover is not None:
                return _Found(cover, None)
        if local.parent not in sleeves:
            sleeves[local.parent] = sleeve_of(local.parent)
        sleeve = sleeves[local.parent]
        return _Found(sleeve.cover, unread or sleeve.unread)

    shown: Dict[int, Optional[uuid.UUID]] = {f.id: None for f in files} or {media_file_id: None}
    keep: Dict[int, uuid.UUID] = {}
    by_path: Dict[str, _Found] = {}         # an image's slices are one file
    for f in files:
        if f.cover_id is not None:
            return {f.id: f.cover_id}
        if f.file_path not in by_path:
            by_path[f.file_path] = cover_of(f.file_path)
        cover, unread = by_path[f.file_path]
        if unread is None:
            shown[f.id] = keep[f.id] = cover or SENTINEL_COVER_ID
            continue
        logger.debug("no cover kept for %s: %s", f.file_path, unread)
        shown[f.id] = cover
        if cover is None and not _missing(unread):
            break               # a disk that fails or stalls would do so for each of them
    if keep:
        with sessions() as db:
            _keep(db, files, keep, known)
    return shown


_KEEP_FRONT = text(f"""
    WITH held AS MATERIALIZED (
        SELECT mf.id FROM media_files mf
          JOIN album_variants av ON av.id = mf.album_variant_id
          JOIN albums al ON al.id = av.album_id
         WHERE al.musicbrainz_id = CAST(:group AS uuid) AND {_GROUP}
           AND mf.cover_id = CAST(:none AS uuid)
         ORDER BY mf.id FOR NO KEY UPDATE OF mf SKIP LOCKED)
    UPDATE media_files mf SET cover_id = CAST(:cover AS uuid) FROM held WHERE held.id = mf.id""")


def keep_front(db: Session, group: str, image: Optional[bytes] = None) -> Optional[uuid.UUID]:
    """The Cover Art Archive's front of a release group is worn by every file
    of its albums whose disk has none. Without `image` the front this node has
    from before. None: it has none, or the image is no cover."""
    source = f"caa:{group}"
    if image is None:
        cover_id = db.execute(text("SELECT id FROM covers WHERE source_path = :s LIMIT 1"), {"s": source}).scalar()
    else:
        cover_id = ingest_cover(db, image, source_type="external", source_path=source)
    if cover_id is not None:
        db.execute(_KEEP_FRONT, {"group": group, "none": str(SENTINEL_COVER_ID), "cover": str(cover_id)})
    return cover_id
