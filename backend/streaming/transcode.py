"""On-the-fly Opus transcoding for the bandwidth-saving output tiers.

Remote listening (browser / DLNA over a tunnel) can trade lossless bytes for
Opus — HQPlayer and the local engine always stay lossless (they never pass a
quality param, so they never reach here). The quality choice is a GLOBAL
setting; it is snapshotted into each track's media URL (`?q=opus_192`) at
dispatch time so a mid-session change applies from the NEXT track while the
current one plays out — and so every Range request for one track references
the same fixed format (a format that flipped mid-download would produce
unstitchable chunks).

Transcode is to a cached Ogg/Opus FILE on disk, not a live stream: byte-range
seek then just works (a real file with a known length), at the cost of a few
seconds' encode on the first request for a track — which the browser's blob
prefetch warms ahead for everything but the very first track. The cache is
LRU-bounded; Opus tracks are small (~3-6 MB), so a modest budget holds a long
queue.

The same cache also holds lossless FLAC cuts of CUE image slices
(`flac_slice_path_for_file`) — the slice's file-shaped identity for every
HTTP consumer (HQPlayer, DLNA, browser). The Opus tiers chain off the cut
(cut first, then Opus-of-cut), so slicing has exactly one implementation.
And whole files in FLAC (`flac_path_for_file`), for a DLNA renderer whose
sink list lacks their own format. FLAC is ~10× Opus size, hence the budget.
"""

import hashlib
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Quality tiers. `lossless` (or any unknown/absent value) means "don't
# transcode" — the raw file/buffer is served. libopus (not the native `opus`
# encoder) is the high-quality one; VBR is Opus's sweet spot.
OPUS_BITRATES = {"opus_192": 192, "opus_96": 96}
MIME = "audio/ogg"
FLAC_MIME = "audio/flac"
# The lossless tier a renderer gets a whole file in when its sink list lacks
# the file's own format (playback.dlna_backend); never a quality setting.
FLAC_TIER = "flac"

_CACHE_DIR = Path(__file__).parent.parent / "data" / "transcode_cache"
_BUDGET_BYTES = 1024 * 1024 * 1024       # Opus tracks, FLAC cuts and whole FLACs
_index_lock = threading.Lock()
# Three families of encode, each with its own locks and its own cap, so none
# waits behind another: Opus from an offset a request names (`ss`); a whole
# file's lossless copy, which a request names (`q=flac`); and a CUE track's
# cut — the track itself wherever it plays, and what HQPlayer waits for
# before it may play it. One encode per key, the others for it waiting: a
# key's lock is one of a fixed set, so a request for any number of distinct
# keys adds none; ENCODES of a family run at once, whatever the keys — a
# renderer asks for one track at a time and the browser's prefetch for the
# next — and a request past them waits.
_KEY_STRIPES = 64
ENCODES = 2
_FAMILIES = ("offset", "file", "cut")
_key_locks = {family: tuple(threading.Lock() for _ in range(_KEY_STRIPES)) for family in _FAMILIES}
_encodes = {family: threading.BoundedSemaphore(ENCODES) for family in _FAMILIES}
# A hung ffmpeg — a source on a stalled network share — is let go
FFMPEG_TIMEOUT_S = 30 * 60


def wants_opus(quality: Optional[str]) -> bool:
    return quality in OPUS_BITRATES


def _key_lock(key: str, family: str) -> threading.Lock:
    return _key_locks[family][int(key[:8], 16) % _KEY_STRIPES]


