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
sink list lacks their own format, and for a browser where none plays it. FLAC is ~10× Opus size, hence the budget.
"""

import hashlib
import json
import logging
import os
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, Optional

from . import from_second

logger = logging.getLogger(__name__)

# Quality tiers. `lossless` (or any unknown/absent value) means "don't
# transcode" — the raw file/buffer is served. libopus (not the native `opus`
# encoder) is the high-quality one; VBR is Opus's sweet spot.
OPUS_BITRATES = {"opus_192": 192, "opus_96": 96}
MIME = "audio/ogg"
FLAC_MIME = "audio/flac"
WAV_MIME = "audio/wav"
# The lossless tier a renderer gets a whole file in when its sink list lacks
# the file's own format (playback.dlna_backend); never a quality setting.
FLAC_TIER = "flac"

_CACHE_DIR = Path(__file__).parent.parent / "data" / "transcode_cache"
# A stream buffer's transcodes, one folder a proxy token: they go with the
# buffer's bytes (forget_stream) and every one at the proxy's start, when no
# token of the last process is alive (forget_streams) — a stream is never
# kept on disk past its buffer, the demo channel's one full listen included
_STREAM_DIR = "stream"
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
        for p in _CACHE_DIR.rglob(pattern):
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


def _stream_folder(token: str) -> Path:
    return _CACHE_DIR / _STREAM_DIR / hashlib.sha1(token.encode()).hexdigest()[:20]


def sweep(folder: Path) -> int:
    """Delete every file under `folder`, then the folders that leaves empty,
    `folder` among them. A file that will not go — Windows refuses one a
    reader still holds open — is said and left, for the next sweep of its
    folder or the cache's bound: never a failure of the caller's, a budget
    pass or a start. Returns how many files went."""
    if not folder.exists():
        return 0
    deleted = 0
    for p in [*sorted(folder.rglob("*"), key=lambda p: len(p.parts), reverse=True), folder]:
        try:
            if p.is_dir():
                if not any(p.iterdir()):
                    p.rmdir()
            else:
                p.unlink()
                deleted += 1
        except FileNotFoundError:
            continue                    # another sweep, or the cache's bound, took it
        except OSError as e:
            logger.warning("transcode %s not deleted: %s", p.name, e)
    return deleted


def forget_stream(token: str) -> None:
    """Delete every transcode of the buffer `token` names: its bytes left RAM
    (the budget, or its one full demo listen ended), and a refetch is new
    bytes that make their own."""
    sweep(_stream_folder(token))


def forget_streams() -> None:
    """Delete every stream transcode — at the node's media proxy's start
    (streaming.service.ensure_proxy), which no token of an earlier process
    outlives."""
    sweep(_CACHE_DIR / _STREAM_DIR)


def _bytes_mark(source_bytes: bytes) -> str:
    """Which buffer a token holds now: a refetch may land other bytes under
    the same token, and a transcode of the last ones a sweep could not
    delete is never theirs."""
    edge = hashlib.sha1(source_bytes[:65536] + source_bytes[-65536:]).hexdigest()[:16]
    return f"{len(source_bytes)}:{edge}"


def opus_path_for_bytes(token: str, source_bytes: bytes, quality: str,
                        ss: float = 0.0) -> Optional[str]:
    """Opus of an in-memory buffer (phantom stream), optionally from `ss`
    seconds, kept as long as the buffer is (forget_stream). Keyed by the
    proxy token + the buffer it holds + bitrate + offset."""
    bitrate = OPUS_BITRATES.get(quality)
    if bitrate is None:
        return None
    key = hashlib.sha1(f"{token}|{_bytes_mark(source_bytes)}|{bitrate}|{int(ss)}".encode()).hexdigest()
    return _produce(key, suffix=".ogg", label=f"opus {bitrate}k",
                    args_in=_seek_args(ss, ["-i", "pipe:0"]),
                    out_args=_opus_args(bitrate), stdin_bytes=source_bytes, family="offset",
                    folder=_stream_folder(token))


def flac_from_second_for_bytes(token: str, source_bytes: bytes, second: float) -> str:
    """Lossless FLAC of an in-memory FLAC buffer from `second` on, decoded
    and encoded again — one streaming/from_second.py does not cut by its own
    frames, begun at a second for the stream contract (streaming/proxy.py).
    Kept and keyed as the Opus of a buffer is."""
    key = hashlib.sha1(f"{token}|{_bytes_mark(source_bytes)}|from|{second:.3f}".encode()).hexdigest()
    return _produce(key, suffix=".flac", label="flac from a second",
                    args_in=["-ss", f"{second:.3f}", "-i", "pipe:0"],
                    out_args=["-map", "0:a:0", "-map_metadata", "-1", "-c:a", "flac", "-f", "flac"],
                    stdin_bytes=source_bytes, family="offset", folder=_stream_folder(token))


def flac_path_for_file(source_path: str) -> str:
    """Cached lossless FLAC of a whole owned file, for a renderer whose sink
    list lacks the file's own format (DSD, WavPack, APE) and for a browser
    (routers.media): decoded and encoded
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


