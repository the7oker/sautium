"""The fingerprinter's self-test (backend/provenance.py fingerprinter): every
process runs fpcalc on the probe signal shipped in the tree and compares the
print with the release image's before it analyses anything. A failed fpcalc
or another print stops the analysis passes and the stream enrichment, and
the notices say so beside tools.missing.

Fake fpcalcs are shell scripts on a PATH of the test's own, beside a fake
ffprobe and ffmpeg: what the node's ffmpeg pipes to fpcalc is, here, the path
it was asked to decode. The release fpcalc's and ffmpeg's own runs are the
tests that need the image."""

import os
import shutil
import sys
import types
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import provenance  # noqa: E402

shell = pytest.mark.skipif(sys.platform == "win32", reason="fake fpcalcs are shell scripts")


def _tool(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def fake_fpcalc(tmp_path, monkeypatch):
    """A PATH with only a fake fpcalc on it, whose body the test writes —
    `$in` is what it read: the path it was named, or the one the fake ffmpeg
    beside it was asked to decode and piped to it — and no verdict kept from
    another test. The fake ffprobe says 16-bit samples; every ffmpeg run's
    arguments are a line of `decodes`."""
    monkeypatch.setattr(provenance, "_verdicts", {})
    monkeypatch.delenv("FPCALC", raising=False)
    tools = tmp_path / "bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    _tool(tools / "ffprobe", "echo s16")
    _tool(tools / "ffmpeg", f'echo "$@" >> {tmp_path / "decodes"}\n'
                            'while [ "$1" != -i ]; do shift; done\necho "$2"')

    def write(body: str) -> Path:
        return _tool(tools / "fpcalc", 'if [ "$4" = - ]; then read -r in; else in="$4"; fi\n' + body)
    return write


def _decodes(tmp_path) -> list:
    log = tmp_path / "decodes"
    return [line.split() for line in log.read_text().splitlines()] if log.exists() else []


@shell
def test_an_fpcalc_that_exits_3_after_printing_fails_and_analysis_refuses(fake_fpcalc):
    """Debian bookworm's fpcalc on any track under its 120 s window: a
    fingerprint printed, then an error and exit 3."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f"echo {reference}\necho 'ERROR: Error decoding audio frame (End of file)' >&2\nexit 3")
    verdict = provenance.fingerprinter()
    assert (verdict.state, verdict.detail) == (
        "failed", "exit 3: ERROR: Error decoding audio frame (End of file)")
    with pytest.raises(RuntimeError, match="fingerprint self-test: failed"):
        provenance.require_fingerprinter()


@shell
def test_an_fpcalc_that_prints_another_fingerprint_is_refused(fake_fpcalc):
    fake_fpcalc("echo AQAAZFMUJq0U4VaOkhRC_another")
    assert provenance.fingerprinter().state == "mismatch"
    with pytest.raises(RuntimeError, match="fingerprint self-test: mismatch"):
        provenance.require_fingerprinter()


@shell
def test_an_fpcalc_that_prints_nothing_fails(fake_fpcalc):
    fake_fpcalc("exit 0")
    assert provenance.fingerprinter() == provenance.Fingerprinter(
        "failed", provenance.fingerprinter().path, "no fingerprint printed")


@shell
def test_the_reference_passes_and_the_verdict_is_kept_per_fpcalc_found(fake_fpcalc, tmp_path,
                                                                      monkeypatch):
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    runs = tmp_path / "runs"
    fake_fpcalc(f'[ "$1 $2 $3 $4 $in" = "-plain -length 120 - {provenance.PROBE}" ] || exit 9\n'
                f"echo run >> {runs}\necho {reference}")
    assert provenance.fingerprinter().ok
    provenance.require_fingerprinter()
    assert runs.read_text().count("run") == 1          # asked twice, run once
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy(tmp_path / "bin" / "fpcalc", other / "fpcalc")
    monkeypatch.setenv("PATH", f"{other}:{os.environ['PATH']}")
    assert provenance.fingerprinter().path == str(other / "fpcalc")
    assert runs.read_text().count("run") == 2          # a new fpcalc is tested anew


@shell
def test_a_launchers_named_fpcalc_runs_alone_and_one_on_path_never_stands_in(fake_fpcalc, tmp_path,
                                                                           monkeypatch):
    """A launcher names the release's pinned fpcalc (backend.env's FPCALC):
    another on PATH — Homebrew's 1.6 printed most 16-bit files otherwise —
    never runs in its place, even one that passes the probe, and while the
    named one is not there the analysis refuses."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f"echo {reference}")
    pinned = tmp_path / "tree" / "fpcalc" / "bin" / "fpcalc"
    monkeypatch.setenv("FPCALC", str(pinned))
    assert provenance.fingerprinter() == provenance.Fingerprinter(
        "missing", None, f"the launcher's fpcalc ({pinned}) is not there yet: its next start downloads it")
    with pytest.raises(RuntimeError, match="fingerprint self-test: missing"):
        provenance.require_fingerprinter()
    pinned.parent.mkdir(parents=True)
    pinned.write_text(f"#!/bin/sh\necho {reference}\n")
    pinned.chmod(0o755)
    assert provenance.fingerprinter() == provenance.Fingerprinter("ok", str(pinned))


