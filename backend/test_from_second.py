"""A lossless file from a second on, made of its own bytes (streaming/from_second.py): what ffmpeg — a decoder
that is not the module's own — decodes of it, with every frame's checksum checked, is the file's audio from the
frame that holds the second, sample for sample. Files made here by ffmpeg; no file of anyone's.

    python -m pytest test_from_second.py -q
"""
import struct
import subprocess

import pytest

from streaming import from_second

RATE = 44100


def _ffmpeg(*args, data=None) -> bytes:
    done = subprocess.run(["ffmpeg", "-v", "error", "-xerror", *args], input=data, capture_output=True)
    assert done.returncode == 0 and not done.stderr, done.stderr.decode(errors="replace")
    return done.stdout


def _pcm(flac: bytes) -> bytes:
    """`flac` decoded, each frame's CRC checked: an error there fails the decode."""
    return _ffmpeg("-err_detect", "crccheck+explode", "-f", "flac", "-i", "pipe:0", "-f", "s16le", "pipe:1",
                   data=flac)


@pytest.fixture(scope="module")
def noise(tmp_path_factory) -> bytes:
    """12 s of stereo noise — the two channels apart, so frames are large and 0xFFF8 turns up inside the audio —
    as ffmpeg writes a FLAC: no SEEKTABLE, 8 KB of padding, blocks of one size (4608 samples by FFmpeg 4.4, the
    source's 1024 by 9.1), a short last frame."""
    path = tmp_path_factory.mktemp("flac") / "noise.flac"
    _ffmpeg("-y", "-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:a=0.3:r=44100:seed=1",
            "-f", "lavfi", "-i", "anoisesrc=d=12:c=white:a=0.2:r=44100:seed=2",
            "-filter_complex", "[0:a][1:a]amerge=inputs=2", "-sample_fmt", "s16", "-c:a", "flac", str(path))
    return path.read_bytes()


def _with_seektable(flac: bytes) -> bytes:
    """`flac` with a SEEKTABLE of a point every 50 frames after STREAMINFO, as the reference encoder writes one."""
    layout = from_second._flac(flac)
    first = from_second._header(flac, layout.audio, len(flac))
    like = (flac[layout.audio + 2] & 0x0F, flac[layout.audio + 3] & 0x0E)
    points, at, head = [], layout.audio, first
    while at is not None:
        if head.number % 50 == 0:
            points.append(struct.pack(">QQH", head.number * layout.blocksize, at - layout.audio, layout.blocksize))
        at, head, _end = from_second._next(flac, at, head, like)
    table = b"".join(points)
    info = flac[4:4 + 4 + 34]
    return flac[:4] + info + bytes([3]) + len(table).to_bytes(3, "big") + table + flac[4 + 4 + 34:]


def _blocks(flac: bytes) -> list:
    return [kind for kind, _body in from_second._flac(flac).blocks]


@pytest.mark.parametrize("second", [0, 0.05, 3.3, 7, 11.95])
@pytest.mark.parametrize("table", [False, True])
def test_a_flac_from_a_second_decodes_to_the_files_own_samples_from_that_frame(noise, second, table):
    source = _with_seektable(noise) if table else noise
    whole = _pcm(source)
    assert whole == _pcm(noise) and (3 in _blocks(source)) is table
    at, pieces = from_second.flac_from(source, second)
    out = b"".join(pieces)
    # the frame that holds the second: its start, at most a block before it
    block = from_second._flac(noise).blocksize
    assert at <= second < at + block / RATE and round(at * RATE) % block == 0
    assert _pcm(out) == whole[round(at * RATE) * 4:]


def test_the_stream_says_what_is_left_and_is_consistent_in_itself(noise):
    at, pieces = from_second.flac_from(_with_seektable(noise), 7)
    out = b"".join(pieces)
    layout = from_second._flac(out)
    total = from_second._flac(noise).total
    assert layout.total == total - round(at * RATE)             # what is left, to the sample
    assert from_second.own_seconds(lambda o, n: out[o:o + n]) == pytest.approx(12 - at, abs=1 / RATE)
    info = dict(layout.blocks)[0]
    assert info[18:34] == bytes(16)                             # the MD5 was the whole file's: unknown now
    assert 3 not in _blocks(out) and 1 not in _blocks(out)      # no seek table, no padding
    assert 4 in _blocks(out)                                    # its tags stay
    first = from_second._header(out, layout.audio, len(out))
    assert first.number == 0                                    # numbered again from its own first frame


def test_the_audio_bytes_are_the_files_own(noise):
    """Nothing is encoded again: every frame's audio is the file's, byte for byte — only its number, and the
    two checksums that cover it, are written anew."""
    at, pieces = from_second.flac_from(noise, 7)
    parts = list(pieces)
    frames = parts[1:]
    assert len(frames) % 3 == 0
    bodies = frames[1::3]
    assert all(body in noise for body in bodies[:5] + bodies[-5:])
    assert sum(len(b) for b in bodies) > 0.98 * (len(noise) * (12 - at) / 12 - 9000)


