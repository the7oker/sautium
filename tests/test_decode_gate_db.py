"""The analysis passes take only the whole file as it was read (LIBRARY-WATCH
M6, 2026-11-17). A FLAC caught mid-copy — cut short, or full-sized with a
zero tail, as Windows' CopyFileEx gives a copy its final size at once —
declares its whole length in STREAMINFO, reads every tag, and ffmpeg decodes
the part that is there with exit code 0: before this, the sonic pass saved
and the notary sealed an analysis of 40 % of the track under the material
declaration of the whole.

The decode must reach the length the header declares (audio_analysis.
check_whole), and the file's stat must stay the one its row recorded through
the decode and to the save (decode_as_read, still_as_read). A refused file is
marked with its reason and left out of both queues until a read clears the
mark (UNREAD-FILES-1: so is one the decoder or the fingerprint cannot read).
Short, not decoded or with no fingerprint is said of a file only after the
same failure twice, with nothing else at fault in between. The decoder's
tests use the real ffmpeg; the passes' run on the module's scratch
database with test_analysis_passes_db's fakes."""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
for p in (REPO, BACKEND):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

np = pytest.importorskip("numpy")

import audio_analysis  # noqa: E402
import embeddings  # noqa: E402
import provenance  # noqa: E402
from file_stat import stat_of  # noqa: E402
from tests.test_analysis_passes_db import (_REAL_LOAD_AUDIO, FP, _file, _queued, _records, _track, cur,  # noqa: E402,F401
                                           models, prints)


def _flac(path: Path, seconds: int = 60) -> bytes:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-ar", "44100", "-sample_fmt", "s16", str(path)], check=True)
    return path.read_bytes()


needs_ffmpeg = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode,
                                  reason="no ffmpeg")


@needs_ffmpeg
@pytest.mark.parametrize("caught", ["cut", "zero tail"])
def test_a_flac_caught_mid_copy_decodes_short_and_is_refused(tmp_path, caught):
    whole = _flac(tmp_path / "whole.flac")
    part = whole[: int(len(whole) * 0.4)]
    if caught == "zero tail":
        part += b"\0" * (len(whole) - len(part))
    mid = tmp_path / "mid.flac"
    mid.write_bytes(part)
    with pytest.raises(audio_analysis.ShortDecode):
        audio_analysis.load_full_track_48k(str(mid), duration_seconds=60.0)
    audio = audio_analysis.load_full_track_48k(str(tmp_path / "whole.flac"), duration_seconds=60.0)
    assert len(audio) / audio_analysis.DECODE_SR == pytest.approx(60.0, abs=0.05)


def test_an_mp3_s_estimated_length_is_no_gate():
    audio_analysis.check_whole(10.0, "/music/a.mp3", 60.0)
    with pytest.raises(audio_analysis.ShortDecode):
        audio_analysis.check_whole(10.0, "/music/a.flac", 60.0)
    audio_analysis.check_whole(59.2, "/music/a.flac", 60.0)      # a dropped frame, AAC priming


def _refused(cur, media_file):
    cur.execute("SELECT unread::text FROM media_files WHERE id = %s", (media_file,))
    return cur.fetchone()[0]


@pytest.fixture
def nothing_else_at_fault(monkeypatch):
    """The tools read the shipped signal, on a machine that has none too."""
    monkeypatch.setattr(provenance, "reads_the_probe", lambda: True)


def _short_decode_of(monkeypatch, name):
    real = embeddings.AudioEmbeddingGenerator._load_audio

    def load(self, path, *a):
        if path.endswith(name):
            raise audio_analysis.ShortDecode(f"{path} decodes to 24.0 s of the 60.0 s its header declares")
        return real(self, path, *a)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", load)


def test_a_short_decode_saves_nothing_and_waits_for_the_file_s_next_read(cur, prints, models, nothing_else_at_fault,
                                                                          monkeypatch, tmp_path):
    _path, track, mf = _real_file(cur, tmp_path, "a.flac")
    prints["/music/a.flac"] = FP
    _short_decode_of(monkeypatch, "a.flac")

    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert _records(cur, track) == {}
    assert _refused(cur, mf)
    # the print it registered was of bytes that are not the file's (review 2, M-A)
    cur.execute("SELECT count(*) FROM analysis_sources WHERE media_file_id = %s", (mf,))
    assert cur.fetchone() == (0,)
    # out of both queues: no later pass decodes it again for nothing
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    models.calls.clear()
    assert models.sonic([uuid.UUID(track)])["processed"] == 0
    assert models.instruments([uuid.UUID(track)])["processed"] == 0
    assert not [c for c in models.calls if "decode" in c[0]]

    cur.execute("UPDATE media_files SET unread = NULL, unread_rev = NULL WHERE id = %s", (mf,))   # a read
    assert _queued(track) == {"embeddings": True, "features": True, "instruments": True}