def _evict_if_needed(keep: Path) -> None:
    """LRU by access time — drop the least-recently-served cache files until
    the cache is back under budget, never `keep`, the file just made for a
    consumer waiting on it: a long DSD track's FLAC alone can pass the
    budget, and was deleted the moment it was written. Runs under
    _index_lock."""
    files = []
    total = 0
    for pattern in ("*.ogg", "*.flac"):
        for p in _CACHE_DIR.glob(pattern):
            try:
                st = p.stat()
            except OSError:
                continue
            files.append((st.st_atime, st.st_size, p))
            total += st.st_size
    if total <= _BUDGET_BYTES:
        return
    for _atime, size, p in sorted(files):        # oldest access first
        if p == keep:
            continue
        try:
            p.unlink()
        except OSError:
            continue
        total -= size
        if total <= _BUDGET_BYTES:
            break


def _opus_args(bitrate: int) -> list:
    return ["-c:a", "libopus", "-b:a", f"{bitrate}k", "-vbr", "on",
            "-application", "audio", "-f", "ogg"]


def run_ffmpeg(args_in: list, out_args: list, out_path: Path,
               stdin_bytes: Optional[bytes]) -> None:
    """One ffmpeg encode into `out_path`, written whole or not at all. args_in
    end with the -i input; out_args carry map/metadata/codec/format (an
    explicit -f is mandatory — the .part temp name defeats inference)."""
    tmp = out_path.parent / (out_path.name + ".part")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           *args_in, "-vn", *out_args, str(tmp)]
    try:
        subprocess.run(cmd, input=stdin_bytes, check=True, timeout=FFMPEG_TIMEOUT_S,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(tmp, out_path)               # atomic — no half file is ever served
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode(errors="replace")[-300:]
        raise RuntimeError(f"ffmpeg failed: {err}") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"ffmpeg did not finish within {FFMPEG_TIMEOUT_S} s") from e
    finally:
        tmp.unlink(missing_ok=True)


def _seek_args(ss: float, tail: list) -> list:
    """`-ss N` BEFORE -i (input seeking) so ffmpeg starts decoding at the
    offset — the server-side seek for renderers that can't time-seek VBR
    Opus themselves. ss=0 is the whole track (the common case)."""
    return (["-ss", str(int(ss))] + tail) if ss and ss > 0 else tail


def opus_path_for_file(source_path: str, quality: str, ss: float = 0.0) -> Optional[str]:
    """Cached Opus of an owned file, optionally starting at `ss` seconds
    (server-side seek). Keyed by path + mtime + bitrate + offset. Returns
    None if the quality tier isn't Opus."""
    bitrate = OPUS_BITRATES.get(quality)
    if bitrate is None:
        return None
    try:
        mtime = int(os.path.getmtime(source_path))
    except OSError:
        return None
    key = hashlib.sha1(f"{source_path}|{mtime}|{bitrate}|{int(ss)}".encode()).hexdigest()
    return _produce(key, suffix=".ogg", label=f"opus {bitrate}k",
                    args_in=_seek_args(ss, ["-i", source_path]),
                    out_args=_opus_args(bitrate), stdin_bytes=None, family="offset")


def opus_path_for_bytes(token: str, source_bytes: bytes, quality: str,
                        ss: float = 0.0) -> Optional[str]:
    """Cached Opus of an in-memory buffer (phantom stream), optionally from
    `ss` seconds. Keyed by the proxy token + bitrate + offset — a token maps
    to one fetched buffer for its life."""
    bitrate = OPUS_BITRATES.get(quality)
    if bitrate is None:
        return None
    key = hashlib.sha1(f"{token}|{bitrate}|{int(ss)}".encode()).hexdigest()
    return _produce(key, suffix=".ogg", label=f"opus {bitrate}k",
                    args_in=_seek_args(ss, ["-i", "pipe:0"]),
                    out_args=_opus_args(bitrate), stdin_bytes=source_bytes, family="offset")


