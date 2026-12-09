"""
Cover art ingestion (lazy on-demand).

Resolution order for a single media_file:
  1. embedded FLAC PICTURE type 3 (front cover) — preferred source
  2. external file in album directory (priority: cover > folder > front > ...)
  3. Last.fm cover URL (size=mega) for the album

Each source is hashed (BLAKE2b-256) for dedup, resized to 1024px WebP q=85 and
stored as a blob. Perceptual hash (imagehash.phash) is computed for future
near-duplicate detection (different encodings / re-rips of same art).

When a folder is being resolved and yields a cover, all media_files in that
folder get the same cover_id assigned in one pass — visiting one track of an
album warms covers for the whole album.

When all sources fail, every media_file in the folder is pinned to
SENTINEL_COVER_ID — a singleton row in `covers` whose UUID is
`00000000-0000-0000-0000-000000000000`. The HTTP endpoint sees the sentinel
and returns a 404 with a short Cache-Control, blocking further extraction
attempts but allowing manual retry after a re-scan / metadata fix.

Public entry points:
  resolve_cover_for_media_file(db, media_file_id) -> Optional[UUID]
  resolve_cover_for_folder(db, media_file_id) -> Optional[UUID]
  process_pending(db, media_file_id) -> Optional[UUID]   # + marks row processed
  art_source(url) / fetch_art(source, url)   # outside art, by ART_SOURCES only
"""

import asyncio
import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple

import httpx
import imagehash
from mutagen import File as MutagenFile
from PIL import EpsImagePlugin, Image
from sqlalchemy import text
from sqlalchemy.orm import Session

import api_cooldown
from caa import CAA_FRONT_URL
from config import settings
from desktop import tls_trust
from uuid_utils import NAMESPACE


SENTINEL_COVER_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

logger = logging.getLogger(__name__)

# Artist-photo rate-limit cooldown now lives in the persistent, cross-source
# `api_cooldown` module (source 'deezer') — armed here in resolve_artist_photo,
# honored by the endpoint in routers/covers.py, and it survives restarts.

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


def find_external_cover(album_dir: Path) -> Optional[Path]:
    """Return best-ranked cover file in the directory, or None.

    Name rank dominates extension rank: a `front.png` beats `cover.jpg` only if
    `cover` is absent. TIFF/PNG beats JPEG at equal name rank.
    """
    best: Optional[Path] = None
    best_score = -1
    try:
        entries = list(album_dir.iterdir())
    except (PermissionError, OSError, FileNotFoundError) as e:
        logger.debug(f"find_external_cover({album_dir}): {e}")
        return None

    for entry in entries:
        if not entry.is_file():
            continue
        ext = entry.suffix.lower()
        ext_rank = _EXT_PRIORITY.get(ext)
        if ext_rank is None:
            continue
        stem = entry.stem.lower()
        for name_idx, name in enumerate(_NAME_PRIORITY):
            if stem == name or stem.startswith(name):
                name_rank = len(_NAME_PRIORITY) - name_idx
                score = name_rank * 10 + ext_rank
                if score > best_score:
                    best_score = score
                    best = entry
                break
    return best


def extract_embedded_cover(audio_path: Path) -> Optional[bytes]:
    """Return raw bytes of an embedded front-cover image, or None.

    Format-agnostic via mutagen.File auto-detection. Supports:
      - FLAC PICTURE blocks       (type 3 preferred, else first)
      - MP3 ID3v2 APIC frames     (type 3 preferred, else first)
      - MP4 / M4A 'covr' atom     (first cover)

    Returns None when the file is unreadable, has no tags, or stores
    no embedded picture. Picture type 3 is "Cover (front)" per the
    ID3v2/FLAC spec; we fall back to whatever picture exists when the
    encoder didn't tag a type, which is common in older rips.
    """
    try:
        audio = MutagenFile(str(audio_path))
    except Exception as e:
        logger.debug(f"audio read failed {audio_path}: {e}")
        return None
    if audio is None:
        return None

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


