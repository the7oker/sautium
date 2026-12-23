"""The key and the tempo of the features (audio_analysis._key, _tempo;
KEY-TEMPO-2) on made signals whose answer is known: chords in every key, a
click at a tempo between the grid's steps, silence — and the key read chunk by
chunk against the whole signal at once. How often they are right on music was
measured on tagged tracks (DATABASE_ARCHITECTURE § A record version per
kind)."""

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

np = pytest.importorskip("numpy")
librosa = pytest.importorskip("librosa")

import audio_analysis  # noqa: E402

SR = 22050
NAMES = audio_analysis._KEY_NAMES


def _chords(tonic: int, triads, seconds=1.5, times=4):
    """`triads` (semitones over the tonic) in turn, each note with three
    harmonics, from the octave under middle C."""
    t = np.arange(int(SR * seconds)) / SR
    out = []
    for triad in triads:
        chord = np.zeros(len(t))
        for step in triad:
            f = 130.8128 * 2 ** ((tonic + step) / 12)
            chord += sum(np.sin(2 * np.pi * f * h * t) / h ** 2 for h in (1, 2, 3))
        out.append(chord * np.exp(-1.5 * t))
    return (np.tile(np.concatenate(out), times) * 0.1).astype(np.float32)


MAJOR = [(0, 4, 7), (5, 9, 12), (7, 11, 14), (0, 4, 7)]
MINOR = [(0, 3, 7), (5, 8, 12), (7, 11, 14), (0, 3, 7)]


@pytest.mark.parametrize("tonic", range(12))
@pytest.mark.parametrize("mode,triads", [("major", MAJOR), ("minor", MINOR)])
def test_a_cadence_is_in_its_key(tonic, mode, triads):
    said = audio_analysis._key(_chords(tonic, triads), SR)
    assert (said["key"], said["mode"]) == (NAMES[tonic], mode) and said["key_confidence"] > 0.8


@pytest.mark.parametrize("frames", [1, 7, audio_analysis.KEY_CHUNK_FRAMES, 10 ** 6])
def test_the_key_read_chunk_by_chunk_is_the_whole_signals(monkeypatch, frames):
    """Every frame counts once wherever the chunks are cut."""
    y = np.concatenate([_chords(2, MAJOR, times=3), _chords(9, MINOR, times=2)])[:-1234]
    tuning = librosa.estimate_tuning(y=audio_analysis.middle_segment(y, SR, 60), sr=SR)
    whole = librosa.feature.chroma_stft(
        S=np.abs(librosa.stft(y, n_fft=8192, hop_length=4096)), sr=SR, n_fft=8192, hop_length=4096,
        tuning=tuning, ctroct=audio_analysis.KEY_CENTRE_OCTAVE).sum(axis=1)
    summed = []
    fits = audio_analysis._correlation
    monkeypatch.setattr(audio_analysis, "_correlation", lambda c, p: (summed.append(c), fits(c, p))[1])
    monkeypatch.setattr(audio_analysis, "KEY_CHUNK_FRAMES", frames)
    audio_analysis._key(y, SR)
    assert np.allclose(summed[0], whole, rtol=1e-4)


@pytest.mark.parametrize("bpm", [71.3, 83.7, 97.3, 113.9, 125.0, 128.4, 141.6])
def test_a_tempo_between_the_grids_steps_is_read_between_them(bpm):
    """The grid's steps are 5 BPM apart at 120: a click is read to a tenth of
    a per cent, at its own tempo or an octave of it."""
    t = np.arange(SR * 30) / SR
    click = (((t * bpm / 60) % 1 < 0.02) * np.sin(2 * np.pi * 1000 * t) * 0.5).astype(np.float32)
    said = audio_analysis._tempo(click, SR)
    assert min(abs(said / (bpm * octave) - 1) for octave in (0.5, 1, 2)) < 0.001


def test_silence_has_neither():
    said = audio_analysis.AudioAnalyzer(device="cpu").features_from_array(np.zeros(48000 * 12, np.float32))
    assert [said[k] for k in ("bpm", "key", "mode", "key_confidence")] == [None] * 4
