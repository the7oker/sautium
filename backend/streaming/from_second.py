"""A lossless file from a second on, made of its own bytes — nothing decoded.

HQPlayer cannot seek in a stream whose length it was not told (the stream
contract: streaming/proxy.py), so a start at a second is a stream that
begins there. For the two formats whose layout allows it that stream is the
file's own audio behind a header that says what is left:

- FLAC: the metadata blocks (the SEEKTABLE, a CUESHEET and the PADDING left
  out — their offsets are into the whole file), STREAMINFO's sample count what is
  left and its MD5 zero ("unknown": it is the whole file's), then the frames
  from the frame that holds the second, numbered again from zero. A frame
  carries its own number, covered by its two checksums, so each frame's
  header is written again: its CRC-8 computed, its CRC-16 carried over by
  the header's change alone (the CRC is linear) — the audio is read once, to
  prove where each frame ends, and never changed.
- DSF: the three chunks with their sizes and sample count rewritten, then
  the data from the block that holds the second.
- WAV of the plain layout (`fmt ` of 16 bytes, then `data` — the cuts made
  for HQPlayer, transcode.plain_wav_cut): its header with its sizes
  rewritten, then the data from the frame that holds the second, to the
  sample.

Read against HQPlayer Desktop 6.2.1 (engine 6.3.3), 2026-11-29: both play;
the position counts from the stream's first sample and the length is the
stream's own. A FLAC whose frames kept their numbers played there too and is
mis-read by another libFLAC front end, so it is not what is served.

A FLAC this module does not take (a variable block size, no frame where the
audio should begin, a broken chain of frames) raises ValueError: the caller
serves a decoded cut instead (transcode.flac_slice_path_for_file).
"""
from __future__ import annotations

import logging
import os
import struct
from dataclasses import dataclass
from typing import Iterator, Optional

logger = logging.getLogger(__name__)

_STREAMINFO, _PADDING, _SEEKTABLE, _CUESHEET = 0, 1, 3, 5
_NO_POINT = 0xFFFFFFFFFFFFFFFF
_POLY16 = 0x8005
# A frame is at most a block of 65 535 samples, 8 channels of 32 bits, and its
# header: no frame's end lies farther from its start
_FRAME_MAX = 65535 * 8 * 4 + 64
# From here on the frame is walked to, one frame at a time, rather than
# bisected for
_WALK_BYTES = 1 << 20

# What a writer may leave behind a FLAC's last frame: an ID3v1 or APEv2 tag,
# an ID3v2 one, a Lyrics3 block (padding — zero bytes — is told by itself)
_TRAILERS = (b"TAG", b"APETAGEX", b"ID3", b"LYRICSBEGIN")


class Windowed:
    """A file's bytes, read a window at a time: what `flac_from` reads a
    file through — `f`, open for binary reading, this reader's alone. Never
    a memory map: a file whose disk goes away under a stream (a USB disk
    pulled, a share dropped) then fails a read with an OSError the stream
    ends on; a map would end the process (SIGBUS). A file found shorter than
    it was when opened (written over under the stream) is an OSError too."""

    _WINDOW = 1 << 18

    def __init__(self, f):
        self._f = f
        self._size = os.fstat(f.fileno()).st_size
        self._at, self._win = 0, b""

    def __len__(self) -> int:
        return self._size

    def _bytes(self, start: int, stop: int) -> bytes:
        if not (self._at <= start and stop <= self._at + len(self._win)):
            self._f.seek(start)
            self._at, self._win = start, self._f.read(max(stop - start, self._WINDOW))
            if len(self._win) < stop - start:
                raise OSError("the file is shorter than it was when the stream opened")
        return self._win[start - self._at:stop - self._at]

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, _step = key.indices(self._size)
            return self._bytes(start, max(start, stop))
        if not 0 <= key < self._size:
            raise IndexError(key)
        return self._bytes(key, key + 1)[0]

    def find(self, sub: bytes, start: int, end: int) -> int:
        end = min(end, self._size)
        while end - start >= len(sub):
            chunk = self._bytes(start, min(end, start + self._WINDOW))
            i = chunk.find(sub)
            if i >= 0:
                return start + i
            start += len(chunk) - len(sub) + 1
        return -1


_CRC8 = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = ((_c << 1) ^ 0x07) & 0xFF if _c & 0x80 else (_c << 1) & 0xFF
    _CRC8.append(_c)
_CRC16 = []
for _i in range(256):
    _c = _i << 8
    for _ in range(8):
        _c = ((_c << 1) ^ _POLY16) & 0xFFFF if _c & 0x8000 else (_c << 1) & 0xFFFF
    _CRC16.append(_c)


