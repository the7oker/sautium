"""
Media byte routes for the browser output (<audio> src).

Same HTTPS origin as the app — no mixed content, no extra listening port.
Authenticated by short-lived query-param signatures (media_urls) because
audio elements can't set the HMAC headers; the auth_hmac middleware
whitelists the prefix for that reason. Range is fully supported — seek
and Safari's probing both depend on it.
"""

import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse

import media_urls
import serving
from config import settings
from db_pool import db_query_one
from streaming import transcode
from streaming.local import source_is_lossless
from streaming.proxy import MIME_BY_FORMAT, UNSATISFIABLE, parse_byte_range, shown

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/player/media", tags=["media"])

_CHUNK = 262144
# What no browser plays, or Safari alone (AIFF, and ALAC in an m4a): a tab is
# given it as a FLAC of the whole file, the way a DLNA renderer that lacks a
# format is (B-594). Until 2026-12-24 it got the file itself, and silence.
_NO_BROWSER_PLAYS = frozenset({"APE", "WV", "TTA", "DSF", "DFF", "AIFF"})


def _plays_in_a_tab(file_format: str, path: str) -> bool:
    if file_format == "M4A":
        return not source_is_lossless(path)
    return file_format not in _NO_BROWSER_PLAYS


def _unsatisfiable(total: int) -> Response:
    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})


def _range_headers(start: int, end: int, total: int, mime: str) -> dict:
    return {
        "Content-Type": mime,
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Content-Range": f"bytes {start}-{end}/{total}",
    }


def _serve_disk(path: str, mime: str, request: Request, library: bool = False):
    """Range-stream a file on disk (owned original, or a cached Opus
    transcode). `library`: the file is the library's own original — the only
    kind that speaks for its folder (a cache file says nothing about one,
    nor does a row of a folder the library has left), and only when that
    changes what the notices show, never once per range request."""
    from scanner import check_folder, folder_of, folder_seen
    folder = folder_of(path) if library else None
    try:
        total = os.path.getsize(path)
    except OSError:
        # A missing file is the moment a dropped mount becomes visible: its
        # folder is looked at — not waited for — and the 404 goes out at once.
        if folder is not None:
            check_folder(folder)
        raise HTTPException(status_code=404, detail="file missing on disk")
    if folder is not None:
        folder_seen(folder, False)
    span = parse_byte_range(request.headers.get("range"), total)
    if span is UNSATISFIABLE:
        return _unsatisfiable(total)
    start, end = span if span else (0, total - 1)

    def reader():
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    if span:
        return StreamingResponse(reader(), status_code=206,
                                 headers=_range_headers(start, end, total, mime))
    return StreamingResponse(reader(), status_code=200, headers={
        "Content-Type": mime,
        "Accept-Ranges": "bytes",
        "Content-Length": str(total),
    })


@router.get("/file/{media_file_id}")
def media_file(media_file_id: int, request: Request,
               exp: Optional[str] = None, sig: Optional[str] = None,
               q: Optional[str] = None):
    """Owned file bytes for the browser <audio> element. `q` (Opus tier)
    serves a cached transcode instead of the lossless original; a format no
    browser plays is served as a cached FLAC of the whole file."""
    if not media_urls.verify("file", str(media_file_id), exp, sig):
        raise HTTPException(status_code=401, detail="invalid or expired media signature")

    row = db_query_one(
        """
        SELECT mf.file_path, mf.file_format,
               mf.cue_start_seconds, mf.cue_end_seconds, mf.track_number,
               t.title, a.name AS artist, al.title AS album
        FROM media_files mf
        JOIN tracks t ON t.id = mf.track_id
        JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
        JOIN artists a ON a.id = ta.artist_id
        LEFT JOIN album_variants av ON av.id = mf.album_variant_id
        LEFT JOIN albums al ON al.id = av.album_id
        WHERE mf.id = %(id)s
        """,
        {"id": media_file_id})
    if not row:
        raise HTTPException(status_code=404, detail="media file not found")
    path = settings.translate_to_local_path(row["file_path"])
    file_format = (row["file_format"] or "").upper()
    mime = MIME_BY_FORMAT.get(file_format, "application/octet-stream")

    if row["cue_start_seconds"] is not None:
        # CUE slice: the cached FLAC cut IS the resource (the raw image would
        # play the whole disc); the Opus branch below then chains off it.
        try:
            path = transcode.flac_slice_path_for_file(
                path, row["cue_start_seconds"], row["cue_end_seconds"],
                {"title": row["title"], "artist": row["artist"],
                 "album": row["album"], "track": row["track_number"]})
        except Exception as e:
            logger.error("flac slice failed for %s: %s", media_file_id, e)
            raise HTTPException(status_code=500, detail="slice transcode failed")
        mime = transcode.FLAC_MIME

    if transcode.wants_opus(q):
        try:
            opus = transcode.opus_path_for_file(path, q)
        except Exception as e:
            logger.warning("opus transcode failed for %s — serving lossless: %s",
                           media_file_id, e)
            opus = None
        if opus:
            return _serve_disk(opus, transcode.MIME, request)

    # A file gone from the disk is _serve_disk's to say, with its folder
    if row["cue_start_seconds"] is None and os.path.isfile(path) and not _plays_in_a_tab(file_format, path):
        try:
            flac = transcode.flac_path_for_file(path)
        except Exception as e:
            logger.error("flac of %s %s failed: %s", file_format, media_file_id, e)
            raise HTTPException(status_code=500, detail="transcode failed")
        return _serve_disk(flac, transcode.FLAC_MIME, request)

    # the original itself, unless a CUE slice's cached cut stands in for it
    return _serve_disk(path, mime, request, library=row["cue_start_seconds"] is None)