@shell
def test_no_fpcalc_is_missing_and_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(provenance, "_verdicts", {})
    monkeypatch.delenv("FPCALC", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert provenance.fingerprinter() == provenance.Fingerprinter(
        "missing", None, "fpcalc (Chromaprint) is not on PATH")
    with pytest.raises(RuntimeError, match="fingerprint self-test: missing"):
        provenance.require_fingerprinter()


@shell
def test_the_stream_enrichment_accepts_nothing_from_a_failing_fpcalc(fake_fpcalc, tmp_path):
    pytest.importorskip("numpy")
    from streaming import enrichment
    fake_fpcalc("exit 3")
    enricher = enrichment.PreviewEnricher(tmp_path)
    submitted = []
    writer = enricher._writer
    enricher._writer = types.SimpleNamespace(submit=lambda *a: submitted.append(a))
    track = str(uuid.uuid4())
    enricher.submit(track, b"stream", (60.0,), True, "youtube")
    assert submitted == []
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f"echo {reference}")                     # a passing fpcalc installed since
    enricher.submit(track, b"stream", (60.0,), True, "youtube")
    assert len(submitted) == 1
    enricher._writer = writer
    enricher.stop()


@shell
def test_a_print_a_decoder_moved_a_little_passes_and_one_moved_more_is_refused(fake_fpcalc,
                                                                            monkeypatch):
    """The comparison is the material rule's probe bound (material.matches_probe): the
    same item count, offset 0, at most one bit in a hundred — an FFmpeg that
    moves a print by a bit or so fingerprints the same material."""
    from desktop.p2p import material
    from tests.p2p.fingerprints import encode, flip
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    items = material.decode(reference)
    fake_fpcalc(f"echo {encode(flip(items, 0.005, 1))}")
    assert provenance.fingerprinter().ok
    monkeypatch.setattr(provenance, "_verdicts", {})
    fake_fpcalc(f"echo {encode(flip(items, 0.02, 1))}")
    assert provenance.fingerprinter().state == "mismatch"