def _crc8(data) -> int:
    c = 0
    for b in data:
        c = _CRC8[c ^ b]
    return c


def _crc16(data) -> int:
    c = 0
    for b in data:
        c = ((c << 8) & 0xFFFF) ^ _CRC16[(c >> 8) ^ b]
    return c


def _times(a: int, b: int) -> int:
    """a·b in GF(2)[x] modulo the CRC-16's polynomial."""
    out = 0
    while b:
        if b & 1:
            out ^= a
        a <<= 1
        if a & 0x10000:
            a ^= 0x10000 | _POLY16
        b >>= 1
    return out


# x^(8·2^k) modulo the polynomial, k = 0…: a CRC carried through n bytes is
# multiplied by x^(8n), the product of these over n's bits
_SHIFT = [0x100]
for _ in range(40):
    _SHIFT.append(_times(_SHIFT[-1], _SHIFT[-1]))


def _through(crc: int, nbytes: int) -> int:
    """`crc` as it stands after `nbytes` more zero bytes."""
    k = 0
    while nbytes:
        if nbytes & 1:
            crc = _times(crc, _SHIFT[k])
        nbytes >>= 1
        k += 1
    return crc


def _number(buf, i: int) -> tuple:
    """A frame's coded number at `i`: (its value, the index after it)."""
    first = buf[i]
    if first < 0x80:
        return first, i + 1
    n = 0
    while first & (0x80 >> n):
        n += 1
    if n < 2 or n > 7:
        raise ValueError("no frame number")
    value = first & (0x7F >> n)
    for k in range(1, n):
        if buf[i + k] & 0xC0 != 0x80:
            raise ValueError("no frame number")
        value = (value << 6) | (buf[i + k] & 0x3F)
    return value, i + n


def _coded(value: int) -> bytes:
    if value < 0x80:
        return bytes([value])
    for n in range(2, 8):
        if value < 1 << (5 * n + 1):
            head = ((0xFF << (8 - n)) & 0xFF) | (value >> (6 * (n - 1)))
            return bytes([head] + [0x80 | ((value >> (6 * k)) & 0x3F) for k in range(n - 2, -1, -1)])
    raise ValueError("frame number too large")


@dataclass(frozen=True)
class _Header:
    length: int             # the header's bytes, its CRC-8 included
    number_at: int          # where the coded number begins, from the frame's start
    number_end: int
    number: int
    blocksize: int


_BLOCKSIZES = {1: 192, 2: 576, 3: 1152, 4: 2304, 5: 4608}


def _header(buf, i: int, end: int) -> Optional[_Header]:
    """The frame header at `i`, if one whose CRC-8 holds stands there: a
    fixed-blocksize stream's (sync 0xFFF8), numbered by frames."""
    if i + 6 > end or buf[i] != 0xFF or buf[i + 1] != 0xF8:
        return None
    size_code, rate_code = buf[i + 2] >> 4, buf[i + 2] & 0x0F
    if buf[i + 3] & 1 or size_code == 0 or rate_code == 15:
        return None
    try:
        number, j = _number(buf, i + 4)
        after = j
        if size_code == 6:
            blocksize, j = buf[j] + 1, j + 1
        elif size_code == 7:
            blocksize, j = ((buf[j] << 8) | buf[j + 1]) + 1, j + 2
        else:
            blocksize = _BLOCKSIZES.get(size_code) or 256 << (size_code - 8)
        j += {12: 1, 13: 2, 14: 2}.get(rate_code, 0)
        if j >= end or _crc8(buf[i:j]) != buf[j]:
            return None
    except (ValueError, IndexError):
        return None
    return _Header(j + 1 - i, 4, after - i, number, blocksize)


@dataclass(frozen=True)
class _Flac:
    blocks: tuple           # (kind, body) of each metadata block, in order
    audio: int              # where the first frame begins
    blocksize: int
    rate: int
    total: int              # samples; 0 for unknown
    points: tuple           # (first sample, offset from the first frame) of each seek point