@router.get("/queued/{track_id}")
async def media_queued(track_id: str, request: Request,
                       exp: Optional[str] = None, sig: Optional[str] = None):
    """The queued track `track_id`, whose stream was still to come as the tab
    was given this address (playback.browser_backend): the request waits, by
    the lane's word, and is sent on to what the slot plays once it is there —
    404 where nothing comes. The element that asked is all that need be alive
    of the tab: a phone in a pocket hears no channel. It waits as long as the
    stream does, on no thread, until its client leaves or the server stops."""
    if not media_urls.verify("queued", track_id, exp, sig):
        raise HTTPException(status_code=401, detail="invalid or expired media signature")
    from playback.manager import manager
    backend = manager.active
    if backend is None or backend.id != "browser":
        raise HTTPException(status_code=409, detail="browser output is not active")
    url = await serving.while_asked(request, backend.stream_of(track_id))
    if url is None:
        raise HTTPException(status_code=404, detail="no stream came for this track")
    return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})


@router.get("/preview/{token}")
def media_preview(token: str, request: Request,
                  exp: Optional[str] = None, sig: Optional[str] = None,
                  q: Optional[str] = None):
    """Phantom-stream bytes re-served through the HTTPS origin — the browser
    can't fetch the plain-http LAN proxy from an https page (mixed content).
    Serves the proxy's in-memory buffer; a budget-evicted one transparently
    refetches first (priority — this is the playhead asking). `q` transcodes
    to Opus first."""
    if not media_urls.verify("preview", token, exp, sig):
        raise HTTPException(status_code=401, detail="invalid or expired media signature")

    from streaming import service as streaming_service
    proxy = streaming_service.get_proxy()
    if proxy is None:
        raise HTTPException(status_code=404, detail="preview buffer not available")
    try:
        e = proxy.wait_ready(token, front=True)
    except (KeyError, TimeoutError):
        e = None
    if e is None or e.audio is None:
        raise HTTPException(status_code=404, detail="preview buffer not available")

    if transcode.wants_opus(q):
        try:
            opus = transcode.opus_path_for_bytes(token, e.audio.data, q)
        except Exception as exc:
            logger.warning("opus transcode failed for preview %s — lossless: %s",
                           shown(token), exc)
            opus = None
        if opus:
            return _serve_disk(opus, transcode.MIME, request)

    data, mime = e.audio.data, e.audio.mime
    total = len(data)

    span = parse_byte_range(request.headers.get("range"), total)
    if span is UNSATISFIABLE:
        return _unsatisfiable(total)
    if span:
        start, end = span
        return Response(data[start:end + 1], status_code=206,
                        headers=_range_headers(start, end, total, mime))
    return Response(data, status_code=200, headers={
        "Content-Type": mime,
        "Accept-Ranges": "bytes",
        "Content-Length": str(total),
    })