@shell
def test_an_fpcalc_replaced_in_place_is_tested_anew(fake_fpcalc):
    """A package upgrade writes a new fpcalc where the old one was: the same
    path, another file."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f"echo {reference}")
    assert provenance.fingerprinter().ok
    fake_fpcalc("echo 'ERROR: Error decoding audio frame (End of file)' >&2\nexit 3")
    assert provenance.fingerprinter().state == "failed"


@shell
def test_a_file_is_refused_before_any_decode_while_the_fpcalc_fails(fake_fpcalc, tmp_path):
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f'[ "$in" = "{provenance.PROBE}" ] && echo {reference} || echo AQAA_the_file')
    assert provenance.chromaprint_file("/music/a.flac") == "AQAA_the_file"
    fake_fpcalc("exit 3")
    assert provenance.chromaprint_file("/music/a.flac") is None
    decoded = [c[c.index("-i") + 1] for c in _decodes(tmp_path)]
    # the new fpcalc's probe, and never the file again: refused before any decode, not after one
    assert decoded == [str(provenance.PROBE), "/music/a.flac", str(provenance.PROBE)]


@shell
@pytest.mark.parametrize("sample_format, codec", [
    ("s16", "pcm_s16le"), ("s16p", "pcm_s16le"), ("s32", "pcm_s32le"), ("fltp", "pcm_f32le"),
    ("flt", "pcm_f32le"), ("dblp", "pcm_f64le"), ("u8", "pcm_u8")])
def test_fpcalc_reads_the_decoders_own_samples_and_only_its_window(fake_fpcalc, tmp_path, sample_format,
                                                                   codec):
    """The node's ffmpeg hands fpcalc the decoder's own samples, at the
    source's rate and channels, in a WAV on a pipe — fpcalc's own resampler
    makes of them what it makes of the file (IMAGE-FFMPEG-1: 338 of 338 files
    exact). fpcalc reads its first FPCALC_SECONDS alone, so the decode stops
    a margin past them: a whole file, the last track of a CUE image (no end)
    and a long one, while a short slice stays whole."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    _tool(tmp_path / "bin" / "ffprobe", f"echo {sample_format}")
    fake_fpcalc(f'[ "$in" = "{provenance.PROBE}" ] && echo {reference} && exit 0\n'
                '[ "$4" = - ] && echo "AQAA_$in"')
    for args in (("/music/a.dff",), ("/music/image.flac", 1500.0, None),
                 ("/music/image.flac", 600.0, 1000.0), ("/music/image.flac", 0.0, 90.5)):
        assert provenance.chromaprint_file(*args) == f"AQAA_{args[0]}"
    ran = _decodes(tmp_path)[1:]                                          # after the probe's
    window = f"{provenance.material.FPCALC_SECONDS + provenance.DECODE_MARGIN_SECONDS:.6f}"
    assert all(c[:3] == ["-nostdin", "-v", "error"] for c in ran)
    assert all(c[c.index("-i") + 2:] == ["-map", "0:a:0", "-t", c[c.index("-t") + 1], "-c:a", codec, "-f",
                                         "wav", "-"] for c in ran)
    assert [(c[c.index("-ss") + 1] if "-ss" in c else None, c[c.index("-t") + 1]) for c in ran] == [
        (None, window), ("1500.000000", window), ("600.000000", window), ("0.000000", "90.500000")]


@shell
def test_audio_fpcalc_cannot_be_handed_is_no_print_and_no_decode(fake_fpcalc, tmp_path):
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f"echo {reference}")
    assert provenance.fingerprinter().ok
    _tool(tmp_path / "bin" / "ffprobe", "echo")                          # no audio stream
    assert provenance.chromaprint_file("/music/cover.flac") is None
    _tool(tmp_path / "bin" / "ffprobe", "echo 'No such file' >&2\nexit 1")
    assert provenance.chromaprint_file("/music/gone.flac") is None
    assert len(_decodes(tmp_path)) == 1                                  # the probe's alone


