"""The fingerprinter's self-test (backend/provenance.py fingerprinter): every
process runs fpcalc on the probe signal shipped in the tree and compares the
print with the release image's before it analyses anything. A failed fpcalc
or another print stops the analysis passes and the stream enrichment, and
the notices say so beside tools.missing.

Fake fpcalcs are shell scripts on a PATH of the test's own; the release
fpcalc's own run is the one test that needs the image."""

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


@pytest.fixture
def fake_fpcalc(tmp_path, monkeypatch):
    """A PATH with only a fake fpcalc on it, whose body the test writes;
    no verdict kept from another test."""
    monkeypatch.setattr(provenance, "_verdicts", {})
    monkeypatch.delenv("FPCALC", raising=False)
    tools = tmp_path / "bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")

    def write(body: str) -> Path:
        fpcalc = tools / "fpcalc"
        fpcalc.write_text("#!/bin/sh\n" + body + "\n")
        fpcalc.chmod(0o755)
        return fpcalc
    return write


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
    fake_fpcalc(f'[ "$1 $2 $3 $4" = "-plain -length 120 {provenance.PROBE}" ] || exit 9\n'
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
    decodes = tmp_path / "decodes"
    ffmpeg = tmp_path / "bin" / "ffmpeg"
    ffmpeg.write_text(f"#!/bin/sh\necho decode >> {decodes}\nexit 1\n")
    ffmpeg.chmod(0o755)
    fake_fpcalc(f'[ "$4" = "{provenance.PROBE}" ] && echo {reference} || echo AQAA_the_file')
    assert provenance.chromaprint_file("/music/a.flac") == "AQAA_the_file"
    fake_fpcalc("exit 3")
    assert provenance.chromaprint_file("/music/a.flac") is None
    assert not decodes.exists()             # refused before any decode, not after one


@shell
def test_the_fallback_decodes_only_the_window_fpcalc_reads(fake_fpcalc, tmp_path):
    """fpcalc reads its first FPCALC_SECONDS alone, so the WAV it is handed
    stops a margin past them: a whole file fpcalc cannot open (a .dff), the
    last track of a CUE image (no end) and a long one, while a short slice
    stays whole — one channel at 11 025 Hz, 2.8 MB at most. Measured: the
    same print as the whole WAV's (MAC-TOOLS-1)."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    calls = tmp_path / "calls"
    ffmpeg = tmp_path / "bin" / "ffmpeg"
    ffmpeg.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    ffmpeg.chmod(0o755)
    fake_fpcalc(f'[ "$4" = "{provenance.PROBE}" ] && echo {reference} && exit 0\n'
                'case "$4" in *.wav) echo AQAA_the_window ;; *) exit 2 ;; esac')
    for args in (("/music/a.dff",), ("/music/image.flac", 1500.0, None),
                 ("/music/image.flac", 600.0, 1000.0), ("/music/image.flac", 0.0, 90.5)):
        assert provenance.chromaprint_file(*args) == "AQAA_the_window"
    ran = [line.split() for line in calls.read_text().splitlines()]
    window = f"{provenance.material.FPCALC_SECONDS + provenance.DECODE_MARGIN_SECONDS:.6f}"
    # Each in the form fpcalc makes of its input itself: one channel at 11 025 Hz
    assert all(c[c.index("-t") + 2:-1] == list(provenance._CHROMAPRINT_INPUT) for c in ran)
    assert [(c[c.index("-ss") + 1] if "-ss" in c else None, c[c.index("-t") + 1]) for c in ran] == [
        (None, window), ("1500.000000", window), ("600.000000", window), ("0.000000", "90.500000")]


@shell
def test_a_launchers_fpcalc_reads_a_stream_only_as_the_nodes_own_decode(fake_fpcalc, tmp_path,
                                                                     monkeypatch):
    """A provider's bytes never reach the decoders inside a launcher's
    fpcalc (a static FFmpeg 4.4.1): the node's ffmpeg decodes fpcalc's
    window to one channel at 11 025 Hz, as fpcalc would. The image's fpcalc,
    on PATH, reads the spool's file where it lies (B-236 O2)."""
    reference = provenance.PROBE_REFERENCE.read_text(encoding="ascii").strip()
    calls, read = tmp_path / "calls", tmp_path / "read"
    ffmpeg = tmp_path / "bin" / "ffmpeg"
    ffmpeg.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    ffmpeg.chmod(0o755)
    fpcalc = fake_fpcalc(f'[ "$4" = "{provenance.PROBE}" ] && echo {reference} && exit 0\n'
                         f'echo "$4" >> {read}\necho AQAA_whatever_it_reads')
    spooled = tmp_path / "spool" / "track.audio"

    assert provenance.chromaprint_stream(str(spooled)) == "AQAA_whatever_it_reads"
    assert read.read_text().splitlines() == [str(spooled)] and not calls.exists()

    read.unlink()
    monkeypatch.setenv("FPCALC", str(fpcalc))
    assert provenance.chromaprint_stream(str(spooled)) == "AQAA_whatever_it_reads"
    (args,) = [line.split() for line in calls.read_text().splitlines()]
    window = f"{provenance.material.FPCALC_SECONDS + provenance.DECODE_MARGIN_SECONDS:.6f}"
    assert args[args.index("-i") + 1] == str(spooled) and "-ss" not in args
    assert args[args.index("-t"):] == ["-t", window, *provenance._CHROMAPRINT_INPUT, args[-1]]
    (printed,) = read.read_text().splitlines()
    assert printed == args[-1] and printed.endswith(".wav")      # never the spooled file
    assert not Path(printed).exists()


def test_the_probe_is_twelve_seconds_of_cd_audio_and_one_reference_line():
    soundfile = pytest.importorskip("soundfile")
    info = soundfile.info(str(provenance.PROBE))
    assert (info.samplerate, info.channels, info.subtype, round(info.duration, 3)) == (
        44100, 2, "PCM_16", 12.0)
    assert provenance.MIN_MATERIAL_SECONDS <= info.duration < 120   # under fpcalc's window
    lines = provenance.PROBE_REFERENCE.read_text(encoding="ascii").splitlines()
    assert len(lines) == 1 and lines[0].startswith("AQAA")


@pytest.mark.skipif(shutil.which("fpcalc") is None, reason="no fpcalc here (the image has it)")
def test_this_fpcalc_fingerprints_the_probe_as_the_release(monkeypatch):
    """Run in the release image (lab_suite) and in the arm64 image: the same
    print, which is what the reference was made from."""
    monkeypatch.setattr(provenance, "_verdicts", {})
    assert provenance.fingerprinter().state == "ok"