# What the cut of ALL of a file — the way a file that is no FLAC and no DSD
# reaches an HQPlayer on another machine (playback.hqp_backend.as_handed) — is
# made as (HQP-STREAM-END-1 §17, §20 item 5, §23). HQPlayer keeps the reader it
# picked for an entry at its add, so the cut is made once, before the add, in
# the form a start at a second can be served from by bytes: a FLAC (its own
# frames) for 16- and 24-bit PCM; a WAV of the plain layout (fmt + data, which
# HQPlayer opens as a stream) for the rest — 32-bit float samples for a lossy or
# a float source (the decoder's own float: nothing clipped above full scale,
# nothing truncated), 32-bit integer samples for a 32-bit integer source (no
# FLAC of 32 bits: FFmpeg 9 writes one only as an experimental format, and the
# 4.4 the image had until 2026-12-20 and Ubuntu's flac 1.3.3 none). The
# WAV cut is kept nowhere: it is served as ffmpeg decodes it (wav_stream) —
# 21 MB a minute of float would pass the cache's budget in an hour. A DSD
# WavPack is no PCM to make: it goes as it is. A CUE slice — a cut with
# bounds — is the FLAC cut it always was.
CUT_FLAC, CUT_FLOAT, CUT_INT32, CUT_RAW = "flac", "float", "int32", "raw"
_LOSSLESS_CODECS = frozenset({"flac", "alac", "wavpack", "ape", "tta", "tak", "shorten", "truehd", "mlp"})
_FLOAT_FORMATS = frozenset({"flt", "fltp", "dbl", "dblp"})
_WAVPACK_DSD = 0x80000000           # WavPack 5's block flag: the block holds DSD
_PROBE_TIMEOUT_S = 60


class _Kind(NamedTuple):
    kind: str
    rate: int = 0
    channels: int = 0
    frames: int = 0                 # a WAV cut's: what ffmpeg's decoder gives of all of it


_WAV_CODECS = {CUT_FLOAT: (3, "f32le", "pcm_f32le"), CUT_INT32: (1, "s32le", "pcm_s32le")}
_WAV_DATA_MAX = 0xFFFFFFFF - 36     # RIFF's own size field is 32 bits
_STREAM_PIECE = 64 * 1024
# ffmpeg writing nothing this long while it is read is stopped: a source on a
# stalled share holds a read for good, and the reader leaving cannot wake it
_STALL_S = 60


_kinds: dict = {}                   # (path, mtime) -> _Kind, learnt by the lane's probe
_kinds_lock = threading.Lock()


def is_dsd_wavpack(source_path: str) -> bool:
    """A WavPack whose first block holds DSD — read off its 32 bytes, nothing
    decoded. OSError for a file gone from disk."""
    with open(source_path, "rb") as f:
        head = f.read(32)
    return head[:4] == b"wvpk" and len(head) >= 28 and bool(struct.unpack("<I", head[24:28])[0] & _WAVPACK_DSD)