@shell
def test_a_launchers_fpcalc_reads_a_whole_file_itself_and_the_rest_as_the_nodes_decode(
        fake_fpcalc, tmp_path, monkeypatch):
    """A launcher's fpcalc (Chromaprint's own build, the one it names) reads
    an owned file where it lies, as the release image's did. A file it cannot
    open (a .dff), a CUE slice and a stream reach it only as the node's
    ffmpeg decodes them, so a provider's bytes never reach its decoders (a
    static FFmpeg 4.4.1 nobody keeps current, B-236 O2)."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    read = tmp_path / "read"
    fpcalc = fake_fpcalc(f'[ "$in" = "{provenance.PROBE}" ] && echo {reference} && exit 0\n'
                         f'echo "$4 $in" >> {read}\n'
                         'case "$in" in *.dff) [ "$4" = - ] || exit 2 ;; esac\necho AQAA_whatever_it_reads')
    monkeypatch.setenv("FPCALC", str(fpcalc))
    spooled = str(tmp_path / "spool" / "track.audio")
    assert provenance.chromaprint_file("/music/a.flac") == "AQAA_whatever_it_reads"
    assert provenance.chromaprint_file("/music/a.dff") == "AQAA_whatever_it_reads"
    assert provenance.chromaprint_file("/music/image.flac", 60.0, 300.0) == "AQAA_whatever_it_reads"
    assert provenance.chromaprint_stream(spooled) == "AQAA_whatever_it_reads"
    assert [line.split() for line in read.read_text().splitlines()] == [
        ["/music/a.flac", "/music/a.flac"], ["/music/a.dff", "/music/a.dff"], ["-", "/music/a.dff"],
        ["-", "/music/image.flac"], ["-", spooled]]
    assert [c[c.index("-i") + 1] for c in _decodes(tmp_path)] == ["/music/a.dff", "/music/image.flac", spooled]


@shell
def test_the_images_fpcalc_reads_every_input_as_the_nodes_decode(fake_fpcalc, tmp_path):
    """The image's fpcalc holds no decoder of a file's bytes: its probe, an
    owned file, a slice and a stream all reach it through the node's ffmpeg,
    on its stdin — no file is written for any of them."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    fake_fpcalc(f'[ "$4" = - ] || exit 2\n[ "$in" = "{provenance.PROBE}" ] && echo {reference} && exit 0\n'
                'echo "AQAA_$in"')
    spooled = str(tmp_path / "spool" / "track.audio")
    assert provenance.chromaprint_file("/music/a.flac") == "AQAA_/music/a.flac"
    assert provenance.chromaprint_file("/music/image.flac", 60.0, 300.0) == "AQAA_/music/image.flac"
    assert provenance.chromaprint_stream(spooled) == f"AQAA_{spooled}"
    assert [c[c.index("-i") + 1] for c in _decodes(tmp_path)] == [
        str(provenance.PROBE), "/music/a.flac", "/music/image.flac", spooled]


def test_the_images_fpcalc_decodes_each_pcm_the_node_hands_it_and_no_more():
    """fpcalc's FFmpeg in the image holds the PCM decoders of the WAV the node
    pipes to it (_PCM), and no other: a sample format the node could hand it
    and it could not read would be a file with no address."""
    import re
    stage = (BACKEND / "Dockerfile.mac").read_text(encoding="utf-8").split("FROM os AS fpcalc", 1)[1]
    decoders = re.search(r"--enable-decoder=(\S+)", stage).group(1).split(",")
    assert sorted(decoders) == sorted(set(provenance._PCM.values()))


def test_the_probe_is_twelve_seconds_of_cd_audio_and_one_reference_line():
    soundfile = pytest.importorskip("soundfile")
    info = soundfile.info(str(provenance.PROBE))
    assert (info.samplerate, info.channels, info.subtype, round(info.duration, 3)) == (
        44100, 2, "PCM_16", 12.0)
    assert provenance.MIN_MATERIAL_SECONDS <= info.duration < 120   # under fpcalc's window
    lines = provenance.PROBE_REFERENCE.read_text(encoding="ascii").splitlines()
    assert len(lines) == 1 and lines[0].startswith("AQAA")


needs_the_tools = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("fpcalc", "ffmpeg", "ffprobe")),
    reason="no fpcalc and ffmpeg here (the image has them)")


@needs_the_tools
def test_this_fpcalc_fingerprints_the_probe_as_the_release(monkeypatch):
    """Run in the release image (lab_suite) and in the arm64 image: the same
    print through the node's ffmpeg, which is what the reference was made
    from."""
    monkeypatch.setattr(provenance, "_verdicts", {})
    monkeypatch.delenv("FPCALC", raising=False)
    assert provenance.fingerprinter().state == "ok"


@needs_the_tools
def test_a_long_file_prints_though_its_decode_ends_on_the_broken_pipe(monkeypatch, tmp_path, caplog):
    """fpcalc stops reading at its window's end; the ffmpeg still writing then
    fails on the pipe (exit 224 here), and the print is fpcalc's. A file the
    node cannot read is no print, said."""
    import subprocess
    monkeypatch.setattr(provenance, "_verdicts", {})
    monkeypatch.delenv("FPCALC", raising=False)
    long = tmp_path / "long.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=200:c=pink:r=44100:a=0.3",
                    "-ac", "2", "-sample_fmt", "s16", "-c:a", "flac", str(long)], check=True, timeout=120)
    printed = provenance.chromaprint_file(str(long))
    assert printed and printed == provenance.chromaprint_file(str(long), 0.0, 125.0)
    assert len(provenance.material.decode(printed)) > 900         # 120 s of items, not a cut-short read
    assert provenance.chromaprint_file(str(tmp_path / "gone.flac")) is None
    assert "no fingerprint for" in caplog.text and "gone.flac" in caplog.text


