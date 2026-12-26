"""
The features (librosa) and the instruments (the AST + PaSST ensemble) of a
track, from its whole decoded audio.

- librosa amplitude block (energy, brightness, dynamic range, ZCR): the
  WHOLE track — the middle 30s systematically overstates energy and
  understates dynamic range on quiet-intro/loud-climax pieces
- key and mode: the WHOLE track (since version 3; the middle 30s before) —
  the opening and the ending are where a piece states its key
- BPM: the middle 30s — reading more of the track was measured and is no
  more often right
- AST + PaSST ensemble instruments: 10s windows tiled across the WHOLE
  track, max per label (ensemble_instruments.tag_full_track)

Two records, each of its own (record_sig): the features (audio_features,
the nine fields of FEATURE_ORDER at ANALYSIS_VERSION) and the instruments
(track_instruments, at ensemble_instruments.INSTRUMENTS_ANALYSIS_VERSION);
save_features and save_instruments are every first-hand writer's saves.
CLAP's zero-shot values — moods, the vocal score, danceability — are no
analysis here since 2026-11-10: the database derives them from the segment
embeddings a node holds (zero_shot_scores).

The two passes over the library are split by what they make (2026-11-11):
the features go with the segments in the sonic pass
(embeddings.AudioEmbeddingGenerator.sonic_pass, which calls
features_from_array on its one decode), the instruments in the instrument
pass here (AudioAnalyzer.instrument_pass), after it and behind the owner's
switch (enrichment.instruments). Each decodes a track once.
"""

import logging
import os
import subprocess
import tempfile
import threading
from collections import deque
from typing import Any, Dict, Optional, Union

import librosa
import numpy as np
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session
from tqdm import tqdm

import not_analysed
import provenance
from config import settings
from database import get_db_context
from desktop.p2p import material
from file_stat import FileStat, openable, stat_of
from ensemble_instruments import INSTRUMENTS_ANALYSIS_VERSION
from models import AudioFeature, TrackInstruments
from record_sig import FEATURE_ORDER

logger = logging.getLogger(__name__)

# Methodology version stamped on audio_features rows and carried through P2P
# sync (peers re-pull rows whose version is older than the source's):
#   1 — middle-30s everything
#   2 — whole-track amplitude block, tempo and key from the middle 30 s
#       (2026-07-03)
#   3 — key and mode from the whole track (_key), the tempo of the same middle
#       30 s read between the grid's steps (_tempo) (2026-12-23, KEY-TEMPO-2)
ANALYSIS_VERSION = 3

# The rate every track is decoded at: the instrument tagger resamples from it
# to each model's own, librosa to its 22050 Hz.
DECODE_SR = 48000

# The devices whose tagging of a track ran out of memory: said once a
# process, at a warning
_one_window_a_forward: set = set()

# How often each degree of the scale is heard in a key, from the tonic up:
# the profiles of J. Albrecht and D. Shanahan, "The Use of Large Corpora to
# Train a New Type of Key-Finding Algorithm", Music Perception 31(1), 2013
_MAJOR_PROFILE = np.array([0.238, 0.006, 0.111, 0.006, 0.137, 0.094,
                           0.016, 0.214, 0.009, 0.080, 0.008, 0.081])
_MINOR_PROFILE = np.array([0.220, 0.006, 0.104, 0.123, 0.019, 0.103,
                           0.012, 0.214, 0.062, 0.022, 0.061, 0.052])
_KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


# The decode's deadline: five minutes, as subprocess.run's timeout was, and a
# quarter of the track's known length more — a decode slower than four times
# real time has stalled, whatever the track.
DECODE_TIMEOUT_SECONDS = 300


class TrackTooLong(Exception):
    """A decode passed the longest track the pass admitted
    (analysis_pace.longest_track_seconds): its file says less than it holds."""


class Refused(Exception):
    """No analysis is made of a file, for a fault of its own: `reason` is what
    its row says from then on (refuse, not_analysed)."""
    reason: str


class NoSamples(ValueError):
    """A decode that ended well and gave no audio."""


class ShortDecode(ValueError):
    """A decode that ended short of the length the file's own header
    declares: a file caught mid-copy declares its whole length, reads every
    tag and decodes what is there with exit code 0 (LIBRARY-WATCH M6), a
    truncated file the same, and one whose disk failed half way. An analysis
    of it would be sealed under the material declaration of the whole, so
    nothing is made of it."""


class NoDecode(Refused):
    """The file's own bytes cannot be decoded (decode_as_read)."""
    reason = not_analysed.NO_DECODE


class EndsEarly(Refused):
    """The file holds less than it declares (decode_as_read)."""
    reason = not_analysed.SHORT


class NoAddress(Refused):
    """The file decodes and has no fingerprint (print_again)."""
    reason = not_analysed.NO_ADDRESS


class ChangedUnderDecode(Refused):
    """The file's stat moved while it was decoded, or differs from the one
    its row recorded at its last read: the bytes decoded may be no version
    of the file the catalogue holds. Its change brings the re-read."""
    reason = not_analysed.CHANGED


# The formats whose header declares the length exactly (STREAMINFO, the
# WavPack/APE/TTA headers, DSF/DFF's sample counts, a WAV/AIFF data chunk,
# an Ogg stream's last granule, MP4's media header). An MP3 is left out: its
# length is mutagen's estimate unless a Xing/VBRI/LAME header carries it,
# which the scan does not record.
EXACT_LENGTH_FORMATS = {".flac", ".fla", ".ape", ".wv", ".tta", ".dsf", ".dff", ".wav", ".aiff", ".aif",
                        ".ogg", ".m4a"}
# A damaged frame the decoder drops mid-file, or an AAC encoder's priming,
# is a fraction of a second; a copy caught mid-way is the rest of the track.
DECLARED_LENGTH_TOLERANCE_S = 1.0


