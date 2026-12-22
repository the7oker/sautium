"""Device + dtype selection for ML model loading and inference.

Centralises the "which accelerator do we have" logic so model loaders
and inference call-sites pick consistent device/dtype/autocast settings.

Tiers:
- CUDA Ampere+ (SM 8.0+: RTX 30xx/40xx, A100, H100): bf16. Same 2-byte
  memory and Tensor Core speed as fp16 but fp32's dynamic range — avoids
  fp16 overflow in attention scores (CLAP HTSAT encoder, BERT-like models
  with large logits).
- CUDA Turing (SM 7.5: RTX 20xx, T4): fp16. No native bf16 Tensor Cores;
  bf16 would be emulated and slower than fp16.
- CUDA Pascal/Volta and older: fp32. No Tensor Cores; fp16 gives no speedup
  and risks numerical issues.
- MPS (Apple Silicon M1/M2/M3/M4/M5): bf16. Native on the Apple Neural
  Engine and GPU; PyTorch MPS supports bf16 autocast since 2.0. Eager
  attention (attn_implementation).
- CPU: fp32. fp16 is software-emulated and slower than fp32 on x86/ARM.

torch is imported by the functions that ask it, never at this module's top:
the heavy-pass lane below is every node's, a models-off image's included,
which has no torch (artist_kin waits on it from the node's start, B-414).
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import errno
import logging
import functools
import os
import threading
from typing import TYPE_CHECKING, Callable, List, Optional

if TYPE_CHECKING:
    import torch

logger = logging.getLogger(__name__)


def get_device() -> str:
    """Pick the best available accelerator: CUDA > MPS > CPU."""
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


@functools.lru_cache(maxsize=4)
def get_model_dtype(device: str) -> torch.dtype:
    """Best inference dtype for the device. See module docstring for tiers."""
    import torch
    if device == "cuda":
        major, _ = torch.cuda.get_device_capability()
        if major >= 8:
            return torch.bfloat16
        if major == 7:  # Turing — fp16 Tensor Cores, no bf16
            return torch.float16
        return torch.float32
    if device == "mps":
        return torch.bfloat16
    return torch.float32


def attn_implementation(device: str) -> Optional[str]:
    """The attention the node's variable-shape transformers models — the text
    encoder, AST — are loaded with on `device`: "eager" on MPS, None (the
    library's own choice, SDPA) elsewhere.

    torch's MPS scaled_dot_product_attention over more than 8 tokens builds a
    graph per shape (q/k/v shape, a mask or none) that holds two fp32
    [B, H, L, L] constants — 8 bytes a score — until the process ends: the
    graph cache is never evicted, and neither empty_cache nor unloading the
    model gives them back. A text pass pads every forward to its longest text,
    so nearly every forward is a new shape: 118 shapes come to 36 GiB at that
    rate, and torch's allocator, which counts the process's whole Metal
    memory, refuses every allocation past 30.19 GiB on a 24 GB Mac (measured
    2026-10-26, torch 2.12: 8.0 bytes a score on every shape; the refusal
    reproduced at a lowered limit). Eager attention builds the scores as
    PyTorch tensors, which come back with empty_cache. Every attention still
    leaves a graph per shape on the host heap — 4 to 7 MB and ~60,000
    allocations for the text encoder, SDPA's more — which nothing gives back
    (a node, 2026-10-26: 1,746 shapes, ~10.8 GB, in 28 passes), so the
    shapes must be finite: the text encoder's are a closed set
    (text_embedder._rungs), AST's and PaSST's the batch sizes up to 12
    (37 and 56 MB for all twelve, measured). Eager is no slower than SDPA
    there (a forward 21-25 % faster). CUDA's and the CPU's SDPA stream
    (flash, memory-efficient kernels) and keep nothing per shape.
    CLAP's attention is eager already at transformers 4.57, and PaSST's is its
    own."""
    return "eager" if device == "mps" else None


def autocast(device: str):
    """Forward-pass safety wrapper matching the model dtype tier."""
    if device in ("cuda", "mps"):
        import torch
        return torch.autocast(device_type=device, dtype=get_model_dtype(device))
    return contextlib.nullcontext()


def cast_inputs(inputs: dict, dtype: torch.dtype) -> dict:
    """Cast floating-point input tensors to `dtype`; leave int tensors alone.

    When model weights are loaded with `torch_dtype=float16/bfloat16` and
    the HuggingFace processor returns fp32 tensors, the forward pass
    crashes on ops that autocast does not handle (notably `batch_norm`,
    which keeps its inputs at their declared dtype). This helper aligns
    audio/spectrogram inputs with model weights while preserving integer
    token IDs / attention masks.
    """
    import torch
    out = {}
    for k, v in inputs.items():
        if torch.is_tensor(v) and v.is_floating_point():
            out[k] = v.to(dtype)
        else:
            out[k] = v
    return out


def empty_cache(device: Optional[str] = None) -> None:
    """Return the accelerator caching-allocator's free blocks to the OS.

    CUDA and MPS both keep a high-water pool of freed buffers for reuse and do
    not hand it back on their own: the process then holds the peak of its
    batches instead of the live per-batch working set (an enrichment run on a
    24 GB Mac peaked at 28 GB on 2026-07-07, before this was called at batch
    seams on MPS; how much of that was this pool, and how much the SDPA graphs
    below, was not separated). Call at batch seams. Model weights stay
    resident — only the free cache is released, and on MPS only PyTorch's own:
    what the MPS graphs of past shapes hold, on the Metal side or the host's,
    is not in that pool (see attn_implementation). No-op on CPU; `device`
    defaults to the detected accelerator."""
    import torch
    dev = device or get_device()
    if dev == "cuda":
        torch.cuda.empty_cache()
    elif dev == "mps":
        torch.mps.empty_cache()


# What torch's RuntimeErrors say of memory it could not have (torch 2.12): CUDA
# and MPS out of memory, an MPS buffer over the device's largest, cuBLAS's
# workspace, the CPU allocator on POSIX and on Windows, a weights file's mmap
# (ENOMEM's own words)
_OUT_OF_MEMORY = ("out of memory", "invalid buffer size", "cublas_status_alloc_failed",
                  "can't allocate memory", "cannot allocate memory", "not enough memory")
# Windows has no commit left to charge ("The paging file is too small", in the
# system's language); Python gives it no errno of memory
_COMMITMENT_LIMIT = 1455


def out_of_memory(exc: Optional[BaseException]) -> Optional[str]:
    """The words of the error that says the device is out of memory for what
    was asked, or None: CUDA's own, Python's, the system's (ENOMEM, Windows'
    commit limit), or one of torch's RuntimeErrors that says so — `exc` or an
    error it was raised from, as its traceback shows them: transformers re-raises a .bin checkpoint's
    failed load (BGE-M3 ships no other weights file) as an OSError of its own,
    whose words are of no memory. The words only: an error kept past its
    handler keeps the failed try's frames and tensors, which a retry needs
    freed."""
    import torch
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if (isinstance(exc, (torch.cuda.OutOfMemoryError, MemoryError))
                or (isinstance(exc, OSError)
                    and (exc.errno == errno.ENOMEM or getattr(exc, "winerror", None) == _COMMITMENT_LIMIT))
                or (isinstance(exc, RuntimeError)
                    and any(s in str(exc).lower() for s in _OUT_OF_MEMORY))):
            return str(exc) or type(exc).__name__
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return None


class DeviceFull(RuntimeError):
    """The device is full for an audio pass: a track's forward (CLAP's, the
    tagger's) ran out of its memory, one window at a time too, and one window
    of silence did not fit either. The pass stops at that track, which stays missing for the next
    run, as a text pass stops at text_embedder.OutOfMemory (C1B1(k); B-17) —
    a full device would fail every track after it, one decode each. Its words
    only (out_of_memory), raised outside the handler: the error it replaces
    keeps the failed try's frames and tensors."""