def test_the_instrument_pass_refuses_a_short_decode_alike(cur, prints, models, nothing_else_at_fault, monkeypatch,
                                                          tmp_path):
    _path, track, mf = _real_file(cur, tmp_path, "a.flac")
    prints["/music/a.flac"] = FP
    models.sonic([uuid.UUID(track)])

    def short(*a, **kw):
        raise audio_analysis.ShortDecode("cut short")
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", short)
    stats = models.instruments([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert "instruments" not in _records(cur, track)
    assert _refused(cur, mf)


def _real_file(cur, tmp_path, name="b.flac"):
    path = tmp_path / name
    path.write_bytes(b"fLaC" + b"\0" * 4096)
    st = stat_of(str(path))
    track = _track(cur)
    mf = _file(cur, track, str(path))
    cur.execute("UPDATE media_files SET file_size_bytes = %s, stat_mtime_ns = %s, stat_ctime_ns = %s "
                "WHERE id = %s", (st.size, st.mtime_ns, st.ctime_ns, mf))
    return path, track, mf


def test_a_file_written_under_its_decode_is_not_saved(cur, prints, models, monkeypatch, tmp_path):
    path, track, mf = _real_file(cur, tmp_path)
    prints["/music/b.flac"] = FP
    real = embeddings.AudioEmbeddingGenerator._load_audio

    def load(self, p, *a):
        with open(p, "ab") as f:          # the copy goes on while it is decoded
            f.write(b"more")
        return real(self, p, *a)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", load)

    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert _records(cur, track) == {}
    assert _refused(cur, mf)


def test_a_file_changed_since_its_read_is_not_decoded_as_it(cur, prints, models, tmp_path):
    path, track, mf = _real_file(cur, tmp_path)
    prints["/music/b.flac"] = FP
    with open(path, "ab") as f:            # re-tagged; the scan has not read it again yet
        f.write(b"tag")
    os.utime(path, ns=(0, 0))
    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert _refused(cur, mf)


def test_a_read_between_the_decode_and_the_save_wins(cur, prints, models, monkeypatch, tmp_path):
    """The scan read the file again while it was decoded: that version is
    the catalogue's, and pending — the decoded one is not saved, and the
    re-read's version is not marked."""
    path, track, mf = _real_file(cur, tmp_path)
    prints["/music/b.flac"] = FP
    real = embeddings.AudioEmbeddingGenerator._load_audio

    def load(self, p, *a):
        cur.execute("UPDATE media_files SET stat_mtime_ns = stat_mtime_ns + 1 WHERE id = %s", (mf,))
        return real(self, p, *a)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", load)

    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert _records(cur, track) == {}
    assert not _refused(cur, mf)


def test_a_file_a_read_gave_to_another_track_is_not_saved_under_the_first(
        cur, prints, models, monkeypatch, tmp_path):
    """The bytes are the same — a title MusicBrainz corrected: its source went
    with the file, and the records of the track left behind would have none."""
    path, track, mf = _real_file(cur, tmp_path)
    prints["/music/b.flac"] = FP
    other = _track(cur, "another")
    real = embeddings.AudioEmbeddingGenerator._load_audio

    def load(self, p, *a):
        cur.execute("UPDATE media_files SET track_id = %s WHERE id = %s", (other, mf))
        return real(self, p, *a)
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", load)

    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"]) == (1, 0)
    assert _records(cur, track) == {} and _records(cur, other) == {}
    assert not _refused(cur, mf)


def test_a_stat_that_fails_is_a_failed_decode_not_a_refusal(cur, prints, models, monkeypatch, tmp_path):
    """A mount's hiccup under the decode is no change of the file: nothing
    is marked, and the next pass tries again (review round 1, M5)."""
    path, track, mf = _real_file(cur, tmp_path)
    prints["/music/b.flac"] = FP
    calls = []
    real = audio_analysis.stat_of

    def flaky(p):
        calls.append(p)
        if len(calls) == 2:
            raise OSError(5, "Input/output error")
        return real(p)
    monkeypatch.setattr(audio_analysis, "stat_of", flaky)
    stats = models.sonic([uuid.UUID(track)])
    assert (stats["refused"], stats["success"], stats["failed"]) == (0, 0, 1)
    assert not _refused(cur, mf)


def test_the_instrument_pass_drops_the_print_it_registered_of_a_refused_file(
        cur, prints, models, nothing_else_at_fault, monkeypatch, tmp_path):
    """Its registrations, made before the decode, are of a file the refusal
    says is not as read (review round 3, M1)."""
    _path, track, mf = _real_file(cur, tmp_path, "a.flac")
    prints["/music/a.flac"] = FP

    def short(*a, **kw):
        raise audio_analysis.ShortDecode("cut short")
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", short)
    stats = models.instruments([uuid.UUID(track)])
    assert stats["refused"] == 1
    cur.execute("SELECT count(*) FROM analysis_sources WHERE media_file_id = %s", (mf,))
    assert cur.fetchone() == (0,)


# -- UNREAD-FILES-1: a file whose own fault it is, told from everything else ---

_REAL_DECODE = audio_analysis.load_full_track_48k
needs_tools = pytest.mark.skipif(subprocess.run(["which", "ffmpeg", "fpcalc"], capture_output=True).returncode,
                                 reason="no ffmpeg or no fpcalc")
PASSES = ("sonic", "instruments")


@pytest.fixture
def tools(cur, models, monkeypatch):
    """The passes with their real decode and the real fingerprint; the models
    alone are stand-ins."""
    monkeypatch.setattr(embeddings.AudioEmbeddingGenerator, "_load_audio", _REAL_LOAD_AUDIO)
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", _REAL_DECODE)
    return models


def _catalogued(cur, path: Path, seconds=60, track=None, **kw):
    st = stat_of(str(path))
    track = track or _track(cur)
    mf = _file(cur, track, str(path), duration=seconds, **kw)
    cur.execute("UPDATE media_files SET file_size_bytes = %s, stat_mtime_ns = %s, stat_ctime_ns = %s "
                "WHERE id = %s", (st.size, st.mtime_ns, st.ctime_ns, mf))
    return track, mf


def _damaged(folder: Path, kind: str) -> Path:
    if kind == "zeros":
        path = folder / "zeros.mp3"
        path.write_bytes(b"\0" * 400_000)
    elif kind == "empty":
        path = folder / "empty.mp3"
        path.write_bytes(b"")
    elif kind == "cut":
        path = folder / "cut.flac"
        whole = _flac(path)
        path.write_bytes(whole[: int(len(whole) * 0.4)])
    else:                       # it decodes, and a second of sound makes no fingerprint
        path = folder / "brief.flac"
        _flac(path, seconds=1)
    return path


@needs_tools
@pytest.mark.parametrize("which", PASSES)
@pytest.mark.parametrize("kind, reason", [("zeros", "no_decode"), ("empty", "no_decode"), ("cut", "short"),
                                          ("brief", "no_address")])
def test_a_file_at_fault_says_why_and_its_tracks_other_file_is_read(cur, tools, tmp_path, which, kind, reason):
    """The reason on its row, out of the queues for good, and the track
    analysed from the lesser copy it also has — before, each run failed on the
    same file and the good copy was never read."""
    # the brief one's length was never told, or it would be out of the queue for it
    track, bad = _catalogued(cur, _damaged(tmp_path, kind), seconds=None if kind == "brief" else 60)
    stats = getattr(tools, which)([uuid.UUID(track)])
    assert (stats["refused"], stats["failed"], stats["success"]) == (1, 0, 0)
    assert _refused(cur, bad) == reason
    assert _queued(track) == {"embeddings": False, "features": False, "instruments": False}
    assert getattr(tools, which)([uuid.UUID(track)])["processed"] == 0

    cur.execute("UPDATE media_files SET unread = NULL, unread_rev = NULL WHERE id = %s", (bad,))
    (tmp_path / "whole").mkdir()
    _flac(tmp_path / "whole" / "a.flac")
    _t, good = _catalogued(cur, tmp_path / "whole" / "a.flac", track=track, bit_depth=8, source=False)
    getattr(tools, which)([uuid.UUID(track)])
    cur.execute("SELECT id FROM media_files WHERE track_id = %s AND is_analysis_source", (track,))
    assert cur.fetchone() == (good,)
    stats = getattr(tools, which)([uuid.UUID(track)])
    assert (stats["success"], stats["refused"], stats["failed"]) == (1, 0, 0)
    assert _refused(cur, good) is None and _refused(cur, bad) == reason


def _killed(m, path):
    def killed(*a, **kw):
        raise subprocess.CalledProcessError(-9, ["ffmpeg"], stderr="")
    m.setattr(audio_analysis, "load_full_track_48k", killed)
    m.setattr(embeddings, "load_full_track_48k", killed)


def _past_its_deadline(m, path):
    def slow(*a, **kw):
        raise subprocess.TimeoutExpired(["ffmpeg"], 600)
    m.setattr(audio_analysis, "load_full_track_48k", slow)
    m.setattr(embeddings, "load_full_track_48k", slow)


def _no_memory(m, path):
    def full(*a, **kw):
        raise subprocess.CalledProcessError(1, ["ffmpeg"], stderr="pipe:1: Cannot allocate memory")
    m.setattr(audio_analysis, "load_full_track_48k", full)
    m.setattr(embeddings, "load_full_track_48k", full)


def _tools_that_read_nothing(m, path):
    m.setattr(provenance, "reads_the_probe", lambda: False)


def _a_disk_that_reads_badly(m, path):
    import builtins
    real = builtins.open

    def failing(file, *a, **kw):
        if str(file).endswith(path.name):
            raise OSError(5, "Input/output error")
        return real(file, *a, **kw)
    m.setattr(audio_analysis, "open", failing, raising=False)


def _the_disk_is_out(m, path):
    path.parent.rename(path.parent.with_name("unplugged"))


def _told_to_stop(m, path):
    def stopped(*a, **kw):
        raise subprocess.CalledProcessError(255, ["ffmpeg"], stderr="")
    m.setattr(audio_analysis, "load_full_track_48k", stopped)
    m.setattr(embeddings, "load_full_track_48k", stopped)


@needs_tools
@pytest.mark.parametrize("which", PASSES)
@pytest.mark.parametrize("fault, kind", [
    (_killed, "zeros"), (_told_to_stop, "zeros"), (_past_its_deadline, "zeros"), (_no_memory, "zeros"),
    (_tools_that_read_nothing, "zeros"), (_a_disk_that_reads_badly, "zeros"), (_the_disk_is_out, "zeros"),
    (_tools_that_read_nothing, "cut"), (_a_disk_that_reads_badly, "cut"),
    (_tools_that_read_nothing, "brief"), (_a_disk_that_reads_badly, "brief")])
def test_a_fault_not_shown_to_be_the_files_leaves_it_in_the_queue(cur, tools, monkeypatch, tmp_path, which, fault,
                                                                  kind):
    """The same files as above, which the reader cannot read, under what this
    machine may do to any file: no mark, and it is tried again."""
    folder = tmp_path / "disk"
    folder.mkdir()
    path = _damaged(folder, kind)
    track, mf = _catalogued(cur, path, seconds=None if kind == "brief" else 60)
    with monkeypatch.context() as m:
        fault(m, path)
        stats = getattr(tools, which)([uuid.UUID(track)])
    assert (stats["refused"], stats["failed"]) == (0, 1)
    assert _refused(cur, mf) is None
    assert _queued(track) == {"embeddings": True, "features": True, "instruments": True}


# What the first whole-track decode of a good file meets, by a stand-in for
# ffmpeg: `$REAL` is the real one, its arguments "$@"
_ONCE = {
    "told to stop": '"$REAL" -re "$@" & sleep 1; kill -TERM $!; wait $!; exit $?',
    "no opening it": 'echo "Error opening input files: Input/output error" >&2; exit 251',
    "a disk that fails half way": f'"$REAL" "$@" | head -c {30 * audio_analysis.DECODE_SR * 4}; exit 0',
}


def _first_decodes(monkeypatch, folder, *bodies):
    """The passes' first whole-track decodes run `bodies`, one each; all after
    them, and every other call of ffmpeg, are the real one's."""
    import shutil
    folder.mkdir()
    cases = "\n".join(f'    {n}) {body} ;;' for n, body in enumerate(bodies))
    (folder / "ffmpeg").write_text(f'''#!/bin/sh
REAL="{shutil.which("ffmpeg")}"
case "$*" in *"-f f32le"*)
  n=$(cat "{folder}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{folder}/n"
  case $n in
{cases}
  esac ;;
esac
exec "$REAL" "$@"
''')
    (folder / "ffmpeg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")


@needs_tools
@pytest.mark.parametrize("which", PASSES)
@pytest.mark.parametrize("once", _ONCE)
def test_a_good_file_is_not_called_damaged_for_one_failure(cur, tools, monkeypatch, tmp_path, which, once):
    """What passed by the second decode was not the file's: that decode is its
    audio, in the same run. Told to stop, the tool said nothing of the file,
    and the next run asks."""
    (tmp_path / "disk").mkdir()
    _flac(tmp_path / "disk" / "good.flac")
    track, mf = _catalogued(cur, tmp_path / "disk" / "good.flac")
    _first_decodes(monkeypatch, tmp_path / "bin", _ONCE[once])
    stats = getattr(tools, which)([uuid.UUID(track)])
    if once == "told to stop":
        assert (stats["failed"], stats["success"]) == (1, 0) and _refused(cur, mf) is None
        stats = getattr(tools, which)([uuid.UUID(track)])
    assert (stats["success"], stats["refused"], stats["failed"]) == (1, 0, 0)
    assert _refused(cur, mf) is None


@needs_tools
@pytest.mark.parametrize("which", PASSES)
def test_two_failures_of_two_kinds_are_no_word_on_the_file(cur, tools, monkeypatch, tmp_path, which):
    _flac(tmp_path / "good.flac")
    track, mf = _catalogued(cur, tmp_path / "good.flac")
    _first_decodes(monkeypatch, tmp_path / "bin", _ONCE["no opening it"], _ONCE["a disk that fails half way"])
    stats = getattr(tools, which)([uuid.UUID(track)])
    assert (stats["refused"], stats["failed"]) == (0, 1) and _refused(cur, mf) is None
    assert getattr(tools, which)([uuid.UUID(track)])["success"] == 1


@needs_tools
@pytest.mark.parametrize("which", PASSES)
def test_a_file_that_moves_under_the_second_decode_has_changed(cur, tools, monkeypatch, tmp_path, which):
    """Its first failure was of the version on the row; what failed after is
    of none the catalogue holds."""
    path = _damaged(tmp_path, "zeros")
    track, mf = _catalogued(cur, path)
    _first_decodes(monkeypatch, tmp_path / "bin", 'exec "$REAL" "$@"', f'printf x >> "{path}"; exec "$REAL" "$@"')
    assert getattr(tools, which)([uuid.UUID(track)])["refused"] == 1
    assert _refused(cur, mf) == "changed"


@needs_tools
@pytest.mark.parametrize("which", PASSES)
@pytest.mark.parametrize("failures", [1, 2])
def test_a_print_that_failed_is_asked_for_again(cur, tools, monkeypatch, tmp_path, which, failures):
    """At the registration, and once more before the file is decoded for its
    reason: the print that comes is its address, in the same run."""
    path = tmp_path / "good.flac"
    _flac(path)
    track, mf = _catalogued(cur, path)
    real, failed = provenance._run_piped, []

    def stumbling(fpcalc, asked, *cue):
        if asked == str(path) and len(failed) < failures:
            failed.append(asked)
            raise subprocess.CalledProcessError(251, ["ffmpeg"], stderr="Input/output error")
        return real(fpcalc, asked, *cue)
    monkeypatch.setattr(provenance, "_run_piped", stumbling)
    stats = getattr(tools, which)([uuid.UUID(track)])
    assert len(failed) == failures
    assert (stats["success"], stats["refused"], stats["failed"]) == (1, 0, 0) and _refused(cur, mf) is None


@needs_tools
def test_a_file_whose_stat_was_never_kept_is_not_called_damaged(cur, tools, tmp_path):
    """The bytes that failed may not be those its row was read from."""
    track, mf = _catalogued(cur, _damaged(tmp_path, "zeros"))
    cur.execute("UPDATE media_files SET stat_mtime_ns = NULL, stat_ctime_ns = NULL WHERE id = %s", (mf,))
    assert tools.sonic([uuid.UUID(track)])["failed"] == 1
    assert _refused(cur, mf) is None


def test_a_missing_tool_is_no_files_fault(monkeypatch):
    monkeypatch.setattr(provenance, "_named", lambda: (None, "fpcalc (Chromaprint) is not on PATH"))
    assert provenance.reads_the_probe() is False and provenance.print_or_nothing("/music/a.flac") is None
    monkeypatch.setattr(provenance, "_named", lambda: ("/nowhere/fpcalc", ""))
    assert provenance.reads_the_probe() is False
    assert not provenance.ended_by_itself(FileNotFoundError(2, "ffmpeg"))