def check_whole(audio_seconds: float, local_path: str, duration_seconds: Optional[float]) -> None:
    """ShortDecode when a format that declares its length exactly decoded
    short of it."""
    if (duration_seconds
            and os.path.splitext(local_path)[1].lower() in EXACT_LENGTH_FORMATS
            and audio_seconds < float(duration_seconds) - DECLARED_LENGTH_TOLERANCE_S):
        raise ShortDecode(f"{local_path} decodes to {audio_seconds:.1f} s of the "
                          f"{float(duration_seconds):.1f} s its header declares")


def recorded_stat(row) -> Optional[FileStat]:
    """The stat a pass's queue row says the file had at its last read; None
    for a row read before the stat was recorded."""
    if row.stat_mtime_ns is None:
        return None
    return FileStat(row.file_size_bytes, row.stat_mtime_ns, row.stat_ctime_ns)


def _stat_now(local_path: str) -> Optional[FileStat]:
    try:
        return stat_of(local_path)
    except OSError:
        return None     # the decode that follows fails on its own


def file_at_fault(row, local_path: str) -> bool:
    """Whether what just failed on a queued file may be the file's own fault:
    it is the one its row describes, this node reads it to its end with no
    error, and the tools that failed on it read the shipped signal — all of
    it now. Asked at a failure alone; a no leaves the file in the queue. A
    yes marks nothing yet: what failed is tried once more, and only the same
    failure again is the file's (decode_as_read, print_again) — a disk that
    stumbled or a tool that was stopped has passed by then."""
    recorded = recorded_stat(row)
    if recorded is None or _stat_now(local_path) != recorded:
        return False
    try:
        with open(openable(local_path), "rb", buffering=0) as whole:
            while whole.read(1 << 20):
                pass
    except OSError:
        return False
    return provenance.reads_the_probe()


def _laid_to_the_file(e: Exception) -> Optional[type]:
    """The refusal a failed decode would be, were the file at fault; None for
    a failure that says nothing of the file."""
    if isinstance(e, ShortDecode):
        return EndsEarly
    return NoDecode if isinstance(e, NoSamples) or provenance.ended_by_itself(e) else None


def decode_as_read(row, local_path: str, decode):
    """`decode()` of a queued file, held to the version its row describes:
    ChangedUnderDecode when the file differs from its last read's stat
    before the decode, or moved while it ran — the decode may then be of no
    version the catalogue holds, and the change itself brings the re-read
    (scanner: a stat that moved is read again). NoDecode or EndsEarly when it
    failed twice the same way with nothing else at fault in between
    (file_at_fault); a second decode that ends well is the track's audio, and
    any other failure is raised as it came. None is a file not there to read
    now. Optimistic: nothing waits, the race cannot be saved."""
    before = _stat_now(local_path)
    recorded = recorded_stat(row)
    if before is None:
        if recorded is not None:
            return None
        return decode()         # a row read before stats were kept: the decode's own word
    if recorded is not None and before != recorded:
        raise ChangedUnderDecode(f"{local_path} changed since its last read")
    audio = refusal = None
    try:
        audio = decode()
    except (Refused, TrackTooLong):
        raise
    except Exception as first:
        why = _laid_to_the_file(first)
        if why is None or not file_at_fault(row, local_path):
            raise
        logger.info(f"{local_path} is decoded once more: {first}")
        try:
            audio = decode()
        except (Refused, TrackTooLong):
            raise
        except Exception as again:
            if _laid_to_the_file(again) is not why:
                raise
            said = (getattr(again, "stderr", None) or str(again)).strip().splitlines()
            refusal = why(f"{local_path} cannot be read whole, twice: {said[-1] if said else again}")
    after = _stat_now(local_path)
    if after is None:
        return None             # a mount's hiccup is no change of the file
    if after != before:
        raise ChangedUnderDecode(f"{local_path} changed while it was decoded")
    if refusal is not None:
        raise refusal
    return audio


def print_again(row, local_path: str) -> Optional[str]:
    """The fingerprint of a queued file that gave none
    (provenance.chromaprint_file, which does not say why), asked for again.
    Refused where the file cannot be decoded (decode_as_read, as far as a
    fingerprint reads), or decodes and gives no fingerprint twice, by the
    tools' own word, with nothing else at fault in between (file_at_fault).
    None where that is not shown, and for a file that is not there now."""
    def printed():
        return provenance.print_or_nothing(local_path, row.cue_start_seconds, row.cue_end_seconds)

    if _stat_now(local_path) is None:
        return None
    fingerprint = printed()
    if fingerprint != "":
        return fingerprint
    try:
        if decode_as_read(row, local_path, lambda: load_full_track_48k(
                local_path, row.cue_start_seconds, row.cue_end_seconds, row.duration_seconds,
                material.FPCALC_SECONDS + provenance.DECODE_MARGIN_SECONDS)) is None:
            return None
    except TrackTooLong:
        pass                # past what a fingerprint reads
    except Refused:
        raise
    except Exception as e:
        logger.error(f"Decode failed for {local_path}: {e}")
        return None
    if not file_at_fault(row, local_path):
        return None
    fingerprint = printed()
    if fingerprint == "":
        raise NoAddress(f"{local_path} has no fingerprint, asked twice")
    return fingerprint


_AS_READ = """id = :id AND track_id = CAST(:track AS uuid)
              AND file_size_bytes IS NOT DISTINCT FROM :size
              AND stat_mtime_ns IS NOT DISTINCT FROM :mtime
              AND stat_ctime_ns IS NOT DISTINCT FROM :ctime"""


def _as_read_params(row) -> Dict[str, Any]:
    return {"id": row.media_file_id, "track": str(row.track_id), "size": row.file_size_bytes,
            "mtime": row.stat_mtime_ns, "ctime": row.stat_ctime_ns}