def available_accel_memory_gb() -> float:
    """Memory actually usable for a batch, in GB.

    - CUDA: FREE dedicated VRAM (mem_get_info). We size to fit VRAM and avoid
      spilling to WDDM shared memory, which is 10-100x slower than VRAM.
    - MPS: the recommended working set on unified memory (shared with the OS;
      there is no hard limit — overshoot silently swaps — so we stay under it).
    - CPU: available system RAM.

    Override with SAUTIUM_ACCEL_MEMORY_GB to test another machine's profile
    (e.g. simulate a 16 GB laptop on a 32 GB dev box)."""
    override = os.environ.get("SAUTIUM_ACCEL_MEMORY_GB")
    if override:
        return float(override)
    import torch
    if torch.cuda.is_available():
        free, _total = torch.cuda.mem_get_info()
        return free / 1e9
    if get_device() == "mps":
        try:
            return torch.mps.recommended_max_memory() / 1e9
        except Exception:
            pass
    import psutil
    return psutil.virtual_memory().available / 1e9


# Cost model for the audio pipeline: peak ≈ FIXED + COST_PER_MIN × batch_minutes.
# MPS calibrated on an M-series node: a full 759-track run at a 10-min budget
# peaked 13 GB, and the default 40-min budget peaks ~21 GB → fixed 10, cost 0.30
# (unified memory holds the whole-track audio buffers too, so the per-minute
# cost is high). CUDA sizes to free VRAM (audio buffers live in system RAM
# there, so the VRAM per-minute cost is low); its budget is capped at the tuned
# 40-min default so the master node is unchanged and only low-VRAM cards shrink.
# CUDA/CPU coefficients are provisional pending calibration.
_BUDGET_PARAMS = {
    "mps":  dict(fixed=10.0, cost_per_min=0.30, min_min=5, max_min=60),
    "cuda": dict(fixed=4.0, cost_per_min=0.12, min_min=5, max_min=40),
    "cpu":  dict(fixed=6.0, cost_per_min=0.30, min_min=5, max_min=40),
}