def _encode_and_hash(data: bytes):
    """Decode source bytes → (webp_bytes, w, h, orig_w, orig_h, orig_format, phash).

    phash is computed from the original (resize-invariant anyway).
    Returns None if the bytes are no cover open_cover takes.
    """
    img = open_cover(data)
    if img is None:
        return None

    orig_w, orig_h = img.size
    orig_format = (img.format or "").lower()

    phash_int: Optional[int] = None
    try:
        phash_int = _phash_to_signed_int64(int(str(imagehash.phash(img)), 16))
    except Exception as e:
        logger.debug(f"phash failed: {e}")

    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")

    if max(orig_w, orig_h) > TARGET_MAX_DIM:
        img.thumbnail((TARGET_MAX_DIM, TARGET_MAX_DIM), Image.LANCZOS)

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

    if phash_int is not None:
        # Byte-identical dedup does not survive a round trip through a CDN:
        # Deezer re-encodes on the fly, so the SAME artist photo came back
        # 194,650 bytes one minute and 196,274 the next — a fresh row every
        # refetch, orphaning the last (1,560 of them, 153 MB, after a single
        # pass over the library). The perceptual hash is identical across
        # that re-encode, which is what makes it the right key here.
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


def resolve_cover_for_media_file(db: Session, media_file_id: int) -> Optional[uuid.UUID]:
    """Locate the cover for one media_file and ingest it. Returns cover_id or None."""
    row = db.execute(
        text("SELECT file_path FROM media_files WHERE id = :id"),
        {"id": media_file_id},
    ).first()
    if not row:
        return None
    db_path = row[0]
    local_path = Path(settings.translate_to_local_path(db_path))

    if not local_path.exists():
        logger.debug(f"media_file {media_file_id}: path missing {local_path}")
        return None

    # 1. Embedded front cover — format-agnostic (FLAC PICTURE, ID3v2
    #    APIC, MP4 'covr'). extract_embedded_cover returns None on
    #    formats without embedded art so we silently fall through.
    data = extract_embedded_cover(local_path)
    if data:
        suffix = local_path.suffix.lower().lstrip('.') or 'audio'
        return ingest_cover(
            db,
            data,
            source_type="embedded",
            source_path=f"{suffix}:{db_path}#0",
            source_mtime=local_path.stat().st_mtime,
        )

    # 2. External file in the album directory
    ext = find_external_cover(local_path.parent)
    if ext is None:
        return None
    try:
        data = ext.read_bytes()
    except (OSError, PermissionError) as e:
        logger.debug(f"read external cover failed {ext}: {e}")
        return None
    return ingest_cover(
        db,
        data,
        source_type="external",
        source_path=settings.translate_to_host_path(str(ext)),
        source_mtime=ext.stat().st_mtime,
    )


def process_pending(db: Session, media_file_id: int) -> Optional[uuid.UUID]:
    """Resolve cover for one pending media_file and mark it processed.

    Caller is responsible for the outer transaction (commit/rollback).
    """
    cover_id = resolve_cover_for_media_file(db, media_file_id)
    db.execute(
        text(
            """
            UPDATE media_files
            SET cover_id = :cid, cover_processed_at = now()
            WHERE id = :mid
            """
        ),
        {"cid": cover_id, "mid": media_file_id},
    )
    return cover_id


# -- Lazy on-demand resolution -----------------------------------------------

def _split_folder(file_path: str) -> tuple[str, str]:
    """Split a path into (parent_with_separator, basename), separator-agnostic.

    `os.path.dirname` is platform-bound: it can't parse Windows paths on a
    Linux container. We rfind both separators ourselves so a Windows-style
    file_path (`E:\\Music\\Album\\track.flac`) parses correctly inside the
    Linux backend. Returns the folder prefix WITH trailing separator.
    """
    idx = max(file_path.rfind('/'), file_path.rfind('\\'))
    if idx < 0:
        return ('', file_path)
    return (file_path[:idx + 1], file_path[idx + 1:])


def _siblings_in_folder(db: Session, file_path: str) -> list[tuple[int, str]]:
    """All media_files whose file_path is a direct child of the same folder."""
    folder_prefix, _ = _split_folder(file_path)
    if not folder_prefix:
        return []
    rows = db.execute(
        text("SELECT id, file_path FROM media_files WHERE file_path LIKE :p"),
        {"p": folder_prefix + "%"},
    ).all()
    out: list[tuple[int, str]] = []
    for mid, fp in rows:
        rest = fp[len(folder_prefix):]
        if '/' in rest or '\\' in rest:
            continue  # nested subfolder, not a direct sibling
        out.append((mid, fp))
    return out