def _flac(data) -> _Flac:
    at = 0
    if bytes(data[:3]) == b"ID3":
        size = 0
        for b in data[6:10]:
            size = (size << 7) | (b & 0x7F)
        at = 10 + size
    if bytes(data[at:at + 4]) != b"fLaC":
        raise ValueError("not a FLAC file")
    p, blocks, info, points = at + 4, [], None, ()
    while True:
        if p + 4 > len(data):
            raise ValueError("the metadata blocks run past the file's end")
        last, kind = data[p] >> 7, data[p] & 0x7F
        size = int.from_bytes(data[p + 1:p + 4], "big")
        body = bytes(data[p + 4:p + 4 + size])
        blocks.append((kind, body))
        if kind == _STREAMINFO and len(body) >= 34:
            info = body
        elif kind == _SEEKTABLE:
            points = tuple((s, o) for s, o, _n in
                           (struct.unpack(">QQH", body[k:k + 18]) for k in range(0, size - 17, 18))
                           if s != _NO_POINT)
        p += 4 + size
        if last:
            break
    if info is None:
        raise ValueError("no STREAMINFO")
    low, high = struct.unpack(">HH", info[0:4])
    if low != high:
        raise ValueError("a variable block size")
    packed = int.from_bytes(info[10:18], "big")
    return _Flac(tuple(blocks), p, low, packed >> 44, packed & ((1 << 36) - 1), points)