def audio_batch_budget_seconds(reserve_gb: float = 0.0) -> int:
    """Per-batch audio-seconds sized to the accelerator's free memory so the
    predicted peak stays under it: big machines get big batches (throughput),
    tight ones get small batches (no swap/OOM). Replaces the static 40/10-min
    split. `reserve_gb` is memory a model the pass loads later will take.
    Force a fixed value with SAUTIUM_AUDIO_BUDGET_MIN (minutes)."""
    override = os.environ.get("SAUTIUM_AUDIO_BUDGET_MIN")
    if override:
        return int(float(override) * 60)
    p = _BUDGET_PARAMS.get(get_device(), _BUDGET_PARAMS["cpu"])
    usable = available_accel_memory_gb() * 0.85 - p["fixed"] - reserve_gb
    minutes = usable / p["cost_per_min"] if usable > 0 else 0.0
    minutes = max(p["min_min"], min(p["max_min"], minutes))
    return int(minutes * 60)


# On a CPU the chunked text passes (bios, genre texts, lyrics) take this many
# rows a batch, so their seam (a hold for the music or the quiet hours, a
# give-way, a Stop) comes after about 35 s on a Pi 5: 16 random bios took 8.6 s
# each on its two-CPU share with their chunks a forward each, against 17.7 s in
# the padded forward of a batch's chunks (INT8-EMBED-1, 2026-12-09), and a
# batch's chunks go in runs of about one length there (text_embedder._runs),
# about a chunk each for random bios. The rows set the seam alone, not the
# forwards. Sized first (B-295) from a Pi's 20-30 s a bio (B-291), where a
# batch of 16 rows ran 5-15 min. The track metadata pass, a short text a row,
# keeps its batch: 16 of them run well inside that time
CPU_TEXT_ROWS = 4


def text_batch_rows(device: str, batch_size: int) -> int:
    """The rows a chunked text pass's batch takes on `device`; its chunks go
    in the forwards text_embedder.encode makes there."""
    return min(batch_size, CPU_TEXT_ROWS) if device == "cpu" else batch_size


# ── A background pass's forward stops at a layer ────────────────────────────
# A pass reads its stop at a batch's seam, and on a CPU a batch is minutes: a
# Pi 5's batch of five bio chunks took 3.5 min in fp32, and the pass ran on 56 s
# after Play while HQPlayer stuttered (B-417). So the forward itself reads the
# stop of the pass that runs it, before each module a forward calls — a hook on
# every torch module of the process (`watch_forwards`, at a model's load): a
# layer of BGE-M3 is seconds on a CPU, its largest operation a part of that —
# and a pass whose stop is set leaves the forward there: `ForwardCut`, caught where the pass
# writes its batch, which writes nothing of it and goes to its seam — the batch
# is computed again after the wait. The stop is the call's, never the model's:
# the models are shared, and a person's search or the assistant encoding on the
# same model while a pass is held reads no stop. It rides the thread that runs
# the forward (a context variable), set by the pass around its forwards
# (`cut_forwards`); a forward on another thread reads none.

_cut: contextvars.ContextVar = contextvars.ContextVar("sautium_forward_cut", default=None)


class ForwardCut(BaseException):
    """A pass's forward left between two operations: its stop was set
    (cut_forwards).
    A BaseException, as asyncio's CancelledError: a cut is no failure of the
    batch, and no `except Exception` that counts a track or a row failed
    may take it — only the pass that set the stop catches it."""


@contextlib.contextmanager
def cut_forwards(stop: Callable[[], bool]):
    """For the block, on this thread: every model's forward raises
    ForwardCut at its next module once `stop()` is true (watch_forwards). `stop` is read before each: a read of a flag or two,
    no wait and no database."""
    token = _cut.set(stop)
    try:
        yield
    finally:
        _cut.reset(token)


def _at_module(_module, _inputs) -> None:
    stop = _cut.get()
    if stop is not None and stop():
        raise ForwardCut()