def refuse(db: Session, row, why: Refused, source_id: Optional[int] = None) -> None:
    """No analysis is made of the file: its row says why, and it is out of the
    passes' queues and of the Library's counts until it changes (scanner's
    re-read clears the mark) or a newer reader asks (not_analysed.READER_REV).
    Marked only on the row as the pass read it: a file re-read since is
    another version, not this refusal's. Its track is analysed from its best
    other file, where it has one. The source the pass registered for the file
    goes if it holds nothing: its print was taken of bytes the refusal says
    are not the file's (a re-read that came before the registration did not
    see it)."""
    from canon.identity import elect_analysis_source
    marked = db.execute(sa_text(f"""UPDATE media_files SET unread = CAST(:why AS unread_reason), unread_rev = :rev
                                     WHERE {_AS_READ}"""),
                        {**_as_read_params(row), "why": why.reason, "rev": not_analysed.READER_REV}).rowcount
    if source_id is not None:
        db.execute(sa_text("""
            DELETE FROM analysis_sources s WHERE s.id = :s
               AND NOT EXISTS (SELECT 1 FROM embeddings x WHERE x.analysis_source_id = s.id)
               AND NOT EXISTS (SELECT 1 FROM audio_features x WHERE x.analysis_source_id = s.id)
               AND NOT EXISTS (SELECT 1 FROM track_instruments x WHERE x.analysis_source_id = s.id)
               AND NOT EXISTS (SELECT 1 FROM analysis_sources m WHERE m.material_of = s.id)"""),
                   {"s": source_id})
    if marked:
        elect_analysis_source(db, row.track_id)
    logger.error(f"No analysis made of track {row.track_id}: {why}")


def no_address(db: Session, row) -> Union[int, str]:
    """What becomes of a track whose file gave no fingerprint at its
    registration, for nothing is saved with no address: its source where it
    gives one asked again; "refused" where the fault is the file's, its row
    marked; else "failed", and the queue asks again next run."""
    try:
        fingerprint = print_again(row, settings.translate_to_local_path(row.file_path))
    except Refused as why:
        refuse(db, row, why)
        return "refused"
    if fingerprint is None:
        logger.warning(f"Skipping track {row.track_id}: no content address (fingerprint)")
        return "failed"
    return provenance.get_or_create_local(
        db, row.track_id, row.media_file_id, row.file_path, row.sample_rate, row.bit_depth,
        row.is_lossless, row.duration_seconds, row.cue_start_seconds, row.cue_end_seconds, fingerprint)


def still_as_read(db: Session, row) -> bool:
    """Whether the file's row is still the version the pass decoded, and of
    the track it decoded it for, asked right before the save: a re-read that
    came first is the catalogue's version, pending again, and the save is not
    made — the same bytes under another track too, whose source went with the
    file (canon.identity._move_file_analysis). One that lands between
    this and the batch's commit unlinks the file's sources (scanner.
    reread_metadata), so the record saved under them is pending again too:
    no lock is held through the batch's work."""
    return db.execute(sa_text(f"SELECT 1 FROM media_files WHERE {_AS_READ}"),
                      _as_read_params(row)).first() is not None