def own_seconds(read) -> Optional[float]:
    """The length a FLAC's, a DSF's or a plain WAV's own header says — what a
    stream of it from its top is long, to the sample. `read(offset, count)`
    gives bytes of the source. None where the header says none, or the
    source is none of them."""
    head = read(0, _DSF_HEAD)
    if head[:4] == b"RIFF":
        try:
            _tag, channels, rate, bits, size = _wav(head)
        except (ValueError, struct.error):
            return None
        return size / (rate * channels * bits // 8)
    if head[:4] == b"DSD ":
        try:
            _channels, rate, _bits, samples, _block, _audio = _dsf(head)
        except (ValueError, struct.error):
            return None
        return samples / rate
    at = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        for b in head[6:10]:
            at = (at << 7) | (b & 0x7F)
        at += 10
        head = read(at, 42)
    # STREAMINFO is a FLAC's first metadata block, by the format
    if len(head) < 42 or head[:4] != b"fLaC" or head[4] & 0x7F != _STREAMINFO:
        return None
    packed = int.from_bytes(head[18:26], "big")
    rate, total = packed >> 44, packed & ((1 << 36) - 1)
    return total / rate if total and rate else None


def _next(data, start: int, head: _Header, like: tuple) -> tuple:
    """The frame after the one at `start`: (its offset, its header, where
    the frame at `start` ends). Its start is the next place a header stands
    that carries the next number and this stream's own sample rate and sample
    size, the bytes between holding their CRC-16 — proved, not assumed:
    0xFFF8 turns up inside audio. (None, None, its end) for the stream's last
    frame: it ends where its CRC-16 holds with nothing behind it but the
    file's end, padding, or a tag a writer left after the audio — counted
    into the frame, such bytes would be served as audio with a checksum that
    is not theirs."""
    end = len(data)
    limit = min(end, start + _FRAME_MAX)
    q = start + head.length
    while True:
        q = data.find(b"\xff\xf8", q, limit)
        if q < 0:
            break
        nxt = _header(data, q, end)
        if (nxt is not None and nxt.number == head.number + 1
                and (data[q + 2] & 0x0F, data[q + 3] & 0x0E) == like
                and _crc16(data[start:q - 2]) == (data[q - 2] << 8 | data[q - 1])):
            return q, nxt, q
        q += 1
    crc = 0
    for k, b in enumerate(bytes(data[start:limit]), 1):
        crc = ((crc << 8) & 0xFFFF) ^ _CRC16[(crc >> 8) ^ b]
        if crc == 0 and k > head.length + 2:
            rest = bytes(data[start + k:min(end, start + k + 65536)])
            if not any(rest) or rest.startswith(_TRAILERS):
                return None, None, start + k
    raise ValueError(f"no frame follows frame {head.number}")


def _probe(data, at: int, end: int, like: tuple) -> tuple:
    """The first frame header at or after `at`, before `end`: (its offset,
    its header), or (None, None). A header by its CRC-8 and the stream's own
    rate and sample size — a place to count from; the walk from it proves
    each frame after."""
    q = at
    while True:
        q = data.find(b"\xff\xf8", q, end)
        if q < 0:
            return None, None
        head = _header(data, q, len(data))
        if head is not None and (data[q + 2] & 0x0F, data[q + 3] & 0x0E) == like:
            return q, head
        q += 1


def _find(data, flac: _Flac, want: int) -> tuple:
    """(offset, header) of frame `want`: from the seek point before it, or
    from where a bisection by the frames' own numbers leaves it, walked to
    frame by frame."""
    first = _header(data, flac.audio, len(data))
    if first is None or first.number != 0:
        raise ValueError("no frame where the audio begins")
    like = (data[flac.audio + 2] & 0x0F, data[flac.audio + 3] & 0x0E)
    lo, lo_head, hi = flac.audio, first, len(data)
    for sample, offset in flac.points:
        if sample <= want * flac.blocksize and sample % flac.blocksize == 0:
            head = _header(data, flac.audio + offset, len(data))
            if head is not None and head.number == sample // flac.blocksize and head.number >= lo_head.number:
                lo, lo_head = flac.audio + offset, head
    while hi - lo > _WALK_BYTES:
        mid = (lo + hi) // 2
        at, head = _probe(data, mid, hi, like)
        if head is None or head.number > want:
            hi = mid
        elif head.number > lo_head.number:
            lo, lo_head = at, head
        else:
            hi = mid                    # a header inside audio: nothing to count from there
    at, head = lo, lo_head
    while head.number < want:
        at, head, _end = _next(data, at, head, like)
        if at is None:
            raise ValueError("the second lies past the last frame")
    return at, head, like


def flac_from(data, second: float) -> tuple:
    """(the second the stream truly begins at, its bytes as an iterator of
    pieces): `data` — the file's bytes, or the file itself (Windowed) —
    from the frame that holds `second`. Raises ValueError for a FLAC this module does
    not take, before anything is yielded; a chain of frames found broken
    later ends the stream there."""
    flac = _flac(data)
    if not flac.blocksize or not flac.rate:
        raise ValueError("STREAMINFO names no block size or rate")
    want = int(second * flac.rate) // flac.blocksize
    if flac.total and want * flac.blocksize >= flac.total:
        raise ValueError("the second lies past the stream's end")
    start, head, like = _find(data, flac, want)
    left = max(flac.total - want * flac.blocksize, 0)
    kept = []
    for kind, body in flac.blocks:
        if kind in (_PADDING, _SEEKTABLE, _CUESHEET):
            continue
        if kind == _STREAMINFO:
            packed = int.from_bytes(body[10:18], "big")
            packed = (packed & ~((1 << 36) - 1)) | left
            body = body[:10] + packed.to_bytes(8, "big") + bytes(16) + body[34:]
        kept.append((kind, body))
    header = b"fLaC" + b"".join(
        bytes([(0x80 if k == len(kept) - 1 else 0) | kind]) + len(body).to_bytes(3, "big") + body
        for k, (kind, body) in enumerate(kept))

    def pieces() -> Iterator[bytes]:
        yield header
        at, this = start, head
        while at is not None:
            try:
                after, nxt, end = _next(data, at, this, like)
            except ValueError as why:
                # The file's own chain of frames breaks here: what is proved
                # is served, and the stream ends
                logger.warning("a FLAC's frames end at frame %d of its stream from a second: %s",
                               this.number - want, why)
                return
            old = bytes(data[at:at + this.length - 1])
            new = bytearray(old[:this.number_at] + _coded(this.number - want) + old[this.number_end:])
            new.append(_crc8(new))
            body = end - 2 - (at + this.length)
            # The frame's CRC-16 with another header before the same audio:
            # only the headers' own checksums differ, carried through the audio
            crc = ((data[end - 2] << 8) | data[end - 1]) ^ _through(
                _crc16(old + bytes([data[at + this.length - 1]])) ^ _crc16(new), body)
            yield bytes(new)
            yield bytes(data[at + this.length:end - 2])
            yield crc.to_bytes(2, "big")
            at, this = after, nxt

    return want * flac.blocksize / flac.rate, pieces()


_DSF_HEAD = 92                  # 'DSD ' (28) + 'fmt ' (52) + 'data' and its size (12)


def _dsf(head: bytes) -> tuple:
    """(channels, rate, bits a sample, samples a channel, bytes of a
    channel's block, bytes of audio) of a DSF file's first 92 bytes."""
    if (len(head) < _DSF_HEAD or head[:4] != b"DSD " or head[28:32] != b"fmt "
            or head[80:84] != b"data" or struct.unpack("<Q", head[32:40])[0] != 52):
        raise ValueError("not a DSF file of the plain layout")
    channels, rate, bits = struct.unpack("<III", head[52:64])
    samples, block = struct.unpack("<QI", head[64:76])
    audio = struct.unpack("<Q", head[84:92])[0] - 12
    if not (channels and rate and bits in (1, 8) and block):
        raise ValueError("a DSF header that names no format")
    return channels, rate, bits, samples, block, audio


def dsf_from(head: bytes, second: float) -> tuple:
    """(the second the stream truly begins at, its 92 header bytes, the
    file offset its audio begins at, how many bytes of it): a DSF file from
    the block that holds `second`. `head`: the file's first 92 bytes. The
    metadata chunk after the audio is not part of it. In a DSF every sample
    is a bit, whatever `bits a sample` says of their order in a byte."""
    channels, rate, _bits, samples, block, audio = _dsf(head)
    per_block = block * 8
    skip = int(second * rate) // per_block
    if skip * per_block >= samples:
        raise ValueError("the second lies past the stream's end")
    start = skip * block * channels
    left = audio - start
    out = bytearray(head[:_DSF_HEAD])
    out[12:20] = struct.pack("<Q", _DSF_HEAD + left)        # the whole stream's size
    out[20:28] = struct.pack("<Q", 0)                       # no metadata chunk
    out[64:72] = struct.pack("<Q", samples - skip * per_block)
    out[84:92] = struct.pack("<Q", 12 + left)
    return skip * per_block / rate, bytes(out), _DSF_HEAD + start, left


_WAV_HEAD = 44                  # RIFF (12) + 'fmt ' of 16 bytes (24) + 'data' and its size (8)


def _wav(head: bytes) -> tuple:
    """(format tag, channels, rate, bits a sample, bytes of data) of a plain
    WAV's first 44 bytes: `fmt ` of 16 bytes and `data` right after it,
    nothing between — the layout HQPlayer opens as a stream it cannot seek
    in (read 2026-12-01: a `fact` or `LIST` chunk before the data makes it
    skip them by a seek, "not seekable")."""
    if (len(head) < _WAV_HEAD or head[:4] != b"RIFF" or head[8:12] != b"WAVE" or head[12:16] != b"fmt "
            or struct.unpack("<I", head[16:20])[0] != 16 or head[36:40] != b"data"):
        raise ValueError("not a WAV of the plain layout")
    tag, channels, rate = struct.unpack("<HHI", head[20:28])
    bits = struct.unpack("<H", head[34:36])[0]
    if tag not in (1, 3) or not (channels and rate and bits in (16, 24, 32)):
        raise ValueError("a WAV header that names no plain PCM")
    return tag, channels, rate, bits, struct.unpack("<I", head[40:44])[0]


def wav_header(tag: int, channels: int, rate: int, bits: int, data_bytes: int) -> bytes:
    """The plain layout's 44 bytes for `data_bytes` of samples — tag 1
    integer PCM, 3 IEEE float."""
    frame = channels * bits // 8
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE" + b"fmt "
            + struct.pack("<IHHIIHH", 16, tag, channels, rate, rate * frame, frame, bits)
            + b"data" + struct.pack("<I", data_bytes))


