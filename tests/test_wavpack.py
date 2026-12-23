"""A WavPack header as the scan reads it (backend/wavpack.py, B-572): a rate
of no standard index — 352.8 and 384 kHz, named in a sub-block of the block —
which mutagen 1.48.1 raises on, and one channel as a number. The files are
the suite's own tones with the header's words changed."""

import io
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("mutagen")

import mutagen.wavpack  # noqa: E402
from wavpack import WavPack, WavPackHeaderError, WavPackInfo  # noqa: E402

AUDIO = Path(__file__).resolve().parent / "fixtures" / "audio"
_RATE_INDEX = 0xF << 23


def blocks(data: bytes):
    """(offset, size past the first eight bytes, flags) of each block."""
    at = 0
    while data[at:at + 4] == b"wvpk":
        size, = struct.unpack_from("<I", data, at + 4)
        yield at, size, struct.unpack_from("<I", data, at + 24)[0]
        at += size + 8


def at_rate(data: bytes, rate: int, *, size: int = 3, large: bool = False) -> bytes:
    """`data` with every block saying `rate` the way WavPack says one of no
    standard index: index 15, and the rate in a sub-block (0x27) — after the
    block's others, its size in one byte or (`large`) three."""
    out = b""
    for at, length, flags in blocks(data):
        value = rate.to_bytes(size, "little") + b"\0" * (size % 2)
        words = len(value) // 2
        kind = 0x27 | (0x40 if size % 2 else 0) | (0x80 if large else 0)
        named = bytes([kind, words]) + (b"\0\0" if large else b"") + value
        head = bytearray(data[at:at + 32])
        struct.pack_into("<I", head, 4, length + len(named))
        struct.pack_into("<I", head, 24, flags | _RATE_INDEX)
        out += bytes(head) + data[at + 32:at + 8 + length] + named
    return out


def info(data: bytes) -> WavPackInfo:
    return WavPackInfo(io.BytesIO(data))


@pytest.mark.parametrize("rate,size,large", [(352800, 3, False), (384000, 3, True), (705600, 4, False)])
def test_a_rate_no_index_names_is_read_from_its_sub_block(rate, size, large):
    whole = (AUDIO / "stereo.wv").read_bytes()
    data = at_rate(whole, rate, size=size, large=large)
    with pytest.raises(IndexError):             # why the file never came in; gone, this module is
        mutagen.wavpack.WavPackInfo(io.BytesIO(data))
    was, now = info(whole), info(data)
    assert now.sample_rate == rate
    assert now.length == pytest.approx(was.length * 44100 / rate)
    assert (now.channels, now.bits_per_sample) == (2, 16)


def test_the_file_made_so_is_wavpack_to_ffmpeg_too(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    path = tmp_path / "a.wv"
    path.write_bytes(at_rate((AUDIO / "stereo.wv").read_bytes(), 352800))
    said = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path), "-f", "null", "-"],
                          capture_output=True, text=True)
    assert said.returncode == 0 and "wavpack, 352800 Hz, stereo" in said.stderr


def test_a_rate_of_the_table_reads_as_mutagen_reads_it():
    for name in ("stereo.wv", "tone.wv"):
        data = (AUDIO / name).read_bytes()
        theirs, ours = mutagen.wavpack.WavPackInfo(io.BytesIO(data)), info(data)
        for key in ("sample_rate", "bits_per_sample", "length", "version"):
            assert getattr(ours, key) == getattr(theirs, key), (name, key)
    assert info((AUDIO / "tone.wv").read_bytes()).channels == 1
    assert type(info((AUDIO / "tone.wv").read_bytes()).channels) is int       # mutagen's is True


def test_a_length_the_header_does_not_say_is_counted_by_the_blocks():
    data = bytearray(at_rate((AUDIO / "tone.wv").read_bytes(), 352800))
    whole = info(bytes(data)).length
    assert len(list(blocks(bytes(data)))) > 1
    struct.pack_into("<I", data, 12, 0xFFFFFFFF)
    assert info(bytes(data)).length == whole


@pytest.mark.parametrize("cut", [
    lambda d: b"",                                       # nothing yet
    lambda d: d[:20],                                    # half a header
    lambda d: b"RIFF" + d[4:],                           # another container
    lambda d: struct.pack("<4sI", b"wvpk", 24) + d[8:32],     # index 15 and no sub-block at all
    lambda d: d[:40],                                    # cut before the rate
])
def test_what_names_no_rate_is_refused_as_any_damaged_file_is(cut):
    data = at_rate((AUDIO / "stereo.wv").read_bytes(), 352800)
    with pytest.raises(WavPackHeaderError):
        info(cut(data))


def test_the_tags_are_mutagens(tmp_path):
    from mutagen.apev2 import APEv2
    path = tmp_path / "a.wv"
    path.write_bytes(at_rate((AUDIO / "stereo.wv").read_bytes(), 352800))
    tags = APEv2()
    tags["Title"] = "Prelude"
    tags.save(path)
    read = WavPack(path)
    assert (str(read.tags["Title"]), read.info.sample_rate) == ("Prelude", 352800)