def flac_from_second_for_bytes(token: str, source_bytes: bytes, second: float) -> str:
    """Cached lossless FLAC of an in-memory buffer from `second` on, decoded
    and encoded again — a buffer that is no FLAC begun at a second for the
    stream contract (streaming/proxy.py; a FLAC buffer is cut by its own
    frames: streaming/from_second.py). Keyed as the Opus of a buffer is."""
    key = hashlib.sha1(f"{token}|from|{second:.3f}".encode()).hexdigest()
    return _produce(key, suffix=".flac", label="flac from a second",
                    args_in=["-ss", f"{second:.3f}", "-i", "pipe:0"],
                    out_args=["-map", "0:a:0", "-map_metadata", "-1", "-c:a", "flac", "-f", "flac"],
                    stdin_bytes=source_bytes, family="offset")


def flac_path_for_file(source_path: str) -> str:
    """Cached lossless FLAC of a whole owned file, for a renderer whose sink
    list lacks the file's own format (DSD, WavPack, APE): decoded and encoded
    again whole, its tags kept, its pictures not. DSD becomes 24-bit PCM at
    88.2 kHz: ffmpeg decodes it at an eighth of the DSD rate (352.8 kHz for
    DSD64), which made a five-minute track hundreds of MB against this
    cache's 1 GB. The level is ffmpeg's — full modulation at 0 dBFS, a SACD's
    highest peaks a few dB below it — so nothing clips."""
    mtime = int(os.path.getmtime(source_path))
    key = hashlib.sha1(f"{source_path}|{mtime}|{FLAC_TIER}".encode()).hexdigest()
    out_args = ["-map", "0:a:0"]
    if Path(source_path).suffix.lower() in (".dsf", ".dff"):
        out_args += ["-ar", "88200", "-sample_fmt", "s32"]
    out_args += ["-c:a", "flac", "-f", "flac"]
    return _produce(key, suffix=".flac", label="flac", args_in=["-i", source_path],
                    out_args=out_args, stdin_bytes=None, family="file")


def _slice_key(source_path: str, start: float, end: Optional[float]) -> str:
    mtime = int(os.path.getmtime(source_path))
    span = f"{start:.6f}|{'' if end is None else format(end, '.6f')}"
    return hashlib.sha1(f"{source_path}|{mtime}|slice|{span}".encode()).hexdigest()


def flac_slice_file(source_path: str, start: float, end: Optional[float]) -> Path:
    """Where the cut flac_slice_path_for_file makes of [start, end) is kept,
    made or not. OSError for an image gone from disk."""
    return _CACHE_DIR / f"{_slice_key(source_path, start, end)}.flac"


def flac_slice_cached(source_path: str, start: float, end: Optional[float]) -> bool:
    """Whether the cut flac_slice_path_for_file makes of [start, end) is on
    disk already — an HQPlayer is handed it at once; one to make is the fetch
    lane's (playback.substitute). False for an image gone from disk."""
    try:
        return flac_slice_file(source_path, start, end).exists()
    except OSError:
        return False


def flac_from_second_for_file(source_path: str, second: float, tags: dict) -> str:
    """Cached lossless FLAC of an owned file from `second` on, decoded and
    encoded again: a file that is no FLAC, begun at a second for the stream
    contract (streaming/proxy.py). The cut a CUE slice is, to the file's end —
    in the encode family of the buffers begun so, so a scrub through a long
    file takes no turn of the CUE cuts'."""
    return flac_slice_path_for_file(source_path, second, None, tags, family="offset")


def flac_slice_path_for_file(source_path: str, start: float,
                             end: Optional[float], tags: dict, *, family: str = "cut") -> str:
    """Cached lossless FLAC cut [start, end) of an owned CUE image (end=None
    = to EOF). Keyed by path + mtime + exact bounds; tags (title/artist/
    album/track) are display-only and don't key — the first producer's stick.
    -map 0:a:0 + -map_metadata -1 keep the image's own tags and embedded art
    out of every slice; explicit -metadata gives HQPlayer proper names."""
    key = _slice_key(source_path, start, end)
    out_args = [] if end is None else ["-t", f"{end - start:.6f}"]
    out_args += ["-map", "0:a:0", "-map_metadata", "-1"]
    for tag in ("title", "artist", "album", "track"):
        value = tags.get(tag)
        if value not in (None, ""):
            out_args += ["-metadata", f"{tag}={value}"]
    out_args += ["-c:a", "flac", "-f", "flac"]
    return _produce(key, suffix=".flac", label="flac slice",
                    args_in=["-ss", f"{start:.6f}", "-i", source_path],
                    out_args=out_args, stdin_bytes=None, family=family)


