"""A WavPack file's header, read here; its tags by mutagen.

A WavPack block names its sample rate by an index into fifteen standard
rates. Index 15 says the rate is none of them and stands in a sub-block of
the block (ID_SAMPLE_RATE) — 352.8 and 384 kHz, the DXD masters. mutagen
(1.48.1, the newest on 2026-12-23) looks index 15 up in its table of fifteen
and raises, so such a file never reached the library (B-572). It also names
one channel `True`, which PostgreSQL takes for no integer.
"""

import struct

from mutagen import StreamInfo
from mutagen.wavpack import RATES, WavPack as _MutagenWavPack, WavPackHeaderError

# The block's header: `wvpk`, its size past these 8 bytes, version, the two
# high bytes of what follows, the file's samples, the block's first sample
# and its samples, flags, crc
_HEADER = struct.Struct("<4sIH2xIIII4x")
_MONO, _RATE_SHIFT, _DSD = 0x4, 23, 1 << 31
_RATE_IN_SUB_BLOCK = 15
_SAMPLES_UNKNOWN = 0xFFFFFFFF
# A sub-block's id byte: which it is, whether its size takes three bytes, and
# whether its last byte only fills the 16-bit word
_ID_SAMPLE_RATE, _ID_MASK, _LARGE, _ODD = 0x27, 0x3F, 0x80, 0x40


def _header(fileobj):
    raw = fileobj.read(_HEADER.size)
    if len(raw) != _HEADER.size or raw[:4] != b"wvpk":
        raise WavPackHeaderError(f"not a WavPack header: {raw[:4]!r}")
    return _HEADER.unpack(raw)


def _named_rate(block: bytes) -> int:
    """The rate the sub-block names (little-endian, three bytes or four)."""
    at = 0
    while at + 2 <= len(block):
        kind, words = block[at], block[at + 1]
        at += 2
        if kind & _LARGE:
            words |= int.from_bytes(block[at:at + 2], "little") << 8
            at += 2
        value = block[at:at + words * 2]
        at += words * 2
        if kind & _ID_MASK == _ID_SAMPLE_RATE:
            rate = int.from_bytes(value[:-1] if kind & _ODD else value, "little")
            if rate:
                return rate
    raise WavPackHeaderError("the header names no sample rate")


class WavPackInfo(StreamInfo):
    """What mutagen's own says of a file whose rate it knows, but `channels`
    a number."""

    def __init__(self, fileobj):
        size, version, total, first, samples, flags = _header(fileobj)[1:]
        after = fileobj.tell()
        index = flags >> _RATE_SHIFT & 0xF
        if index == _RATE_IN_SUB_BLOCK:
            self.sample_rate = _named_rate(fileobj.read(size + 8 - _HEADER.size))
            fileobj.seek(after)
        else:
            self.sample_rate = RATES[index]
        self.version = version
        self.channels = 1 if flags & _MONO else 2
        self.bits_per_sample = ((flags & 3) + 1) * 8
        if flags & _DSD:            # DSD64's multiplier, as mutagen reads every one
            self.sample_rate *= 4
            self.bits_per_sample = 1
        if total == _SAMPLES_UNKNOWN or first:
            # written to a pipe, or cut from a longer file: the blocks are counted
            total = samples
            while True:
                fileobj.seek(size + 8 - _HEADER.size, 1)
                try:
                    size, _version, _total, _first, samples, _flags = _header(fileobj)[1:]
                except WavPackHeaderError:
                    break
                total += samples
        self.length = total / self.sample_rate

    def pprint(self):
        return f"WavPack, {self.length:.2f} seconds, {self.sample_rate} Hz"


class WavPack(_MutagenWavPack):
    _Info = WavPackInfo