_watching = False


def watch_forwards() -> None:
    """Every torch module's forward in the process reads, before it runs, the
    stop a pass set on its thread (cut_forwards) — BGE-M3's, CLAP's, AST's,
    PaSST's and any model loaded later, read nowhere a pass set none. Called
    by each model's load, under model_cache._factory_lock; once a process.
    An inference forward changes no state, so leaving it between two modules
    leaves nothing half-done."""
    global _watching
    if _watching:
        return
    import torch
    torch.nn.modules.module.register_module_forward_pre_hook(_at_module)
    _watching = True


# ── One heavy pass at a time ────────────────────────────────────────────────
# The analysis run, the background text half and a stream's analysis each size
# their work as if the accelerator were theirs alone — the audio budget above is
# a share of the whole working set — and on MPS what a forward took stays in
# PyTorch's cache past its end. Two passes at once share memory neither
# planned for. So a heavy pass holds the accelerator, the others wait their
# turn in the order they asked, a long pass gives way at its batch seams, and
# what a pass took is given back before the next one goes.


class _Lane:
    """The accelerator's heavy passes: the one that holds it, and the tickets
    of those that wait, first first."""

    def __init__(self) -> None:
        self.cv = threading.Condition()
        self.holder: Optional[str] = None
        self.thread: Optional[int] = None
        self.queue: collections.deque = collections.deque()
        self.idle: List[Callable[[], None]] = []
        self.standing: List[Callable[[], None]] = []
        self.closed = False

    def wait_turn(self, name: str, before: Optional[Callable[[], None]] = None,
                  stop: Optional[Callable[[], bool]] = None) -> bool:
        """Under cv: wait behind the passes that asked first; False when the
        node stops meanwhile, or the waiter's own `stop()` is set (its setter
        calls interrupt_waits()). `before()` runs once the ticket is in the
        queue, outside cv: the order stays the one asked in."""
        ticket = object()
        self.queue.append(ticket)
        stopped = False
        try:
            if before is not None:
                self.cv.release()
                try:
                    before()
                finally:
                    self.cv.acquire()
            while not self.closed and (self.holder is not None or self.queue[0] is not ticket):
                stopped = stop is not None and stop()
                if stopped:
                    break
                self.cv.wait()
        finally:
            self.queue.remove(ticket)
            self.cv.notify_all()
        if self.closed or stopped:
            return False
        self.holder, self.thread = name, threading.get_ident()
        return True

    def mine(self) -> bool:
        with self.cv:
            return self.thread == threading.get_ident()


_lane = _Lane()


@contextlib.contextmanager
def heavy_pass(name: str, *, wait: bool = True,
               on_wait: Optional[Callable[[bool], None]] = None,
               stop: Optional[Callable[[], bool]] = None):
    """Hold the accelerator for one heavy model pass: True inside once held.
    While a pass holds it or waits for it, the next one waits its turn — or,
    with `wait=False`, does not hold it and is False inside at once. Once the
    node stops (close_heavy_passes) every pass is False inside. The end gives
    back the allocator's free blocks, then frees the accelerator.
    `on_wait(True)` runs before a wait for its turn and `on_wait(False)`
    after it, outside the lane's lock: what the pass
    holds is not held through another's turn — the one before it may wait for
    the music as long as a listening (MODELS-RUN-1). A waiter whose `stop()`
    is set leaves the queue at interrupt_waits(), False inside."""
    lane = _lane
    waited = False
    with lane.cv:
        if lane.thread == threading.get_ident():
            raise RuntimeError(f"{name}: this thread holds the accelerator already ({lane.holder})")
        if lane.closed:
            held = False
        elif lane.holder is None and not lane.queue:
            lane.holder, lane.thread = name, threading.get_ident()
            held = True
        elif not wait:
            held = False
        else:
            logger.info("%s waits for the accelerator: %s holds it, %d before it", name,
                        lane.holder or "none", len(lane.queue))
            waited = on_wait is not None
            held = lane.wait_turn(name, before=(lambda: on_wait(True)) if waited else None,
                                  stop=stop)
    if not held:
        if waited:
            on_wait(False)
        yield False
        return
    try:
        if waited:
            on_wait(False)
        _reshare()
        yield True
    finally:
        # A pass that gave way and found the node stopping holds nothing now
        if lane.mine():
            _leave(lane)