def wav_from(head: bytes, second: float) -> tuple:
    """(the second the stream truly begins at, its 44 header bytes, the file
    offset its data begins at, how many bytes of it): a plain WAV from the
    frame that holds `second` — every frame its own, so to the sample."""
    tag, channels, rate, bits, size = _wav(head)
    frame = channels * bits // 8
    skip = int(second * rate)
    if skip * frame >= size:
        raise ValueError("the second lies past the stream's end")
    left = size - skip * frame
    return skip / rate, wav_header(tag, channels, rate, bits, left), _WAV_HEAD + skip * frame, left


def stream_format(head: bytes) -> Optional[tuple]:
    """What a stream is to the reader that decodes it, from its first bytes:
    ("flac", rate, channels, bits a sample), ("wav", rate, channels, bits) —
    the plain layout —, ("dsf", rate, channels), ("mp3",); None for any other
    or a head too short to say."""
    at = 0
    if head[:3] == b"ID3" and len(head) >= 10:
        for b in head[6:10]:
            at = (at << 7) | (b & 0x7F)
        at += 10
        if len(head) < at + 4:
            return None                     # a tag longer than the head: nothing to say from it
        if head[at:at + 4] != b"fLaC":
            return ("mp3",)                 # an ID3 tag before anything but a FLAC: an MP3's
    if head[at:at + 4] == b"fLaC":
        if len(head) < at + 26 or head[at + 4] & 0x7F != _STREAMINFO:
            return None
        packed = int.from_bytes(head[at + 18:at + 26], "big")
        return "flac", packed >> 44, ((packed >> 41) & 7) + 1, ((packed >> 36) & 0x1F) + 1
    if head[:4] == b"RIFF":
        try:
            _tag, channels, rate, bits, _size = _wav(head)
        except (ValueError, struct.error):
            return None
        return "wav", rate, channels, bits
    if head[:4] == b"DSD ":
        try:
            channels, rate, _bits, _samples, _block, _audio = _dsf(head)
        except (ValueError, struct.error):
            return None
        return "dsf", rate, channels
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return ("mp3",)
    return None