def _probe(source_path: str) -> _Kind:
    """What the cut of all of `source_path` is made as. RuntimeError for a
    file ffprobe reads no audio stream in."""
    if is_dsd_wavpack(source_path):
        return _Kind(CUT_RAW)
    try:
        done = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,sample_fmt,bits_per_raw_sample,sample_rate,channels:format=duration",
             "-of", "json", source_path],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S)
        found = json.loads(done.stdout or "{}")
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"ffprobe did not finish within {_PROBE_TIMEOUT_S} s") from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe's answer is no JSON: {e}") from e
    streams = found.get("streams") or []
    if done.returncode != 0 or not streams:
        raise RuntimeError(f"ffprobe read no audio stream: {(done.stderr or '').strip()[-200:]}")
    st = streams[0]
    codec, fmt = st.get("codec_name") or "", st.get("sample_fmt") or ""
    if codec.startswith("dsd_"):
        return _Kind(CUT_RAW)
    rate, channels = int(st.get("sample_rate") or 0), int(st.get("channels") or 0)
    if not rate or not channels:
        raise RuntimeError(f"ffprobe names no rate or no channels ({rate} Hz, {channels})")
    if (codec not in _LOSSLESS_CODECS and not codec.startswith("pcm_")) or fmt in _FLOAT_FORMATS:
        kind = CUT_FLOAT
    elif str(st.get("bits_per_raw_sample") or "") == "32" or codec in ("pcm_s32le", "pcm_s32be"):
        kind = CUT_INT32
    else:
        return _Kind(CUT_FLAC, rate, channels)
    frames = _decoded_frames(source_path, rate)
    if frames * channels * 4 > _WAV_DATA_MAX:
        # Past what RIFF's sizes hold (~3.4 h of float stereo at 44.1 kHz): the
        # file itself goes, decoded by HQPlayer, and does not begin at a second
        logger.warning("a cut of %.0f s is too long for a WAV (4 GiB): the file goes as it is", frames / rate)
        return _Kind(CUT_RAW)
    return _Kind(kind, rate, channels, frames)


class _Piped:
    """ffmpeg writing to a pipe read here; what it says goes to a file of its
    own (a pipe of it could fill and stop it), read at its end."""

    def __init__(self, cmd: list):
        self.said = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=self.said)
        except BaseException:
            self.said.close()
            raise

    def read(self, n: int) -> bytes:
        """Up to `n` bytes of what ffmpeg writes, b"" at its end; RuntimeError,
        ffmpeg stopped, where it writes nothing for _STALL_S while this waits."""
        stalled = threading.Event()

        def stop() -> None:
            stalled.set()
            self.proc.kill()
        watch = threading.Timer(_STALL_S, stop)
        watch.daemon = True
        watch.start()
        try:
            piece = self.proc.stdout.read(n)
        finally:
            watch.cancel()
        if stalled.is_set():
            raise RuntimeError(f"ffmpeg wrote nothing for {_STALL_S} s")
        return piece

    def last_words(self) -> str:
        self.said.seek(0)
        return self.said.read().decode(errors="replace").strip()[-300:]

    def close(self) -> None:
        """Idempotent: a process already reaped is not signalled again."""
        self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()
        self.said.close()


def _decoded_frames(source_path: str, rate: int) -> int:
    """The frames ffmpeg's decoder gives of all of `source_path` — what a WAV
    cut's header says, to the frame: a container's duration is not it (an
    MP3's names its encoder's delay and padding too). One decode, nothing
    kept (a byte a frame through the pipe, counted), one of the cut family's
    encodes at once."""
    with _encodes["cut"]:
        ff = _Piped(["ffmpeg", "-v", "error", "-i", source_path, "-vn", "-map", "0:a:0", "-ar", str(rate),
                     "-ac", "1", "-c:a", "pcm_u8", "-f", "u8", "pipe:1"])
        try:
            frames = 0
            while piece := ff.read(_STREAM_PIECE * 16):
                frames += len(piece)
            if ff.proc.wait() != 0:
                raise RuntimeError(f"ffmpeg did not decode it: {ff.last_words()}")
        finally:
            ff.close()
    return frames


_probing: dict = {}                 # (path, mtime) -> Event: a probe of it in flight