# A comparison's lead is not digital silence: it carries this mark, the
# 24-bit pattern 0, +4, 0, -4 (a tone at fs/4, -126 dBFS) — under every DAC's
# own noise, and on HQPlayer's meter (the source's spectra) every frame of it
# differs from the exact zeros HQPlayer sends while paused, so the pause's
# position is an event on the stream (AB-2 F12; the lab run of 2026-11-23)
FRAGMENT_MARK_LSB24 = 4


def flac_fragment_path_for_file(source_path: str, start: float, length: float, *,
                                lead: float, fade: float) -> str:
    """A comparison's fragment (playback.hqp_ab): `length` seconds of the file
    from `start`, faded in and out over `fade` seconds — a hard edge in
    mid-music is a transient a linear-phase filter pre-rings before and a
    minimum-phase one does not, a tell the test itself would make
    (AB-1-DESIGN Q3) — after `lead` seconds of the mark (FRAGMENT_MARK_LSB24),
    in which HQPlayer is paused and resumed. Keyed as the CUE cuts are: path,
    mtime and the bounds. Always 24-bit: the mark needs 24 bits to stay
    under every DAC's noise (at 16 its smallest is -96 dBFS), and a 16-bit
    source's samples are carried exactly. The mark is written over the
    delayed passage's own lead (`aeval`, `c=same`), so the source's channel
    layout is kept as it is."""
    mtime = int(os.path.getmtime(source_path))
    span = f"{start:.6f}|{length:.6f}|{lead:.3f}|{fade:.3f}"
    key = hashlib.sha1(f"{source_path}|{mtime}|fragment-mark2|{span}".encode()).hexdigest()
    k = FRAGMENT_MARK_LSB24 / 2 ** 23
    mark = (f"if(lt(t\\,{lead:.3f})\\,if(eq(mod(n\\,4)\\,1)\\,{k!r}\\,"
            f"if(eq(mod(n\\,4)\\,3)\\,{-k!r}\\,0))\\,val(ch))")
    chain = (f"afade=t=in:st=0:d={fade:.3f},afade=t=out:st={length - fade:.6f}:d={fade:.3f},"
             f"adelay=delays={round(lead * 1000)}:all=1,aeval=exprs={mark}:c=same")
    return _produce(key, suffix=".flac", label="comparison fragment",
                    args_in=["-ss", f"{start:.6f}", "-t", f"{length:.6f}", "-i", source_path],
                    out_args=["-map", "0:a:0", "-map_metadata", "-1", "-af", chain,
                              "-sample_fmt", "s32", "-bits_per_raw_sample", "24",
                              "-c:a", "flac", "-f", "flac"],
                    stdin_bytes=None, family="cut")


def _produce(key: str, *, suffix: str, label: str, args_in: list,
             out_args: list, stdin_bytes: Optional[bytes], family: str) -> str:
    out = _CACHE_DIR / f"{key}{suffix}"
    if out.exists():
        os.utime(out, None)                     # bump access time for LRU
        return str(out)
    with _key_lock(key, family):                # one encode per key; others wait
        if out.exists():
            os.utime(out, None)
            return str(out)
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with _encodes[family]:
            run_ffmpeg(args_in, out_args, out, stdin_bytes)
        logger.info("%s transcode in %.1fs (%s)", label,
                    time.monotonic() - started, out.name)
    with _index_lock:
        _evict_if_needed(out)
    return str(out)
