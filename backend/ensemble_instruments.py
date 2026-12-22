"""
Instrument multi-label tagger ensemble: AST + PaSST.

Both are native AudioSet sigmoid multi-label classifiers — unlike CLAP
zero-shot (softmax), they don't rely on prompt engineering and are
calibrated for per-class presence.

Ensemble strategy: max(ast_score, passt_score) per class. AST and
PaSST have complementary blind spots — AST catches choir/gong, PaSST
is stronger on synths and percussion detail.

Output keys are lowercased AudioSet labels (e.g. "piano",
"acoustic guitar", "drum kit") stored in track_instruments.instruments
JSONB — a signed record of its own (record_sig.instruments_payload), whose
methodology is INSTRUMENTS_ANALYSIS_VERSION. Storage keeps the RAW top-N
score distribution (as the zero-shot scores do) — "is this instrument
present" is decided at READ time
against INSTRUMENT_THRESHOLDS below, so thresholds are tunable without
re-running the GPU ensemble. Vocals mask instruments (a saxophone
scoring 0.35 on an instrumental mix scores ~0.11 on the vocal version
of the same song), which is why a write-time cutoff destroys data.

ML imports (torch/librosa/transformers) are lazy, inside the class:
every instruments reader — including the MCP server running on the
host without the ML stack — imports its presence thresholds from this
module, so module import must stay lightweight.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# The checkpoint hear21passt loads by URL, with no hash check of its own,
# into torch hub's checkpoints folder, where whatever lies is unpickled.
PASST_CHECKPOINT_URL = ("https://github.com/kkoutini/PaSST/releases/download/"
                        "v0.0.1-audioset/passt-s-f128-p16-s10-ap.476-swa.pt")
PASST_CHECKPOINT_SHA256 = "302903fa8c4aee817b11dc982da0b29aaf8d11a3e722420476d0a12c9db70c2c"


# What the AST+PaSST pair holds once loaded, in GB: 1.80 on CUDA in bf16 (the
# load's own log, a laptop RTX 4090, 2026-11-11); about 1.6 GiB of RAM on a
# Pi 5's CPU in fp32. The instrument pass leaves this much room in its
# batches' budget when it cuts them before the pair is loaded.
RESIDENT_GB = 2.0

# AudioSet class names (exactly as in the model config) we treat as
# musical instruments. Curated from
# https://research.google.com/audioset/ontology/musical_instrument_1.html
AST_INSTRUMENT_LABELS: Set[str] = {
    # Plucked string
    "Plucked string instrument", "Guitar", "Electric guitar", "Bass guitar",
    "Acoustic guitar", "Steel guitar, slide guitar", "Banjo", "Sitar",
    "Mandolin", "Zither", "Ukulele",
    # Keyboard
    "Keyboard (musical)", "Piano", "Electric piano", "Clavinet",
    "Rhodes piano", "Organ", "Electronic organ", "Hammond organ",
    "Synthesizer", "Sampler", "Mellotron", "Harpsichord",
    # Percussion
    "Percussion", "Drum kit", "Drum machine", "Drum", "Snare drum",
    "Bass drum", "Timpani", "Tabla", "Cymbal", "Hi-hat", "Crash cymbal",
    "Cowbell", "Wood block", "Tambourine", "Rattle (instrument)",
    "Maraca", "Gong", "Tubular bells", "Mallet percussion",
    "Marimba, xylophone", "Glockenspiel", "Vibraphone", "Steelpan",
    # Brass
    "Brass instrument", "French horn", "Trumpet", "Trombone", "Cornet",
    "Bugle",
    # Bowed string
    "Bowed string instrument", "String section", "Violin, fiddle",
    "Pizzicato", "Cello", "Double bass",
    # Woodwind
    "Wind instrument, woodwind instrument", "Flute", "Saxophone",
    "Clarinet", "Oboe", "Bassoon",
    # Other
    "Harp", "Choir", "Harmonica", "Accordion", "Bagpipes",
    "Didgeridoo", "Shofar", "Theremin", "Singing bowl", "Orchestra",
    "Musical ensemble",
}

# Storage cutoffs — noise floor, NOT a semantic presence threshold.
STORE_TOP_N = 20
STORE_MIN_SCORE = 0.01

# Full-track tagging: 10s windows tiled every STRIDE_SECONDS, max-aggregated
# per label — every writer of an instruments record tags this way, so the
# scores stay comparable.
STRIDE_SECONDS = 30

# Methodology version stamped on track_instruments rows and bound into their
# seal (the record format is record_sig.INSTRUMENTS_RECORD_VERSION, apart):
#   1 — a single 10 s window of the middle 30 s
#   2 — 10 s windows every STRIDE_SECONDS plus a tail window, max over the
#       two models and the windows, the top STORE_TOP_N at or above
#       STORE_MIN_SCORE (2026-07-03, as audio_features v2 named it)
# Bumped with a model, the windows, the stride or the storage cut.
INSTRUMENTS_ANALYSIS_VERSION = 2

DEFAULT_THRESHOLD = 0.10

# Read-time presence thresholds, keyed by the lowercased DB label.
# The single source of truth for every instruments reader (discovery
# engine, search filters, MCP/CLI display, assistant prompt). Labels not
# listed here use DEFAULT_THRESHOLD.
#
# Recalibrated 2026-07-03 on the FULL-TRACK backfill (windowed max).
# Whole-track coverage removed the vocal-masking that once forced a
# lowered saxophone threshold (vocal "Careless Whisper" 0.111 -> 0.63,
# "Smooth Operator" 0 -> 0.116): saxophone is back on the default, its
# 0.10-0.15 band spot-checked 10/10 clean.
INSTRUMENT_THRESHOLDS: Dict[str, float] = {
    # Synth pads/arpeggios read as accordion (Annie Lennox 0.15, Schulze
    # 0.24): the 0.10-0.25 band is ~half noise. Real bandoneon/accordion
    # (Gotan Project, Paul Mauriat) sits at the top of it.
    "accordion": 0.25,
}


def threshold_for(label: str) -> float:
    """Presence threshold for a lowercased instruments JSONB key."""
    return INSTRUMENT_THRESHOLDS.get(label.lower(), DEFAULT_THRESHOLD)


def present_instruments(instruments: Optional[Dict[str, float]]) -> Dict[str, float]:
    """Stored raw-score dict → only the labels passing their read thresholds."""
    if not instruments:
        return {}
    return {k: v for k, v in instruments.items() if v >= threshold_for(k)}


def _passt_checkpoint() -> Path:
    import torch
    return Path(torch.hub.get_dir()) / "checkpoints" / PASST_CHECKPOINT_URL.rsplit("/", 1)[1]


def _passt_stamp(path: Path) -> str:
    st = path.stat()
    return f"{PASST_CHECKPOINT_SHA256} {st.st_size} {st.st_mtime_ns}"


def _passt_verdict(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def pinned_passt_checkpoint() -> Path:
    """The PaSST checkpoint where hear21passt looks for it, put there only
    once it is the pinned file. A file found there is hashed once and its
    verdict kept beside it, keyed by its size and modification time; one
    that is not the pinned file is fetched again. A fetch, run outside
    model_cache._factory_lock (InstrumentEnsembleTagger.fetch)."""
    import dump_common
    path = _passt_checkpoint()
    verdict = _passt_verdict(path)
    if path.exists():
        if verdict.exists() and verdict.read_text(encoding="ascii") == _passt_stamp(path):
            return path
        if dump_common.sha256_file(str(path)) == PASST_CHECKPOINT_SHA256:
            verdict.write_text(_passt_stamp(path), encoding="ascii")
            return path
        logger.warning("The PaSST checkpoint at %s is not the pinned file: fetching it again", path)
        path.unlink()
    part = path.with_name(path.name + ".part")
    dump_common.download_resumable(PASST_CHECKPOINT_URL, str(part), label="PaSST checkpoint")
    try:
        dump_common.verify_sha256(str(part), PASST_CHECKPOINT_SHA256)
    except RuntimeError:
        part.unlink()
        raise
    os.replace(part, path)
    verdict.write_text(_passt_stamp(path), encoding="ascii")
    return path


def held_passt_checkpoint() -> Path:
    """The pinned PaSST checkpoint as pinned_passt_checkpoint left it, its
    verdict beside it, read without fetching or hashing: the pair's load runs
    under model_cache._factory_lock. Raises OSError where it is not there or
    has changed since its verdict — hear21passt would fetch a file of its
    own, unchecked."""
    path = _passt_checkpoint()
    verdict = _passt_verdict(path)
    if not (path.exists() and verdict.exists()
            and verdict.read_text(encoding="ascii") == _passt_stamp(path)):
        raise OSError(f"The pinned PaSST checkpoint is not at {path} (fetch it first)")
    return path


class InstrumentEnsembleTagger:
    """AST + PaSST ensemble. Call load() once, then tag(audio_48k) per track."""

    AST_MODEL_NAME = "MIT/ast-finetuned-audioset-10-10-0.4593"
    AST_SR = 16000
    PASST_SR = 32000
    WINDOW_SECONDS = 10

    def __init__(self, device: Optional[str] = None):
        from device import get_device
        self.device = device or get_device()
        if self.device == "cpu":
            logger.warning("No GPU accelerator detected; AST/PaSST will be slow on CPU")

        self.ast = None
        self.ast_extractor = None
        self.passt = None
        self.instrument_ids: List[int] = []
        self.id2label: Dict[int, str] = {}
        # Map original AudioSet label -> lowercase key used in DB
        self._label_lower: Dict[str, str] = {}

    @classmethod
    def fetch(cls) -> None:
        """What load() reads, on the disk: AST's pinned snapshot and the
        pinned PaSST checkpoint, fetched where missing — outside
        model_cache._factory_lock, which load() runs under."""
        import model_cache
        model_cache.fetch(cls.AST_MODEL_NAME)
        model_cache.one_at_a_time("PaSST", pinned_passt_checkpoint)

    def load(self):
        if self.ast is not None and self.passt is not None:
            return
        try:
            from hear21passt.base import get_basic_model as _passt_get_basic_model
        except ImportError:
            raise RuntimeError(
                "hear21passt not installed. "
                "Add `hear21passt>=0.0.26` to requirements and rebuild the backend image."
            )
        import torch
        from transformers import ASTFeatureExtractor, ASTForAudioClassification

        from device import attn_implementation, get_model_dtype
        dtype = get_model_dtype(self.device)

        import model_cache
        logger.info("Loading AST model: %s on %s (%s)", self.AST_MODEL_NAME, self.device, dtype)
        self.ast_extractor = model_cache.from_hub(ASTFeatureExtractor.from_pretrained,
                                                  self.AST_MODEL_NAME)
        # Eager on MPS: its SDPA keeps 8 bytes a score for every batch size a
        # forward has had (1.7 GB for the 12 windows of tag_full_track) until
        # the process ends: the graph cache is the process's, not the model's
        self.ast = model_cache.from_hub(
            ASTForAudioClassification.from_pretrained, self.AST_MODEL_NAME,
            torch_dtype=dtype, attn_implementation=attn_implementation(self.device),
        )
        self.ast = self.ast.to(self.device).eval()
        self.id2label = self.ast.config.id2label

        self.instrument_ids = [
            idx for idx, lbl in self.id2label.items()
            if lbl in AST_INSTRUMENT_LABELS
        ]
        for idx in self.instrument_ids:
            self._label_lower[self.id2label[idx]] = self.id2label[idx].lower()

        missing = AST_INSTRUMENT_LABELS - {self.id2label[i] for i in self.instrument_ids}
        if missing:
            logger.warning(
                "Ensemble: %d curated labels not in AudioSet config: %s",
                len(missing), sorted(missing),
            )
        logger.info("Ensemble: %d instrument classes resolved", len(self.instrument_ids))

        # PaSST: hear21passt's get_basic_model() doesn't expose torch_dtype,
        # so build in fp32 then convert. The model is small (~340MB) — the
        # transient peak is fine. Convert on BOTH half tiers (historically
        # only fp16, which left PaSST at fp32 on Ampere/MPS); the mel
        # frontend stays fp32 — torch.stft has no half kernels and bf16 mel
        # would shift scores vs the fp32-computed library baseline anyway.
        logger.info("Loading PaSST model (hear21passt, logits mode)")
        held_passt_checkpoint()
        with contextlib.redirect_stdout(io.StringIO()):
            self.passt = _passt_get_basic_model(mode="logits")
        if dtype in (torch.float16, torch.bfloat16):
            self.passt.net = self.passt.net.to(dtype)
        self.passt = self.passt.to(self.device).eval()
        # A pass that runs them stops at a module once its stop is set (B-417)
        from device import watch_forwards
        watch_forwards()

        if self.device == "cuda":
            mem = torch.cuda.memory_allocated() / 1e9
            logger.info("AST+PaSST loaded, GPU memory: %.2f GB", mem)

    def unload(self):
        import torch
        if self.ast is not None:
            del self.ast, self.ast_extractor
            self.ast = None
            self.ast_extractor = None
        if self.passt is not None:
            del self.passt
            self.passt = None
        from device import empty_cache
        empty_cache(self.device)
        logger.info("AST+PaSST unloaded")

    @staticmethod
    def _fit_window(audio, sr: int, want_seconds: int):
        import numpy as np
        want = sr * want_seconds
        if len(audio) >= want:
            return audio[:want]
        return np.pad(audio, (0, want - len(audio)))

    def _ast_probs(self, windows_16k) -> "np.ndarray":
        """Sigmoid probs for a batch of 10s 16kHz windows → (N, classes)."""
        import torch

        from device import autocast, cast_inputs
        wins = [self._fit_window(w, self.AST_SR, self.WINDOW_SECONDS) for w in windows_16k]
        inputs = self.ast_extractor(wins, sampling_rate=self.AST_SR, return_tensors="pt")
        inputs = cast_inputs(inputs, self.ast.dtype)
        inputs = {k: v.to(self.device) for k, v in inputs.items()}
        with torch.no_grad(), autocast(self.device):
            logits = self.ast(**inputs).logits
        # sigmoid in fp32 — fp16 saturates around |x|>10 and clips probabilities
        return torch.sigmoid(logits.float()).cpu().numpy()

    def _passt_probs(self, windows_32k) -> "np.ndarray":
        import numpy as np
        import torch

        from device import autocast
        wins = [self._fit_window(w, self.PASST_SR, self.WINDOW_SECONDS) for w in windows_32k]
        passt_dtype = next(self.passt.parameters()).dtype
        tensor = torch.from_numpy(np.stack(wins)).to(self.device, dtype=passt_dtype)
        with torch.no_grad(), autocast(self.device), contextlib.redirect_stdout(io.StringIO()):
            logits = self.passt(tensor)
        return torch.sigmoid(logits.float()).cpu().numpy()

    def _top_scores(self, ast_probs, passt_probs) -> Dict[str, float]:
        """Per-window ensemble max over models, then max over windows, then
        the storage cut (top-N above the noise floor)."""
        results: Dict[str, float] = {}
        for idx in self.instrument_ids:
            score = max(float(ast_probs[:, idx].max()), float(passt_probs[:, idx].max()))
            if score >= STORE_MIN_SCORE:
                results[self._label_lower[self.id2label[idx]]] = round(score, 3)
        top = sorted(results.items(), key=lambda x: -x[1])[:STORE_TOP_N]
        return dict(top)

    def _window_starts(self, total_seconds: float):
        """Window start offsets (s): every STRIDE_SECONDS, plus a tail window
        so an outro solo isn't missed when the last stride overshoots."""
        w, stride = self.WINDOW_SECONDS, STRIDE_SECONDS
        if total_seconds <= w:
            return [0]
        starts = list(range(0, int(total_seconds - w) + 1, stride))
        tail = total_seconds - w
        if tail - starts[-1] >= stride / 2:
            starts.append(int(tail))
        return starts

    def tag(self, audio_48k) -> Dict[str, float]:
        """Single-window tag (first 10s of the given segment) — the scanner's
        legacy entry point; see tag_full_track for whole-track coverage.

        Returns {lowercase_label: max(ast, passt)} — the raw top-STORE_TOP_N
        distribution above the STORE_MIN_SCORE noise floor, sorted by score
        descending. Deliberately NOT presence-filtered: readers decide
        presence against INSTRUMENT_THRESHOLDS. A near-empty dict is a valid
        result for silence-like audio.
        """
        if self.ast is None or self.passt is None:
            raise RuntimeError("Call load() before tag()")
        import librosa
        a16 = librosa.resample(audio_48k, orig_sr=48000, target_sr=self.AST_SR)
        a32 = librosa.resample(audio_48k, orig_sr=48000, target_sr=self.PASST_SR)
        return self._top_scores(self._ast_probs([a16]), self._passt_probs([a32]))

    def tag_full_track(self, audio_48k, batch_size: int = 12) -> Dict[str, float]:
        """Whole-track tag: 10s windows every STRIDE_SECONDS (+tail window),
        max-aggregated per label across windows. Same storage contract as
        tag().

        A single 10s window misses instruments that only play in another part
        of the piece (a sax solo two minutes later, the loud act of a
        multi-act track) — max over tiled windows keeps the best moment of
        every label. Windows are sliced AFTER one whole-track resample per
        model rate; batched forwards keep the GPU fed.
        """
        if self.ast is None or self.passt is None:
            raise RuntimeError("Call load() before tag_full_track()")
        import librosa
        import numpy as np

        import model_cache
        a16 = librosa.resample(audio_48k, orig_sr=48000, target_sr=self.AST_SR)
        a32 = librosa.resample(audio_48k, orig_sr=48000, target_sr=self.PASST_SR)
        starts = self._window_starts(len(audio_48k) / 48000.0)

        ast_all, passt_all = [], []
        for i in range(0, len(starts), batch_size):
            chunk = starts[i:i + batch_size]
            model_cache.commit_for_forward("tagger", self.device, len(chunk))
            wins16 = [a16[s * self.AST_SR:(s + self.WINDOW_SECONDS) * self.AST_SR] for s in chunk]
            wins32 = [a32[s * self.PASST_SR:(s + self.WINDOW_SECONDS) * self.PASST_SR] for s in chunk]
            ast_all.append(self._ast_probs(wins16))
            passt_all.append(self._passt_probs(wins32))
        return self._top_scores(np.concatenate(ast_all), np.concatenate(passt_all))