def _kind(source_path: str) -> _Kind:
    """The cut's kind, probed once a file's mtime — the lane's to ask (it runs
    ffprobe, and decodes a WAV cut's source once to count its frames); every
    other reader asks _known_kind, or meets the probe inside an opening. One
    probe a file at once: the lane, a HEAD and a GET of a backend just
    restarted may ask together, and wait for that file's probe alone."""
    key = (source_path, os.path.getmtime(source_path))
    while True:
        with _kinds_lock:
            if key in _kinds:
                return _kinds[key]
            flight = _probing.get(key)
            if flight is None:
                flight = _probing[key] = threading.Event()
                break
        flight.wait()               # its answer is kept, or it failed and the next asker probes
    try:
        found = _probe(source_path)
        with _kinds_lock:
            _kinds[key] = found
        return found
    finally:
        with _kinds_lock:
            _probing.pop(key, None)
        flight.set()


def _known_kind(source_path: str) -> Optional[str]:
    """The cut's kind where a probe learnt it already — nothing run. OSError
    for a file gone from disk."""
    with _kinds_lock:
        found = _kinds.get((source_path, os.path.getmtime(source_path)))
    return found.kind if found else None


def cut_mime(source_path: str, start: float, end: Optional[float]) -> Optional[str]:
    """The type the made cut is served as; None for a file that goes as it
    is. Asked after cut_path."""
    if start != 0 or end is not None:
        return FLAC_MIME
    return {CUT_FLAC: FLAC_MIME, CUT_FLOAT: WAV_MIME, CUT_INT32: WAV_MIME}.get(_kind(source_path).kind)


def made_cut(source_path: str, start: float, end: Optional[float]) -> Optional[Path]:
    """The cut [start, end) of `source_path` where it is a file on disk and
    its kind known already — nothing probed, nothing made: a CUE slice's
    FLAC; the FLAC cut of all of a file once the lane's probe has said that
    is what it is made as (a backend restarted knows none until the lane
    asks again); a file that goes as it is. None for a WAV cut: it is no
    file. OSError for a file gone from disk."""
    if start == 0 and end is None:
        kind = _known_kind(source_path)
        if kind == CUT_RAW:
            return Path(source_path)
        if kind != CUT_FLAC:
            return None
    made = flac_slice_file(source_path, start, end)
    return made if made.exists() else None


def cut_cached(source_path: str, start: float, end: Optional[float]) -> bool:
    """Whether the cut can be handed at once — on disk, or a WAV cut whose
    frames the lane counted; one to make, or to be told what it is, is the
    fetch lane's (playback.substitute). False for a file gone from disk."""
    try:
        if start == 0 and end is None and _known_kind(source_path) in _WAV_CODECS:
            return True
        return made_cut(source_path, start, end) is not None
    except OSError:
        return False


def cut_path(source_path: str, start: float, end: Optional[float], tags: dict) -> Optional[str]:
    """The cut [start, end) of `source_path`, made now where it is not on
    disk: a CUE slice's a FLAC; the cut of all of a file by its codec and
    samples (CUT_*), told by ffprobe once a file's mtime. None for a WAV cut:
    it is served as ffmpeg decodes it (wav_stream), its frames counted here."""
    if start != 0 or end is not None:
        return flac_slice_path_for_file(source_path, start, end, tags)
    found = _kind(source_path)
    if found.kind == CUT_FLAC:
        return flac_slice_path_for_file(source_path, start, end, tags)
    if found.kind == CUT_RAW:
        return source_path
    return None


def cut_begins(source_path: str) -> bool:
    """Can the cut of all of `source_path` begin at a second? Told with
    nothing decoded: not where the file goes as it is — a DSD WavPack (its 32
    bytes), a lossy file too long for a WAV (the lane's probe said so).
    OSError for a file gone from disk."""
    return _known_kind(source_path) != CUT_RAW and not is_dsd_wavpack(source_path)


def cut_streams(source_path: str) -> bool:
    """Is the cut of all of `source_path` a WAV served as ffmpeg decodes it?
    Probed here where the lane has not (an opening a restarted backend meets)."""
    return _kind(source_path).kind in _WAV_CODECS


class PastEnd(ValueError):
    """A second at or past a WAV cut's last frame."""