def test_a_sync_code_inside_the_audio_is_no_frames_start(noise):
    layout = from_second._flac(noise)
    inside = noise.count(b"\xff\xf8", layout.audio)
    at, pieces = from_second.flac_from(noise, 0)
    frames = (len(list(pieces)) - 1) // 3
    assert frames == -(-layout.total // layout.blocksize)       # every frame, and no more
    assert inside > frames                                      # the fixture does hold such places


def test_a_second_past_the_end_and_a_file_that_is_no_such_flac_are_refused(noise):
    with pytest.raises(ValueError):
        from_second.flac_from(noise, 12.5)
    with pytest.raises(ValueError):
        from_second.flac_from(b"RIFF" + bytes(100), 1)
    variable = bytearray(noise)
    variable[8:10] = (16).to_bytes(2, "big")                    # STREAMINFO: a smaller minimum block size
    with pytest.raises(ValueError, match="variable"):
        from_second.flac_from(bytes(variable), 1)


def test_a_chain_of_frames_found_broken_ends_the_stream_there(noise):
    """A file damaged in its middle: the stream from a second before the damage holds the frames up to it —
    each proved by the next one's place and its own checksum — and ends."""
    broken = noise[:len(noise) // 2] + bytes(4000) + noise[len(noise) // 2 + 4000:]
    at, pieces = from_second.flac_from(broken, 3)
    pcm = _pcm(b"".join(pieces))
    whole = _pcm(noise)[round(at * RATE) * 4:]
    assert 0 < len(pcm) < len(whole) - 4 * RATE and whole[:len(pcm)] == pcm


def test_a_flacs_own_length_is_read_past_an_id3_tag(noise):
    tag = b"ID3\x04\x00\x00" + bytes([0, 0, 0x07, 0x68]) + bytes(1000)      # 1000 bytes, syncsafe
    tagged = tag + noise
    assert from_second.own_seconds(lambda o, n: tagged[o:o + n]) == pytest.approx(12.0, abs=1 / RATE)
    assert from_second.own_seconds(lambda o, n: b"ID3"[o:o + n]) is None
    assert from_second.own_seconds(lambda o, n: (b"OggS" + bytes(200))[o:o + n]) is None


def _dsf(seconds: int, channels: int = 2, rate: int = 2822400) -> bytes:
    """A DSF file of the plain layout: the three chunks, blocks of 4096 bytes a channel, each block filled with
    its own number, and an ID3 chunk after the audio."""
    samples = seconds * rate
    blocks = -(-samples // (4096 * 8))
    audio = b"".join(bytes([(b * channels + c) % 251]) * 4096 for b in range(blocks) for c in range(channels))
    meta = b"ID3" + bytes(61)
    head = (b"DSD " + struct.pack("<QQQ", 28, 92 + len(audio) + len(meta), 92 + len(audio))
            + b"fmt " + struct.pack("<QIIIIIIQII", 52, 1, 0, 2, channels, rate, 1, samples, 4096, 0)
            + b"data" + struct.pack("<Q", 12 + len(audio)))
    assert len(head) == 92
    return head + audio + meta


def test_a_dsf_from_a_second_is_its_blocks_from_the_one_that_holds_it():
    source = _dsf(4)
    at, head, offset, count = from_second.dsf_from(source[:92], 2.5)
    per_block = 4096 * 8
    skipped = int(2.5 * 2822400) // per_block
    assert at == skipped * per_block / 2822400 and at <= 2.5 < at + per_block / 2822400
    assert offset == 92 + skipped * 4096 * 2
    out = head + source[offset:offset + count]
    assert out[92:] == source[offset:-64] and source[offset] == (skipped * 2) % 251     # to the audio's end
    assert struct.unpack("<Q", out[12:20])[0] == len(out) and struct.unpack("<Q", out[20:28])[0] == 0
    assert struct.unpack("<Q", out[64:72])[0] == 4 * 2822400 - skipped * per_block
    assert from_second.own_seconds(lambda o, n: out[o:o + n]) == pytest.approx(4 - at)
    assert from_second.own_seconds(lambda o, n: source[o:o + n]) == 4.0


def test_a_dsf_past_its_end_or_of_another_layout_is_refused():
    source = _dsf(2)
    with pytest.raises(ValueError):
        from_second.dsf_from(source[:92], 2.5)
    with pytest.raises(ValueError):
        from_second.dsf_from(b"FRM8" + source[4:92], 1)         # a DFF file's first word
    assert from_second.own_seconds(lambda o, n: (b"DSD " + bytes(88))[o:o + n]) is None


@pytest.mark.parametrize("behind", [b"TAG" + bytes(125), bytes(4096), b"APETAGEX" + bytes(24) + b"TAG" + bytes(125)])
def test_what_a_writer_left_behind_the_audio_is_no_part_of_the_last_frame(noise, behind):
    """An ID3v1 or APE tag, or padding, after the last frame: the stream from a second ends with that frame,
    whole and under its own checksum."""
    at, pieces = from_second.flac_from(noise + behind, 7)
    out = b"".join(pieces)
    assert _pcm(out) == _pcm(noise)[round(at * RATE) * 4:]
    assert out[-64:-2] == noise[-64:-2]                         # its audio's end, then its own CRC-16


def test_a_file_is_read_through_windows_as_its_bytes_are(noise, tmp_path):
    path = tmp_path / "noise.flac"
    path.write_bytes(noise)
    with open(path, "rb") as f:
        data = from_second.Windowed(f)
        assert len(data) == len(noise) and data[5] == noise[5] and data[100:400000] == noise[100:400000]
        assert data.find(b"\xff\xf8", 5000, len(noise)) == noise.find(b"\xff\xf8", 5000)
        assert data.find(b"no such bytes", 0, len(noise)) == -1
        at, pieces = from_second.flac_from(data, 7)
        assert b"".join(pieces) == b"".join(from_second.flac_from(noise, 7)[1])


def test_a_file_cut_short_under_its_stream_ends_it_with_an_error(noise, tmp_path):
    """Written over while it is served: a read that comes back short is an error the stream ends on — never a
    search that runs on for good, nor frames served cut."""
    path = tmp_path / "noise.flac"
    path.write_bytes(noise)
    with open(path, "rb") as f:
        data = from_second.Windowed(f)
        at, pieces = from_second.flac_from(data, 1)
        next(pieces)
        with open(path, "r+b") as other:
            other.truncate(len(noise) // 3)
        with pytest.raises(OSError):
            for _ in pieces:
                pass



def _plain_wav(seconds: float, tag: int = 3, channels: int = 2, rate: int = RATE) -> bytes:
    """A plain WAV of `seconds`, each frame's samples its own index (to find where a cut begins)."""
    frames = int(seconds * rate)
    fmt = "<f" if tag == 3 else "<i"
    data = b"".join(struct.pack(fmt, float(i) if tag == 3 else i) * channels for i in range(frames))
    return from_second.wav_header(tag, channels, rate, 32, len(data)) + data


@pytest.mark.parametrize("tag", [3, 1])
def test_a_plain_wav_from_a_second_is_its_own_frames_from_that_one(tag):
    source = _plain_wav(3, tag)
    at, header, offset, count = from_second.wav_from(source[:44], 1.5)
    out = header + source[offset:offset + count]
    assert at == 1.5 and out[44:] == source[44 + round(1.5 * RATE) * 8:]
    assert from_second.stream_format(out[:44]) == ("wav", RATE, 2, 32)
    assert from_second.own_seconds(lambda o, n: out[o:o + n]) == pytest.approx(1.5)
    assert struct.unpack("<I", out[4:8])[0] == len(out) - 8 and struct.unpack("<I", out[40:44])[0] == count
    with pytest.raises(ValueError):
        from_second.wav_from(source[:44], 3)


def test_a_wav_that_is_not_of_the_plain_layout_is_not_begun_at_a_second():
    source = bytearray(_plain_wav(1))
    source[16:20] = struct.pack("<I", 18)                       # an fmt of 18 bytes: a cbSize, what ffmpeg writes
    with pytest.raises(ValueError):
        from_second.wav_from(bytes(source[:44]), 0.5)
    assert from_second.stream_format(bytes(source[:64])) is None


def test_what_a_stream_is_to_the_reader_that_decodes_it(noise):
    assert from_second.stream_format(noise[:64]) == ("flac", RATE, 2, 16)
    tagged = b"ID3\x04\x00\x00" + bytes([0, 0, 0, 10]) + bytes(10) + noise[:64]
    assert from_second.stream_format(tagged) == ("flac", RATE, 2, 16)
    assert from_second.stream_format(b"ID3\x04\x00\x00" + bytes([0, 0, 0, 10]) + bytes(10) + b"\xff\xfb\x90\x64") == ("mp3",)
    assert from_second.stream_format(b"ID3\x04\x00\x00" + bytes([0, 0, 0x7f, 0x7f])) is None      # a tag past the head
    assert from_second.stream_format(b"\xff\xfb\x90\x64" + bytes(60)) == ("mp3",)
    assert from_second.stream_format(_dsf(1)[:92]) == ("dsf", 2822400, 2)
    assert from_second.stream_format(b"OggS" + bytes(60)) is None