@needs_the_tools
def test_a_slice_prints_through_an_ffprobe_that_ends_its_csv_line_with_a_comma(monkeypatch, tmp_path):
    """A slice of a DJ mix, one long MP3 with its cue sheet: its stream has a
    Replay Gain's side data, and FFmpeg builds of 2024 end the csv line of
    such a stream with a comma ("fltp,"). It read as a sample format nobody
    knows, and no slice had an address. (The image's ffmpeg writes no MP3 and
    its ffprobe no comma: that ffprobe is made here.)"""
    import subprocess
    mix = tmp_path / "mix.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=60:c=pink:r=44100:a=0.3",
                    "-ac", "2", "-sample_fmt", "s16", "-c:a", "flac", str(mix)], check=True, timeout=120)
    fpcalc = shutil.which("fpcalc")
    here = provenance._run_piped(fpcalc, str(mix), 10.0, 50.0)
    tools = tmp_path / "tools"
    tools.mkdir()
    _tool(tools / "ffprobe", f"""said=$({shutil.which("ffprobe")} "$@") || exit $?
case "$*" in *csv=*) echo "$said," ;; *) echo "$said" ;; esac
""")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    assert provenance._run_piped(fpcalc, str(mix), 10.0, 50.0) == here


@needs_the_tools
@pytest.mark.parametrize("written, printed", [
    ("head -c 7056044", False),     # 40 s of the window, then an error: fpcalc would print those 40 s
    ("cat", True),                   # the whole window and more: the error comes after fpcalc stopped reading
])
def test_a_decode_that_ends_in_an_error_short_of_fpcalcs_window_is_no_print(monkeypatch, tmp_path, caplog,
                                                                         written, printed):
    """An ffmpeg that ends in an error (a read error on a share, a kill)
    while fpcalc still reads its window would leave fpcalc the part it got
    and a print of it — another address than every other node's. That is
    no print, said with ffmpeg's words; an error after fpcalc stopped
    reading is no matter, the print fpcalc's."""
    import subprocess
    fpcalc = shutil.which("fpcalc")
    long, pcm = tmp_path / "long.flac", tmp_path / "long.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=200:c=pink:r=44100:a=0.3",
                    "-ac", "2", "-sample_fmt", "s16", "-c:a", "flac", str(long)], check=True, timeout=120)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(long), "-t", "125", "-c:a", "pcm_s16le", "-f", "wav",
                    str(pcm)], check=True, timeout=120)
    whole = provenance._run_piped(fpcalc, str(long))
    tools = tmp_path / "tools"
    tools.mkdir()
    _tool(tools / "ffprobe", "echo s16\n")
    _tool(tools / "ffmpeg", f"{written} {pcm}\necho 'read error' >&2\nexit 1\n")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    if printed:
        assert provenance._piped_print(fpcalc, str(long), None, None) == whole
    else:
        with pytest.raises(subprocess.CalledProcessError) as refused:
            provenance._run_piped(fpcalc, str(long))
        assert refused.value.cmd[0] == "ffmpeg" and refused.value.stderr == "read error"
        assert provenance._piped_print(fpcalc, str(long), None, None) is None
        assert "no fingerprint for" in caplog.text and ": ffmpeg exit 1: read error" in caplog.text
        assert "ffmpeg exit 1: ffmpeg" not in caplog.text


def test_whether_fpcalc_still_holds_the_pipe_is_asked_without_waiting():
    """A pipe still held takes the byte, or is full — never a wait, even on a
    reader that has stopped reading; a pipe nobody holds refuses it."""
    held_in, held_out = os.pipe()
    try:
        assert provenance._still_read(held_out)
        while True:                                       # filled to the brim, its reader reading nothing
            try:
                os.write(held_out, b"\0" * 65536)
            except BlockingIOError:
                break
        assert provenance._still_read(held_out)
    finally:
        os.close(held_in)
        os.close(held_out)
    gone_in, gone_out = os.pipe()
    os.close(gone_in)
    try:
        assert not provenance._still_read(gone_out)
    finally:
        os.close(gone_out)