def load_full_track_48k(local_path: str, cue_start: Optional[float] = None,
                        cue_end: Optional[float] = None,
                        duration_seconds: Optional[float] = None,
                        max_seconds: Optional[float] = None) -> np.ndarray:
    """Decode the whole file to 48kHz mono float32 via ffmpeg — one decode
    path shared by the scanner and backfills so scores stay comparable.
    ffmpeg outruns audioread severalfold on mp3 (which has no seek table and
    must be decoded sequentially anyway). cue_start/cue_end bound a CUE image
    slice: -ss before -i input-seeks (accurate_seek drops samples to the exact
    position), so the returned array IS the track — every downstream window
    grid stays array-relative and slice-agnostic.

    ffmpeg's output is read straight into one array sized from the known
    duration (a second over it; doubled should the file run longer), never
    gathered as bytes and copied — the track is held once, not twice. Past
    `max_seconds` of audio (the pass's bound) the decode stops, ffmpeg is
    killed and TrackTooLong raised: a duration a tag under-states never
    makes the decode hold more than the bound admits. Its errors go to a
    file, not a pipe: a damaged file can say more than a pipe holds while
    its samples are read."""
    cmd = ["ffmpeg", "-v", "error"]
    if cue_start is not None:
        cmd += ["-ss", f"{cue_start:.6f}"]
    cmd += ["-i", local_path]
    if cue_end is not None:
        cmd += ["-t", f"{cue_end - (cue_start or 0.0):.6f}"]
    cmd += ["-ac", "1", "-ar", "48000", "-f", "f32le", "pipe:1"]
    expected = int((float(duration_seconds) if duration_seconds else 600.0) * DECODE_SR) + DECODE_SR
    limit = None if max_seconds is None else int(max_seconds * DECODE_SR) * 4
    if limit is not None:
        expected = min(expected, limit // 4 + DECODE_SR)
    buf = np.empty(expected, dtype=np.float32)
    got = 0
    seconds_allowed = DECODE_TIMEOUT_SECONDS + (float(duration_seconds) / 4 if duration_seconds else 0)
    killed_at_deadline = threading.Event()

    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors)

        def _deadline():
            killed_at_deadline.set()
            proc.kill()
        deadline = threading.Timer(seconds_allowed, _deadline)
        deadline.start()
        try:
            while True:
                if got == buf.nbytes:
                    size = len(buf) * 2 if limit is None else min(len(buf) * 2, limit // 4 + DECODE_SR)
                    grown = np.empty(size, dtype=np.float32)
                    grown[:len(buf)] = buf
                    buf = grown
                n = proc.stdout.readinto(memoryview(buf).cast("B")[got:])
                if not n:
                    break
                got += n
                if limit is not None and got > limit:
                    raise TrackTooLong(f"{local_path} decodes past {max_seconds / 60:.0f} min")
            proc.stdout.close()
            returncode = proc.wait()
        finally:
            deadline.cancel()
            if proc.poll() is None:         # the loop raised: ffmpeg goes with it
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if killed_at_deadline.is_set():
            logger.warning(f"Decode of {local_path} passed its deadline of {seconds_allowed:.0f} s: killed")
            raise subprocess.TimeoutExpired(cmd, seconds_allowed)
        if returncode != 0:
            errors.seek(0)
            raise subprocess.CalledProcessError(returncode, cmd,
                                                stderr=errors.read().decode("utf-8", "replace"))
    audio = buf[:got // 4]
    if not len(audio):
        raise NoSamples(f"ffmpeg produced no samples for {local_path}")
    check_whole(len(audio) / DECODE_SR, local_path, duration_seconds)
    return audio


def middle_segment(audio: np.ndarray, sr: int, seconds: float) -> np.ndarray:
    n = int(seconds * sr)
    if len(audio) <= n:
        return audio
    start = (len(audio) - n) // 2
    return audio[start:start + n]


# librosa's frame grid for the amplitude block: its defaults for rms,
# spectral_centroid and zero_crossing_rate (frame and FFT 2048, hop 512,
# centred: the signal padded by half a frame at either end — zeros for the
# RMS and the STFT, the edge value for the zero crossings).
FRAME = 2048
HOP = 512
# Frames computed at a time: about 47 s of 22 050 Hz audio, a few MB of frame
# arrays whatever the track's length.
CHUNK_FRAMES = 2048


def _padded_slice(y: np.ndarray, start: int, stop: int, mode: str, pad: int = FRAME // 2) -> np.ndarray:
    """Samples [start, stop) of `y` padded by `pad` at either end — the
    centred signal librosa frames — without copying the whole of it."""
    lo, hi = max(0, start - pad), min(len(y), stop - pad)
    part = y[lo:hi] if hi > lo else y[:0]
    before, after = max(0, pad - start), max(0, stop - pad - len(y))
    if not (before or after):
        return part
    if mode == "edge":
        return np.concatenate([np.full(before, y[0], dtype=y.dtype), part,
                               np.full(after, y[-1], dtype=y.dtype)])
    return np.concatenate([np.zeros(before, dtype=y.dtype), part, np.zeros(after, dtype=y.dtype)])


def amplitude_frames(y: np.ndarray, sr: int):
    """librosa's per-frame RMS, spectral centroid and zero-crossing rate of
    the whole signal, computed CHUNK_FRAMES frames at a time over the
    centred signal: each frame sees the samples it sees in librosa's
    whole-signal call, so the values are those, while the frame arrays a
    whole-signal call builds (two STFT-sized ones and more, ~67 MB per
    minute of audio) never exist."""
    n_frames = 1 + len(y) // HOP
    rms, centroid, zcr = [], [], []
    for first in range(0, n_frames, CHUNK_FRAMES):
        last = min(first + CHUNK_FRAMES, n_frames)
        start, stop = first * HOP, (last - 1) * HOP + FRAME
        zeros = _padded_slice(y, start, stop, "constant")
        rms.append(librosa.feature.rms(y=zeros, frame_length=FRAME, hop_length=HOP,
                                       center=False)[0])
        centroid.append(librosa.feature.spectral_centroid(y=zeros, sr=sr, n_fft=FRAME,
                                                          hop_length=HOP, center=False)[0])
        zcr.append(librosa.feature.zero_crossing_rate(_padded_slice(y, start, stop, "edge"),
                                                      frame_length=FRAME, hop_length=HOP,
                                                      center=False)[0])
    return np.concatenate(rms), np.concatenate(centroid), np.concatenate(zcr)


def amplitude_features(y: np.ndarray, sr: int) -> Dict[str, Any]:
    """RMS/dynamic-range/brightness/zcr block, shared by the scanner and the
    full-track backfill so both produce methodologically identical values.
    brightness (centroid/nyquist) and zcr are SR-relative — callers must pass
    the same 22050Hz signal the scanner has always used, or historic values
    stop being comparable. Frame-wise stats over the WHOLE given signal: mean
    for level/spectral features, p95-p5 for dynamic range (a mean would
    erase exactly the quiet-intro-vs-loud-climax spread it measures). The
    frames come chunk by chunk (amplitude_frames), the statistics over all
    of them."""
    features: Dict[str, Any] = {}

    rms, spectral_centroid, zcr = amplitude_frames(y, sr)
    features["energy"] = round(float(np.mean(rms)), 6)
    rms_db = librosa.amplitude_to_db(rms)
    features["energy_db"] = round(float(np.mean(rms_db)), 2)

    if len(rms_db) > 1:
        features["dynamic_range_db"] = round(
            float(np.percentile(rms_db, 95) - np.percentile(rms_db, 5)), 2
        )
    else:
        features["dynamic_range_db"] = 0.0

    nyquist = sr / 2.0
    features["brightness"] = round(float(np.mean(spectral_centroid) / nyquist), 4)

    features["zero_crossing_rate"] = round(float(np.mean(zcr)), 6)

    return features


# The key's frames: an FFT of 8192 points tells the semitones of the lower
# octaves apart, where the bass and the tonic are, and the chroma's filter
# bank is centred there. A minute of frames at a time.
KEY_FRAME = 8192
KEY_HOP = 4096
KEY_CHUNK_FRAMES = 323
KEY_CENTRE_OCTAVE = 4.0
# The tuning is read from the middle: the opening is often silence, which
# tunes the bank to nothing
KEY_TUNING_SECONDS = 60


def _correlation(chroma: np.ndarray, profile: np.ndarray) -> np.ndarray:
    """The chroma's Pearson correlation with the profile on each tonic, C to B."""
    x = chroma - chroma.mean()
    keys = np.array([np.roll(profile, tonic) for tonic in range(12)]) - profile.mean()
    return keys @ x / (np.linalg.norm(keys[0]) * np.linalg.norm(x))


def _key(y: np.ndarray, sr: int) -> Dict[str, Any]:
    """The key of the whole signal: the tonic and mode whose profile its
    chroma, summed over every frame, correlates with best; the confidence is
    that correlation, -1..1, as 0..1. None of them for a signal with no pitch
    in it (silence)."""
    tuning = librosa.estimate_tuning(y=middle_segment(y, sr, KEY_TUNING_SECONDS), sr=sr)
    chroma = np.zeros(12)
    n_frames = 1 + len(y) // KEY_HOP
    for first in range(0, n_frames, KEY_CHUNK_FRAMES):
        last = min(first + KEY_CHUNK_FRAMES, n_frames)
        part = _padded_slice(y, first * KEY_HOP, (last - 1) * KEY_HOP + KEY_FRAME, "constant",
                             pad=KEY_FRAME // 2)
        spectrum = np.abs(librosa.stft(part, n_fft=KEY_FRAME, hop_length=KEY_HOP, center=False))
        chroma += librosa.feature.chroma_stft(S=spectrum, sr=sr, n_fft=KEY_FRAME, hop_length=KEY_HOP,
                                              tuning=tuning, ctroct=KEY_CENTRE_OCTAVE).sum(axis=1)
    if np.ptp(chroma) == 0:
        return {"key": None, "mode": None, "key_confidence": None}
    fits = np.concatenate([_correlation(chroma, _MAJOR_PROFILE), _correlation(chroma, _MINOR_PROFILE)])
    best = int(np.argmax(fits))
    return {
        "key": _KEY_NAMES[best % 12],
        "mode": "major" if best < 12 else "minor",
        "key_confidence": round(float(np.clip((fits[best] + 1.0) / 2.0, 0.0, 1.0)), 3),
    }


# The tempo's search, as librosa.feature.tempo makes it: the onsets'
# autocorrelation over 8 s, a listener's preference for 120 BPM an octave
# wide, nothing from 320 BPM up
TEMPO_WINDOW_SECONDS = 8.0
TEMPO_PRIOR_BPM = 120.0
TEMPO_MAX_BPM = 320.0


def _finer_lag(strength: np.ndarray, lag: int) -> float:
    """A beat's lag between the frames `strength` is sampled at: the peak's
    top by the parabola through its three points, then the same peak looked
    for at 2, 4 and 8 beats, where a frame is that many times finer a step.
    It stops at the first multiple that is no peak or past the window."""
    fine = float(lag)
    for beats in (1, 2, 4, 8):
        centre, reach = fine * beats, max(1.0, 0.6 * beats)
        lo, hi = max(1, round(centre - reach)), round(centre + reach)
        if hi >= len(strength) - 2:
            break
        at = lo + int(np.argmax(strength[lo:hi + 1]))
        before, top, after = strength[at - 1:at + 2]
        if top < before or top < after:
            break
        bend = before - 2 * top + after
        fine = (at + (0.5 * (before - after) / bend if bend else 0.0)) / beats
    return fine


def _tempo(y: np.ndarray, sr: int) -> Optional[float]:
    """The signal's tempo, BPM: librosa's estimate, whose steps are 5 BPM
    apart at 120, read between them (_finer_lag). None with no onset in it."""
    onsets = librosa.onset.onset_strength(y=y, sr=sr, hop_length=HOP, aggregate=np.median)
    if not onsets.any():
        return None
    window = int(librosa.time_to_frames(TEMPO_WINDOW_SECONDS, sr=sr, hop_length=HOP))
    strength = librosa.feature.tempogram(onset_envelope=onsets, sr=sr, hop_length=HOP,
                                         win_length=window).mean(axis=1)
    bpm = librosa.tempo_frequencies(len(strength), hop_length=HOP, sr=sr)
    prior = np.full(len(bpm), -np.inf)
    heard = bpm < TEMPO_MAX_BPM         # lag 0 reads as an infinite tempo
    prior[heard] = -0.5 * np.log2(bpm[heard] / TEMPO_PRIOR_BPM) ** 2
    lag = int(np.argmax(np.log1p(1e6 * np.maximum(strength, 0)) + prior))
    return 60.0 * sr / HOP / _finer_lag(strength, lag)


def save_features(db: Session, track_id, features: Dict[str, Any], src_id: int) -> bool:
    """The track's features record from the copy `src_id` describes — the
    fields of record_sig.FEATURE_ORDER at ANALYSIS_VERSION — unless a better
    copy's stand (provenance.outranked): each pass replaces its own kind at
    its save by the rank. A changed value sheds the row's seal (its guard),
    and sign_audio signs the new one. Returns whether it wrote."""
    existing = db.query(AudioFeature).filter(AudioFeature.track_id == track_id).first()
    if existing and provenance.outranked(db, existing.analysis_source_id, src_id):
        return False
    values = {k: features.get(k) for k in FEATURE_ORDER}
    if existing:
        for k, v in values.items():
            setattr(existing, k, v)
        existing.analysis_source_id = src_id
        existing.analysis_version = ANALYSIS_VERSION
    else:
        db.add(AudioFeature(track_id=track_id, analysis_source_id=src_id,
                            analysis_version=ANALYSIS_VERSION, **values))
    return True


def save_instruments(db: Session, track_id, instruments: Dict[str, float], src_id: int) -> bool:
    """The track's instruments record from the copy `src_id` describes — the
    tagger's raw score per label at INSTRUMENTS_ANALYSIS_VERSION — unless a
    better copy's stand, by the rank as save_features. Returns whether it
    wrote."""
    existing = db.query(TrackInstruments).filter(TrackInstruments.track_id == track_id).first()
    if existing and provenance.outranked(db, existing.analysis_source_id, src_id):
        return False
    if existing:
        existing.instruments = instruments
        existing.analysis_source_id = src_id
        existing.analysis_version = INSTRUMENTS_ANALYSIS_VERSION
    else:
        db.add(TrackInstruments(track_id=track_id, instruments=instruments,
                                analysis_source_id=src_id,
                                analysis_version=INSTRUMENTS_ANALYSIS_VERSION))
    return True


class AudioAnalyzer:
    """Extract a track's features (librosa) and instruments (the AST+PaSST
    ensemble) from its whole decoded audio."""

    def __init__(
        self,
        sample_rate: Optional[int] = None,
        duration: Optional[int] = None,
        device: Optional[str] = None,
    ):
        self.librosa_sr = sample_rate or settings.audio_analysis_sample_rate
        self.duration = duration or settings.audio_analysis_duration

        from device import get_device
        self.device = device or get_device()

    # --- Model management ---

    # The pair is read from its module's cache at each use, never kept here:
    # that cache is its one owner, which model_cache's give-back empties
    # (MODELS-RUN-1, B-195)
    def load_model(self):
        """The process-wide AST+PaSST tagger, loaded if it is not."""
        from instrument_tagger import get_instrument_tagger
        return get_instrument_tagger(self.device)

    @property
    def ensemble(self):
        return self.load_model()

    def model_loaded(self) -> bool:
        from instrument_tagger import loaded
        return loaded(self.device)

    # --- librosa DSP features ---

    def _librosa_features(self, y22_full: np.ndarray) -> Dict[str, Any]:
        """The tempo of the middle segment, the key and the amplitude block of
        the whole given 22050Hz signal."""
        tempo = _tempo(middle_segment(y22_full, self.librosa_sr, self.duration), self.librosa_sr)
        # a Python float: psycopg2 writes a numpy one out as `np.float64(…)`
        return {"bpm": None if tempo is None else round(float(tempo), 2),
                **_key(y22_full, self.librosa_sr),
                **amplitude_features(y22_full, self.librosa_sr)}

    # --- The two passes' parts ---

    def features_from_array(self, audio: np.ndarray, sr: int = DECODE_SR) -> Dict[str, Any]:
        """A track's features from its whole decoded audio — the sonic
        pass's librosa part, and the stream enricher's."""
        y_librosa = librosa.resample(audio, orig_sr=sr, target_sr=self.librosa_sr)
        return self._librosa_features(y_librosa)

    def instrument_pass(
        self,
        limit: Optional[int] = None,
        force: bool = False,
        order_by_date: bool = False,
        max_duration_seconds: Optional[int] = None,
        track_ids: Optional[list] = None,
        worker_id: Optional[int] = None,
        worker_count: Optional[int] = None,
        cancel_flag=None,
        on_batch=None,
        attempted: Optional[set] = None,
        end_batch=None,
    ) -> Dict[str, int]:
        """The instrument pass over the tracks whose instruments record is
        pending (analysis_pace.INSTRUMENTS_PENDING_SQL): each track's
        analysis-source file registered first (the sonic pass before it
        normally has), skipped when the file's material group already holds
        instruments at a rank no lower (provenance.held_in_group), then one
        decode and the tagger, saved by the rank (save_instruments). After
        each batch: the pace (analysis_pace) and the notary's wake — sign()
        leaves a record re-saved while it signed unsigned until the next
        wake.

        Architecture: a batch is registered in the main thread, decoded in
        the profile's prefetch pool, tagged one whole track at a time on the
        accelerator (its windows are batched inside), saved with a savepoint
        per track and committed per batch. A batch ends early at a track
        `end_batch` stops (B-295): what it tagged is committed, and its
        untagged rest goes first in the queue after the seam, decoded again.

        Args:
            limit: Max tracks to process.
            force: Re-tag every analysis-source track regardless of state.
            order_by_date: Process newest tracks first.
            max_duration_seconds: Maximum duration in seconds.
            track_ids: If provided, only process these track IDs.
            worker_id: Worker index (0-based) for parallel processing.
            worker_count: Total number of workers for parallel processing.
            cancel_flag: Asked before every batch; True ends the pass there.
            on_batch: Called with (tracks done, tracks queued) after each batch.
            attempted: media_files ids this run's earlier instrument pass
                took already — left out, and every file this one takes, or
                leaves out as too long, is added: a pass resumed after giving
                way does not try again a file it could not address or decode,
                nor count again one past reach.
            end_batch: `end_batch(worked)`, asked before each track a batch
                tags with how many of it were worked, never waiting: True ends
                the batch there, and the seam (`cancel_flag`) is asked at once
                — the music, the quiet hours or a Stop holds the pass at its
                next track, not its next batch (a Pi tags a track in
                154-230 s, a batch in up to an hour). Given only with a
                `cancel_flag` that waits for or ends on every reason it reads:
                the rest comes back after the seam, and would be cut again at
                once. The rest's decode is what a cut costs, a couple of
                seconds a track there: held through the wait, its audio would
                keep up to the batch's whole budget in memory for a listening
                or a night.

        Returns:
            processed, success (saved), failed, skipped (the group holds
            them, or a better copy's record stands), too_long (left for want
            of memory, by their known length, not processed), outran_tags
            (their decode went past what this machine holds though their tags
            say less, or nothing); `stopped`, the words,
            where the device was full: that track and those after it are not
            processed.
        """
        import time
        from concurrent.futures import ThreadPoolExecutor

        import analysis_pace
        import notary

        provenance.require_fingerprinter()
        if not force:
            # A failed look costs only the work it would have saved: the
            # pass analyses what stays pending, as before.
            try:
                provenance.relink_returned_files(track_ids, cancel_check=cancel_flag)
            except Exception as e:
                logger.error(f"Re-link before the pass failed: {e}", exc_info=True)
        stats = {"processed": 0, "success": 0, "failed": 0, "skipped": 0, "too_long": 0,
                 "outran_tags": 0, "refused": 0}
        start_time = time.time()
        batch_size = 16
        import hardware_profile
        from hardware_profile import resolve as _hw
        prefetch_workers = _hw().prefetch_workers

        with get_db_context() as db:
            query_sql = (analysis_pace.INSTRUMENTS_ROWS_SQL if force
                         else analysis_pace.INSTRUMENTS_PENDING_SQL)
            params = {"min_seconds": provenance.MIN_MATERIAL_SECONDS,
                      "reanalyze": provenance.reanalyze_imported()}
            if track_ids is not None:
                query_sql += " AND mf.track_id = ANY(:track_ids)"
                params["track_ids"] = track_ids
            if attempted is not None:
                query_sql += " AND mf.id <> ALL(CAST(:attempted AS integer[]))"
                params["attempted"] = sorted(attempted)
            # A track longer than this machine can hold now is left out by
            # its known duration (analysis_pace.longest_track_seconds), and
            # counted: the decode and the tagger's resamples grow with it. A
            # run that resumes the pass after a give-way counts it once — it
            # is among what the run tried
            params["longest"] = analysis_pace.longest_track_seconds([analysis_pace.INSTRUMENTS])
            beyond = db.execute(sa_text(
                f"SELECT b.media_file_id FROM ({query_sql}{analysis_pace.beyond_reach_sql()}) b"),
                params).scalars().all()
            stats["too_long"] = len(beyond)
            if attempted is not None:
                attempted.update(beyond)
            if stats["too_long"]:
                logger.info(f"Instrument pass: {stats['too_long']} track(s) wait for free memory — this "
                            f"machine can hold one of {params['longest'] / 60:.0f} min now")
            query_sql += analysis_pace.within_reach_sql()

            # Gaps first — coverage before recomputation (as the sonic pass)
            if order_by_date:
                query_sql += " ORDER BY gap DESC, mf.file_modified_at DESC NULLS LAST"
            else:
                query_sql += " ORDER BY gap DESC, mf.track_id"
            if limit:
                query_sql += f" LIMIT {limit}"

            rows = db.execute(sa_text(query_sql), params).fetchall()
            total = len(rows)
            if total == 0:
                (logger.debug if track_ids is not None else logger.info)(
                    "No tracks pending the instrument pass")
                return stats

            logger.info(f"Instrument pass: {total} tracks "
                        f"(prefetch={prefetch_workers}, batch={batch_size})")

            # Batches are cut by BOTH row count and total audio duration —
            # whole tracks are held decoded in RAM for the batch, and 16
            # Schulze-length pieces at once would be ~14GB.
            # The tagger loads at the first batch that has something to tag;
            # the batches are cut before that, so the budget leaves room for it
            from device import DeviceFull, ForwardCut, audio_batch_budget_seconds, empty_cache
            from ensemble_instruments import RESIDENT_GB
            batch_budget_seconds = audio_batch_budget_seconds(
                reserve_gb=0.0 if analysis_pace.resident("tagger") else RESIDENT_GB)
            batches = []
            cur, cur_seconds = [], 0.0
            for row in rows:
                dur = analysis_pace.audio_seconds(row)
                if cur and (len(cur) >= batch_size
                            or cur_seconds + dur > batch_budget_seconds):
                    batches.append(cur)
                    cur, cur_seconds = [], 0.0
                cur.append(row)
                cur_seconds += dur
            if cur:
                batches.append(cur)

            pbar = tqdm(total=total, desc="Instrument pass", unit="track")
            io_pool = ThreadPoolExecutor(max_workers=prefetch_workers)
            batches = deque(batches)
            try:
                while batches:
                    batch_rows = batches.popleft()
                    # The seam holds no transaction: the flag may wait there
                    # while HQPlayer plays (LISTEN-YIELD-1)
                    db.commit()
                    if cancel_flag and cancel_flag():
                        logger.info("Instrument pass cancelled")
                        break
                    if max_duration_seconds:
                        elapsed = time.time() - start_time
                        if elapsed >= max_duration_seconds:
                            logger.info(f"Time limit reached ({elapsed:.1f}s), stopping")
                            break

                    batch_began = time.monotonic()
                    share = hardware_profile.thread_share()
                    # What this machine holds is read again as each batch is
                    # planned: a model loaded beside the pass since the queue
                    # was read (a search's text encoder) leaves less room. So
                    # much of the batch is taken as fits together, and a track
                    # with no room alone is left
                    longest = analysis_pace.longest_track_seconds([analysis_pace.INSTRUMENTS])
                    batch_rows, over, later = analysis_pace.held_together(batch_rows, longest)
                    if later:
                        batches.appendleft(later)
                    stats["processed"] += len(batch_rows)
                    stats["too_long"] += len(over)
                    if attempted is not None:
                        attempted.update(r.media_file_id for r in (*batch_rows, *over))
                    todo = self._register_batch(db, batch_rows, force, stats)
                    # The registrations commit before the long part, so no
                    # other pass waits on them while the batch is tagged
                    db.commit()

                    decoded = list(io_pool.map(lambda row: self._decode(row, longest),
                                               [row for row, _ in todo]))
                    analysed = 0.0
                    wrote = False
                    rest = []
                    # a decode that failed spent time on no audio: the batch
                    # says nothing true about the pace (nor one a tagging failed)
                    whole = all(isinstance(audio, np.ndarray) for audio in decoded)
                    for worked, ((row, src_id), audio) in enumerate(zip(todo, decoded)):
                        if end_batch is not None and end_batch(worked):
                            rest = [r for r, _ in todo[worked:]]
                            break
                        if audio is TrackTooLong:
                            stats["outran_tags"] += 1
                            continue
                        if isinstance(audio, Exception):
                            refuse(db, row, audio, src_id)
                            stats["refused"] += 1
                            continue
                        if audio is None:
                            stats["failed"] += 1
                            continue
                        if not self.model_loaded():
                            # loaded at the first track to tag, the batch not
                            # ended before it: a queue the groups hold whole
                            # never takes the pair's memory — and again after
                            # a wait for the music gave it back; the load is
                            # no part of the batch's pace
                            load_began = time.monotonic()
                            self.load_model()
                            batch_began += time.monotonic() - load_began
                        try:
                            outcome = self._tag_track(db, row, src_id, audio)
                        except DeviceFull as e:
                            stats["stopped"] = str(e)
                            stats["processed"] -= len(todo) - worked
                            break
                        except ForwardCut:
                            # The run's stop came inside the tagger's forward
                            # (device.cut_forwards, B-417): the batch ends at
                            # this track, as at end_batch, nothing of it saved
                            rest = [r for r, _ in todo[worked:]]
                            break
                        stats[outcome] += 1
                        wrote = wrote or outcome == "success"
                        # a tagging that failed spent time on no record: the
                        # batch is no pace either
                        whole = whole and outcome != "failed"
                        analysed += len(audio) / DECODE_SR
                    # the batch's audio goes before the next seam, which may
                    # wait as long as a listening
                    del decoded
                    audio = None
                    # Batch GPU work (AST/PaSST) is done — return the
                    # allocator's free blocks so the footprint tracks the live
                    # per-batch working set, not the run's cumulative peak (MPS
                    # unified memory otherwise holds ~28 GB for the whole run).
                    empty_cache(self.device)
                    if "stopped" in stats:
                        # The device's memory stopped the pass at a track: it
                        # and every one after it are left for the next run,
                        # what the batch saved before it is kept
                        db.commit()
                        if wrote:
                            notary.wake("instrument pass")
                        if on_batch:
                            on_batch(stats["processed"], total)
                        break

                    if rest:
                        # The batch ended at a track (end_batch): the rest goes
                        # first after the seam — counted then, and not yet
                        # attempted, should the seam end the pass. Its decode
                        # covered tracks it did not tag: no pace
                        stats["processed"] -= len(rest)
                        if attempted is not None:
                            attempted.difference_update(r.media_file_id for r in rest)
                        batches.appendleft(rest)
                    # A batch whose share moved under it (a dip, the supply's
                    # read) is a pace of neither
                    elif whole and hardware_profile.thread_share() == share:
                        analysis_pace.record(db, analysis_pace.INSTRUMENTS,
                                             time.monotonic() - batch_began, analysed, share)
                    db.commit()
                    if wrote:
                        notary.wake("instrument pass")
                    if on_batch:
                        on_batch(stats["processed"], total)
                    pbar.update(len(batch_rows) - len(rest))
            finally:
                io_pool.shutdown(wait=True, cancel_futures=True)
                pbar.close()
            if "stopped" in stats:
                logger.error(f"Instrument pass stopped, the rest left for the next run — "
                             f"{stats['stopped']}")
            logger.info(f"Instrument pass complete: {stats['success']} success, "
                        f"{stats['skipped']} skipped, {stats['failed']} failed")

        return stats

    def _register_batch(self, db: Session, batch_rows, force: bool, stats: Dict[str, int]) -> list:
        """The batch's tracks registered before anything is decoded: (row,
        source id) for each that has instruments to make. No fingerprint =
        no address, and nothing is saved (no_address). Each under a savepoint
        of its own, as the sonic pass registers: a track renamed or merged by
        the canon since the queue was read fails alone."""
        todo = []
        for row in batch_rows:
            try:
                with db.begin_nested():
                    src_id = provenance.get_or_create_local(
                        db, row.track_id, row.media_file_id, row.file_path,
                        row.sample_rate, row.bit_depth, row.is_lossless,
                        row.duration_seconds, row.cue_start_seconds, row.cue_end_seconds)
                    if src_id is None:
                        src_id = no_address(db, row)
                    if isinstance(src_id, str):
                        outcome = src_id
                    elif not force and provenance.held_in_group(db, src_id, "track_instruments"):
                        outcome = "skipped"     # the same material, tagged at a rank no lower
                    else:
                        outcome = None
            except Exception as e:
                stats["failed"] += 1
                logger.error(f"Registration failed for {row.track_id}: {e}", exc_info=True)
                continue
            if outcome:
                stats[outcome] += 1
            else:
                todo.append((row, src_id))
        return todo

    def _decode(self, row, max_seconds: float):
        """The track's audio; TrackTooLong (the class) for one that decodes
        past `max_seconds`, the refusal (Refused) for a file whose own fault
        it is, None for one that fails otherwise."""
        local_path = settings.translate_to_local_path(row.file_path)
        try:
            return decode_as_read(row, local_path, lambda: load_full_track_48k(
                local_path, row.cue_start_seconds, row.cue_end_seconds,
                row.duration_seconds, max_seconds))
        except TrackTooLong as e:
            logger.info(f"Instrument pass: {e}, more than its tags say and than there is memory for "
                        f"now — left")
            return TrackTooLong
        except Refused as e:
            return e
        except Exception as e:
            logger.error(f"Decode failed for {row.file_path}: {e}")
            return None

    def _tag_track(self, db: Session, row, src_id: int, audio: np.ndarray) -> str:
        """One decoded track tagged and saved under a savepoint of its own:
        success, skipped (a better copy's record stands), refused (the file
        was read again since its decode: that version is pending) or
        failed. Out of device memory, as the text encoder does
        (text_embedder._encode_on), the cache is freed and the track is tagged
        again one window a forward — the same scores to the kernels' rounding,
        each window being its own in the tagger's eval forward. Not fitting so either, one window of
        silence is tagged alone: that fitting, the track fails alone (its
        whole-track resample is what it holds beyond a window) and the pass
        goes on; not fitting, the device is full, which every later track would
        meet the same: DeviceFull, and the pass stops there (B-17)."""
        from device import DeviceFull, empty_cache
        instruments, full = self._tagged(row.track_id, audio)
        if full is not None:
            empty_cache(self.device)
            (logger.debug if self.device in _one_window_a_forward else logger.warning)(
                "The instrument tagger out of memory on %s: such a track goes one window a "
                "forward", self.device)
            _one_window_a_forward.add(self.device)
            instruments, full = self._tagged(row.track_id, audio, batch_size=1)
        if full is not None:
            empty_cache(self.device)
            _, still = self._tagged("one window of silence", np.zeros(
                DECODE_SR * self.ensemble.WINDOW_SECONDS, dtype=np.float32), batch_size=1)
            if still is not None:
                empty_cache(self.device)
                raise DeviceFull(f"the instrument tagger out of memory on {self.device}: {still}")
            logger.error(f"Instrument tagging: track {row.track_id} does not fit on {self.device} "
                         f"now — {full}")
        if instruments is None:
            return "failed"
        try:
            with db.begin_nested():
                if not still_as_read(db, row):
                    return "refused"
                saved = save_instruments(db, row.track_id, instruments, src_id)
        except Exception as e:
            logger.error(f"Failed to save instruments for {row.track_id}: {e}")
            return "failed"
        return "success" if saved else "skipped"

    def _tagged(self, what, audio: np.ndarray, **kw):
        """(the tagger's scores, None); (None, None) when the tagging failed
        (said here, of `what`); (None, why) when the device ran out of
        memory — its words only: the exception's traceback holds the tensors
        the try allocated, which a retry needs freed."""
        from device import out_of_memory
        try:
            return self.ensemble.tag_full_track(audio, **kw), None
        except Exception as e:
            full = out_of_memory(e)
            if full is None:
                logger.warning(f"Instrument tagging failed for {what}: {e}")
            return None, full