def give_way(stop: Optional[Callable[[], bool]] = None) -> bool:
    """At a batch seam of the pass that holds the accelerator: the passes
    waiting for it go first — given back what this one took, as at its end —
    and this one holds it again after them. False once the node stops, or
    the pass's own `stop()` is set while it waits (interrupt_waits()): the
    pass ends there, holding nothing (asked again, it has nothing to give).
    A seam must not hold a write open: a pass that goes meanwhile may wait
    for it, and this one for that pass. Going on, the pass takes the
    background's share as it is now (_reshare)."""
    lane = _lane
    with lane.cv:
        holds = lane.thread == threading.get_ident()
        go_on = not lane.closed
        name = lane.holder if holds and (lane.queue or lane.closed) else None
    if name is None:
        if holds and go_on:
            _reshare()
        return go_on
    _give_back()
    with lane.cv:
        lane.holder = lane.thread = None
        lane.cv.notify_all()
        again = lane.wait_turn(name, stop=stop)
    if again:
        _reshare()
    return again


def step_out(wait: Callable[[], None], stop: Optional[Callable[[], bool]] = None) -> bool:
    """At a batch seam of the pass that holds the accelerator, for a wait
    the other passes do not share — the quiet hours, which a stream's
    analysis does not keep (QUIET-PI-1): the accelerator is given back for
    `wait()`, what asks meanwhile takes it, and this pass asks for its turn
    again after it, behind those already waiting. False as give_way's: the
    node stops, or the pass's own `stop()` is set while it waits for its
    turn — it ends there, holding nothing."""
    lane = _lane
    with lane.cv:
        name = lane.holder if lane.thread == threading.get_ident() else None
    if name is None:
        wait()
        return not lane.closed
    _leave(lane)
    wait()
    with lane.cv:
        again = lane.wait_turn(name, stop=stop)
    if again:
        _reshare()
    return again


def _reshare() -> None:
    """A background pass takes the share as it is now (B-302 (a)) at its
    entry and at each batch seam: an analysis run holds the lane for its
    whole audio half, hours on a Pi, and a dip or a weak read under way
    narrows it from its next batch."""
    import hardware_profile
    hardware_profile.reshare()


def _leave(lane: _Lane) -> None:
    try:
        _give_back()
    finally:
        with lane.cv:
            lane.holder = lane.thread = None
            lane.cv.notify_all()
            idle = []
            if not lane.queue:
                idle, lane.idle[:] = lane.idle[:], []
                if not lane.closed:
                    idle += lane.standing
    for fn in idle:
        _call(fn)


def _give_back() -> None:
    _call(empty_cache)


def _call(fn: Callable[[], None]) -> None:
    # A subscriber's failure is said with its traceback, and neither passed
    # on to the pass that happened to end nor kept from the subscribers after it
    try:
        fn()
    except Exception:
        logger.exception("After a heavy pass, %s failed", getattr(fn, "__qualname__", fn))


def heavy_pass_wanted() -> bool:
    """A pass waits for the accelerator, or the node stops: a pass that
    yields to the others stops at its next batch."""
    with _lane.cv:
        return bool(_lane.queue) or _lane.closed


def heavy_passes_closed() -> bool:
    """The node stops (close_heavy_passes): no heavy pass goes on."""
    with _lane.cv:
        return _lane.closed


def call_when_idle(fn: Callable[[], None]) -> None:
    """fn() once no pass holds the accelerator or waits for it: at once if
    none does, else in the thread of the last of them to end — once, however
    often it was asked for meanwhile. Not asked once the node stops."""
    with _lane.cv:
        if _lane.closed:
            return
        if _lane.holder is not None or _lane.queue:
            if fn not in _lane.idle:
                _lane.idle.append(fn)
            return
    _call(fn)


def on_idle(fn: Callable[[], None]) -> Callable[[], None]:
    """fn() every time the accelerator falls idle — a pass ended and none
    waits — in that pass's thread: the standing form of call_when_idle, for
    a consumer of what the passes write (an analysis run's end is its
    event). Returns what ends the subscription."""
    with _lane.cv:
        _lane.standing.append(fn)

    def off() -> None:
        with _lane.cv:
            _lane.standing.remove(fn)
    return off


def idle() -> bool:
    """No pass holds the accelerator or waits for it."""
    with _lane.cv:
        return _lane.holder is None and not _lane.queue


def interrupt_waits() -> None:
    """A waiting pass's own stop was set: every waiting pass looks at it
    again."""
    with _lane.cv:
        _lane.cv.notify_all()


def close_heavy_passes() -> None:
    """The node stops: no heavy pass goes from now on, a waiting one is told
    so (False inside heavy_pass) instead of waiting out the one ahead, and the
    one that holds the accelerator ends at its next seam (give_way)."""
    with _lane.cv:
        _lane.closed = True
        _lane.idle.clear()
        _lane.cv.notify_all()