def wav_stream_size(source_path: str, second: float) -> int:
    """The bytes of the WAV cut of all of `source_path` from `second` on,
    header included — nothing decoded once the lane counted its frames."""
    found = _kind(source_path)
    return 44 + (found.frames - _skipped(found, second)) * found.channels * 4


def _skipped(found: _Kind, second: float) -> int:
    """The frames before the one `second` falls in, as from_second.wav_from
    takes them. PastEnd at or past the last."""
    if not second or second <= 0:
        return 0
    skip = int(second * found.rate)
    if skip >= found.frames:
        raise PastEnd("the second lies past the stream's end")
    return skip


@contextmanager
def wav_stream(source_path: str, second: float):
    """The WAV cut of all of `source_path` from `second` on as ffmpeg decodes
    it, kept nowhere: (the second it begins at, its size in bytes, its pieces
    — the 44 bytes of the plain layout, then the samples). Its header names
    its size to the byte: the frames the lane counted less those before the
    frame the second falls in. ffmpeg's seek before its input lands on that
    frame and gives the frames after it exactly (read 2026-12-01 on MP3, Ogg,
    Opus and WAV, 25 seeks each); of an MP3 the first 30–70 ms after it are
    its decoder starting there, not the whole decode's samples. ffmpeg starts
    with the first piece of samples asked and is stopped when the block ends,
    read whole or not, or when it writes nothing for _STALL_S. Where it gives
    fewer frames than the header names — a decoder whose seek was not read —,
    a shortfall up to a second is made up with silence (a warning), so the
    stream ends where its header says. PastEnd for a second at or past its
    end; RuntimeError for a shortfall past a second, or ffmpeg failing."""
    found = _kind(source_path)
    tag, fmt, codec = _WAV_CODECS[found.kind]
    frame = found.channels * 4
    skip = _skipped(found, second)
    size = (found.frames - skip) * frame
    started = []

    def pieces():
        yield from_second.wav_header(tag, found.channels, found.rate, 32, size)
        ff = _Piped(["ffmpeg", "-v", "error", *(["-ss", f"{skip / found.rate:.6f}"] if skip else []),
                     "-i", source_path, "-vn", "-map", "0:a:0", "-map_metadata", "-1", "-ar", str(found.rate),
                     "-ac", str(found.channels), "-c:a", codec, "-f", fmt, "pipe:1"])
        started.append(ff)
        try:
            left = size
            while left > 0:
                piece = ff.read(min(_STREAM_PIECE, left))
                if not piece:
                    if ff.proc.wait() != 0 or left > found.rate * frame:
                        raise RuntimeError(f"ffmpeg gave {size - left} of the {size} bytes the header names: "
                                           f"{ff.last_words()}")
                    logger.warning("ffmpeg gave %d frames fewer than a WAV cut's header names: made up with "
                                   "silence", left // frame)
                    yield bytes(left)
                    break
                left -= len(piece)
                yield piece
        finally:
            ff.close()
    try:
        yield skip / found.rate, 44 + size, pieces()
    finally:
        for ff in started:
            ff.close()


def flac_from_second_for_file(source_path: str, second: float, tags: dict) -> str:
    """Cached lossless FLAC of an owned FLAC from `second` on, decoded and
    encoded again: one streaming/from_second.py does not cut by its own
    frames, begun at a second for the stream contract (streaming/proxy.py).
    The cut a CUE slice is, to the file's end — in the encode family of the
    buffers begun so, so a scrub takes no turn of the cuts'."""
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
             out_args: list, stdin_bytes: Optional[bytes], family: str,
             folder: Optional[Path] = None) -> str:
    folder = folder or _CACHE_DIR
    out = folder / f"{key}{suffix}"
    if out.exists():
        os.utime(out, None)                     # bump access time for LRU
        return str(out)
    with _key_lock(key, family):                # one encode per key; others wait
        if out.exists():
            os.utime(out, None)
            return str(out)
        folder.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with _encodes[family]:
            run_ffmpeg(args_in, out_args, out, stdin_bytes)
        logger.info("%s transcode in %.1fs (%s)", label,
                    time.monotonic() - started, out.name)
    with _index_lock:
        _evict_if_needed(out)
    return str(out)