def ingest_cover_from_url(
    db: Session,
    url: str,
    source_path: str = "",
) -> Optional[uuid.UUID]:
    """Fetch image bytes from URL and ingest. Returns cover_id or None."""
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          verify=tls_trust.context()) as client:
            resp = client.get(url)
            if resp.status_code == 404:
                # no art there (a quarter of the Cover Art Archive's release
                # groups): an answer, not a failure
                logger.debug(f"no cover at {url}")
                return None
            resp.raise_for_status()
            data = resp.content
    except Exception as e:
        logger.warning(f"cover URL fetch failed {url}: {e}")
        return None
    if not data:
        return None
    return ingest_cover(
        db,
        data,
        source_type="external",
        source_path=source_path or url,
        source_mtime=None,
    )


# Outside art, fetched by the node for whichever client shows it — the Web UI
# through /api/covers/caa and /api/covers/art (routers/covers.py), a DLNA
# renderer through its /art/ (playback/dlna_backend.py): a phantom album's
# Cover Art Archive front, a streamed track's provider art. Each source by
# the one URL shape the node hands out, matched whole, and the hosts its
# redirects may lead to (None: a redirect is no art — Deezer's leads to its
# own blank placeholder). Nothing else is fetched, whoever asks: no open
# proxy. A provider plugin whose art lives elsewhere shows no cover until its
# host is added here.
_caa_prefix, _caa_suffix = CAA_FRONT_URL.split("{rg}")
ART_SOURCES = {
    # The URL the node mints for a phantom (caa.CAA_FRONT_URL). Cover Art
    # Archive is a redirector to its storage at the Internet Archive: a 307
    # to archive.org, a 302 to one of its data nodes.
    "caa": (re.compile(re.escape(_caa_prefix)
                       + r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                       + re.escape(_caa_suffix)),
            re.compile(r"coverartarchive\.org|(?:[a-z0-9-]+\.)*archive\.org")),
    # Deezer's catalog art (cover_xl / cover_big off its public API), for the
    # core resolve and the bring-your-own lossless provider alike; the CDN's
    # older name is in phantoms minted before 2026-06-12.
    "deezer": (re.compile(r"https://(?:cdn-images|e-cdns-images)\.dzcdn\.net/images/cover/[0-9a-f]{32}/"
                          r"[0-9]{2,4}x[0-9]{2,4}-[0-9]{6}-[0-9]{1,3}-[0-9]-[0-9]\.jpg"), None),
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


def resolve_artist_photo(db: Session, artist_id: str) -> Optional[uuid.UUID]:
    """Resolve and cache an artist photo, returning the cover_id.

    Fast path is owned by the endpoint (it checks artists.photo_cover_id
    first). This runs only when no photo has been resolved yet. Resolves
    via Deezer's JSON API (the Last.fm HTML scrape that used to back this
    up was retired — it was the sole cause of the 406 IP-bans, and Deezer
    covers every artist it did); downloads the image and ingests it
    through the covers pipeline (BLAKE2 dedup + WebP encode + max-1024
    resize, AR preserved).

    Three outcomes:
      - photo found  → cache the cover_id.
      - Deezer definitively reports "no photo" → pin SENTINEL_COVER_ID
        so we don't re-fetch on every page load.
      - the fetch errored (rate-limit, timeout, 5xx) → leave
        photo_cover_id NULL and return None so a later request retries.
        Rate-limit errors additionally arm the global cooldown. Without
        this distinction one bad moment would permanently mark a real
        artist as photo-less.

    The endpoint serializes calls to this function behind a global
    throttle — see `routers/covers.py`. Do not call it in a tight loop.
    """
    from photo_fetch import TransientFetchError, RateLimitError
    from deezer_photos import fetch_deezer_photo_url

    row = db.execute(
        text("SELECT id, name, photo_cover_id FROM artists WHERE id = :id"),
        {"id": artist_id},
    ).first()
    if not row:
        return None

    a_id, name, existing = row[0], row[1], row[2]
    if existing is not None:
        return existing

    # Albums WE credit to this artist — the evidence that tells apart
    # same-named artists on Deezer. Collapsed to the RELEASE GROUP first
    # (`musicbrainz_id` is the RG id here): our rows are editions, and seven
    # of them are one record — "Blade Runner (Esper Edition MK2)", "(Trilogy,
    # 25th Anniversary)", "(Deck Art-765 Limited Edition)"... Sending those
    # spends the whole budget on one album under names no catalogue carries;
    # the group's shortest title is the canonical one Deezer also uses. MB-
    # backed groups rank first, then by how much of the artist's work they
    # are, so a compilation they appear on once never outranks their own.
    #
    # Sending MANY costs nothing: the candidate's catalogue is fetched once
    # and every title is checked against it, so the request count is the same
    # for one title or forty — while a narrow context can miss entirely when
    # an artist's biggest records are obscure. Measured on Vangelis, whose
    # top six are French and Italian soundtracks: the right candidate goes
    # 2 -> 3 -> 9 -> 15 matches at 6/12/25/40 titles, and both impostors stay
    # at zero throughout. Wider evidence, same cost, no extra noise.
    #
    # An owned album is his evidence through its copy's files (an album no
    # tracklist row names), a phantom through MusicBrainz's tracklist. A
    # composer's albums are his evidence too (track_credits): an artist who
    # only composes here has no performing credit, and Deezer files a
    # recording of his work under him.
    album_titles = [r[0] for r in db.execute(text("""
        SELECT (array_agg(al.title ORDER BY length(al.title), al.title))[1] AS title
        FROM albums al
        JOIN (SELECT att.album_id, att.track_id FROM album_tracks att
                JOIN track_artists ta ON ta.track_id = att.track_id AND ta.artist_id = :id
              UNION
              SELECT att.album_id, att.track_id FROM album_tracks att
                JOIN track_credits tc ON tc.track_id = att.track_id AND tc.artist_id = :id
              UNION
              SELECT av.album_id, f.track_id FROM track_artists ta
                JOIN owned_files f ON f.track_id = ta.track_id
                JOIN album_variants av ON av.id = f.album_variant_id
               WHERE ta.artist_id = :id
              UNION
              SELECT av.album_id, f.track_id FROM track_credits tc
                JOIN owned_files f ON f.track_id = tc.track_id
                JOIN album_variants av ON av.id = f.album_variant_id
               WHERE tc.artist_id = :id) att ON att.album_id = al.id
        GROUP BY COALESCE(al.musicbrainz_id::text, al.id::text)
        ORDER BY bool_or(al.musicbrainz_id IS NOT NULL) DESC, count(*) DESC
        LIMIT 40
    """), {"id": artist_id}).fetchall()]

    photo_url: Optional[str] = None
    any_source_errored = False
    try:
        photo_url = fetch_deezer_photo_url(name, album_titles)
        api_cooldown.clear('deezer')   # a clean response clears any prior cooldown
    except RateLimitError as e:
        logger.warning(f"artist photo rate-limited via Deezer for {name!r}: {e}")
        api_cooldown.arm('deezer', str(e))
        any_source_errored = True
    except TransientFetchError as e:
        logger.warning(f"artist photo transient via Deezer for {name!r}: {e}")
        any_source_errored = True

    cover_id: Optional[uuid.UUID] = None
    if photo_url:
        cover_id = ingest_cover_from_url(db, photo_url, source_path=f"artist-photo:{name}")

    if cover_id is not None:
        final = cover_id
    elif any_source_errored:
        # Don't pin SENTINEL on a transient/rate-limit error — leave NULL
        # so a later request retries once the cooldown clears.
        return None
    else:
        final = SENTINEL_COVER_ID

    db.execute(
        text("UPDATE artists SET photo_cover_id = :c WHERE id = :a"),
        {"c": final, "a": a_id},
    )
    return final


def _lookup_album_artist(db: Session, media_file_id: int) -> Optional[tuple[str, str]]:
    """Return (artist_name, album_title) for a media_file, or None."""
    row = db.execute(
        text("""
            SELECT a.name, al.title
            FROM media_files mf
            JOIN tracks t ON t.id = mf.track_id
            JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
            JOIN artists a ON a.id = ta.artist_id
            JOIN album_variants av ON av.id = mf.album_variant_id
            JOIN albums al ON al.id = av.album_id
            WHERE mf.id = :id
            LIMIT 1
        """),
        {"id": media_file_id},
    ).first()
    if not row:
        return None
    return (row[0], row[1])


def resolve_cover_for_folder(db: Session, media_file_id: int) -> Optional[uuid.UUID]:
    """Resolve cover for a media_file's whole folder.

    Strategy:
      1. For every media_file in the same directory: run the standard
         per-file resolution (embedded → external) and persist cover_id.
      2. For files still without a cover, fall back to Last.fm
         (album.getInfo image at size=mega). One Last.fm call covers the
         whole folder — same album, same image.
      3. For files that still have nothing, pin SENTINEL_COVER_ID so we
         never re-scan them. The /api/covers endpoint maps the sentinel
         to a 404 with short Cache-Control so a manual rescan can clear
         the marker.

    Returns the resolved cover_id for the requested media_file (may be
    SENTINEL_COVER_ID).
    """
    src_row = db.execute(
        text("SELECT mf.file_path, av.absent_since FROM media_files mf "
             "JOIN album_variants av ON av.id = mf.album_variant_id WHERE mf.id = :id"),
        {"id": media_file_id},
    ).first()
    if not src_row:
        return None
    if src_row[1] is not None:
        # A copy that is away (a Rescan found none of its files): its files
        # cannot be read now, and an answer pinned now — Last.fm's image, the
        # sentinel — would outlive its return. Nothing is written; the
        # endpoint serves the deferred 404 until the copy is back.
        return None

    siblings = _siblings_in_folder(db, src_row[0]) or [(media_file_id, src_row[0])]
    # A folder two copies share (a box set, a loose mix): the files of a copy
    # that is away are left as they are, for the same reason.
    away = set(db.execute(
        text("SELECT mf.id FROM media_files mf JOIN album_variants av "
             "ON av.id = mf.album_variant_id "
             "WHERE mf.id = ANY(:ids) AND av.absent_since IS NOT NULL"),
        {"ids": [mid for mid, _fp in siblings]}).scalars())
    siblings = [(mid, fp) for mid, fp in siblings if mid not in away]

    requested_cover: Optional[uuid.UUID] = None
    still_unresolved: list[int] = []

    for mid, _fp in siblings:
        cid = resolve_cover_for_media_file(db, mid)
        if cid is not None:
            db.execute(
                text("UPDATE media_files SET cover_id = :c WHERE id = :m"),
                {"c": cid, "m": mid},
            )
            if mid == media_file_id:
                requested_cover = cid
        else:
            still_unresolved.append(mid)

    # Fallback, one fetch shared by the siblings: the Cover Art Archive's
    # front of the album's release group, where the canon bound one (open
    # and free), and only then Last.fm's album image — the last resort,
    # within the covers' share of the node's monthly budget (LASTFM-LAZY-1).
    if still_unresolved:
        meta = _lookup_album_artist(db, media_file_id)
        outside_cover_id: Optional[uuid.UUID] = None
        url: Optional[str] = None
        transient = False
        rg = db.execute(
            text("SELECT al.musicbrainz_id::text FROM media_files mf "
                 "JOIN album_variants av ON av.id = mf.album_variant_id "
                 "JOIN albums al ON al.id = av.album_id WHERE mf.id = :id"),
            {"id": media_file_id}).scalar()
        if rg:
            outside_cover_id = ingest_cover_from_url(
                db, CAA_FRONT_URL.format(rg=rg), source_path=f"caa:{rg}")
        if outside_cover_id is None and meta and settings.lastfm_api_key:
            from lastfm import COVER, LastFmService, budget_left
            if api_cooldown.cooling_down('lastfm'):
                # Last.fm is rate-limiting us — treat as transient so the folder
                # retries after the cooldown clears instead of pinning SENTINEL.
                transient = True
            elif budget_left(COVER) < 1:
                # The covers' own share of the month's budget is spent: the
                # placeholder stays, unresolved till the 1st, with no words
                transient = True
            else:
                from photo_fetch import TransientFetchError
                try:
                    url = LastFmService(COVER).get_album_cover_url(meta[0], meta[1])
                except TransientFetchError as e:
                    logger.warning(f"Last.fm album cover transient for {meta[0]} - {meta[1]}: {e}")
                    url = None
                    transient = True
            if url:
                outside_cover_id = ingest_cover_from_url(
                    db, url, source_path=f"lastfm:{meta[0]}/{meta[1]}",
                )

        if outside_cover_id is not None:
            for mid in still_unresolved:
                db.execute(
                    text("UPDATE media_files SET cover_id = :c WHERE id = :m"),
                    {"c": outside_cover_id, "m": mid},
                )
                if mid == media_file_id:
                    requested_cover = outside_cover_id
        elif transient:
            # Transient Last.fm failure — leave cover_id NULL so a later
            # request retries, instead of pinning SENTINEL permanently.
            # requested_cover stays None → endpoint serves a deferred 404.
            pass
        else:
            for mid in still_unresolved:
                db.execute(
                    text("UPDATE media_files SET cover_id = :c WHERE id = :m"),
                    {"c": SENTINEL_COVER_ID, "m": mid},
                )
                if mid == media_file_id:
                    requested_cover = SENTINEL_COVER_ID

    return requested_cover
