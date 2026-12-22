"""Process-wide singleton for sentence-transformers text embedding models.

BGE-M3 loads in 0.8-2.7 s and holds ~1.1 GiB on a card, ~1.5 GiB in RAM on
a CPU (most of it a mapping of its weights file; measured 2026-11-28).
Multiple subsystems need it: TextEmbeddingGenerator (track metadata),
LyricsEmbeddingGenerator (track lyrics), _BaseEnrichmentGenerator (artist
bios, genre descriptions), and search/discovery handlers (query encoding).
The model is loaded once on first acquire and shared; how long it stays is
model_cache's residency (kept, or given back when no work holds it —
release()).

Every caller, the search queries too, goes through encode, which shapes the
forwards for the device the encoder runs on: on a CPU runs of texts of about
one length (_runs); on MPS, where the model loads with eager attention
(device.attn_implementation), a shape of a closed set — a rung of lengths, a
power of two of texts (_rungs); elsewhere the batches the caller asks. One
model, the lane's: no copy of it is loaded elsewhere for a text the device
should not take (B-25) — a pass's text is at most a chunk of the encoder's own
count (chunked), which the device takes alone, and a query at most a chunk of
the index it searches (encode_query, B-18).
"""

import logging
import math
import threading
from bisect import bisect_left
from collections import deque
from typing import Dict, List, Optional, Set, Tuple

import numpy as np

# Top-level import: sentence_transformers transitively touches the transformers
# lazy-module loader, which is not thread-safe. Lazy import here would race
# with sibling CLAP pre-warm (`from transformers import ClapProcessor`) and
# intermittently fail with ImportError.
from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[Tuple[str, str], object] = {}
# The precision each loaded copy computes at, by its key, as its load chose
# it (device.get_model_dtype): a lyric vector's sealed record names it
# (record_sig.LYRICS_PRECISIONS). Set by the load, dropped with the copy.
_precision: dict[Tuple[str, str], str] = {}
_PRECISION_NAMES = {"torch.float32": "fp32", "torch.bfloat16": "bf16", "torch.float16": "fp16"}


def get_text_embedder(model_name: str, device: str):
    """Acquire process-wide singleton SentenceTransformer.

    Loads on first call; subsequent calls return the same instance. Its
    files are fetched first where the cache lacks them, outside
    model_cache._factory_lock (model_cache.fetch); the construction holds that
    lock: transformers' loading patches process-wide state, so no other load
    of the process runs beside it — and a caller for the same key waits on it
    and finds the model loaded.
    """
    import model_cache
    key = (model_name, device)
    with _lock:
        model = _cache.get(key)
    if model is not None:
        return model
    model_cache.fetch(model_name)
    with model_cache._factory_lock:
        with _lock:
            model = _cache.get(key)
        if model is None:
            from device import get_model_dtype
            model = _load(model_name, device)
            with _lock:
                _cache[key] = model
                _precision[key] = _PRECISION_NAMES[str(get_model_dtype(device))]
            model_cache.after_load("text")
    return model


def precision(model_name: str, device: str) -> Optional[str]:
    """The precision the copy loaded for (`model_name`, `device`) computes
    at; None for one this module did not load."""
    with _lock:
        return _precision.get((model_name, device))


def release() -> list:
    """Every loaded copy dropped from the cache, handed to model_cache's
    give-back, which frees them."""
    with _lock:
        dropped = list(_cache.values())
        _cache.clear()
        _precision.clear()
    for model in dropped:
        _part_from_card(model)
    return dropped


def _part_from_card(model) -> None:
    # sentence-transformers' model and its model card refer to each other:
    # parted, the model goes with its last reference; a cycle of another kind
    # waits for no full collection either
    card = getattr(model, "model_card_data", None)
    if card is not None:
        card.model = None


def _load(model_name: str, device: str):
    """The model loaded, its caller holding model_cache._factory_lock."""
    from device import get_model_dtype
    dtype = get_model_dtype(device)
    logger.info(f"Loading text embedding model: {model_name} on {device} ({dtype})")
    import model_cache
    model = model_cache.from_hub(SentenceTransformer, model_name, device=device,
                                 model_kwargs=_model_kwargs(device, dtype))
    logger.info(f"Text embedding model loaded ({dtype})")
    # A pass that runs it stops at a module once its stop is set (B-417)
    from device import watch_forwards
    watch_forwards()
    return model


def _model_kwargs(device: str, dtype) -> dict:
    """The model_kwargs of a load on `device` at `dtype`. The tier dtype where
    it is a half: loaded directly at it (historically fp32-always on bf16
    tiers — +1.1 GB VRAM; then briefly load-fp32-then-convert, which left the
    freed fp32 weights parked in the caching allocator as ~2.3 GB of
    reserved-but-idle VRAM until an empty_cache); ST >=5.x casts bf16 back to
    float32 before the numpy conversion in encode(), so callers see identical
    output dtype. And the device's attention (device.attn_implementation)."""
    import torch
    from device import attn_implementation
    kwargs = {}
    if dtype in (torch.float16, torch.bfloat16):
        kwargs["torch_dtype"] = dtype
    attention = attn_implementation(device)
    if attention:
        kwargs["attn_implementation"] = attention
    return kwargs


class OutOfMemory(RuntimeError):
    """The device is full for the text encoder: a text of a few tokens did not
    fit either. The pass stops there, and what it did not embed is selected
    again by the next one."""


# Tried alone after a text that did not fit alone: whether the device can take
# a text at all tells a text too long for what it has free from a full device —
# never a text of the batch, whose fit depends on the batch (a pass whose
# first batch held only long texts stopped there on every pass)
_CANARY = "a"
_CANARY_TOKENS = 3      # with its two ends

# MPS builds a forward's B x H x L x L attention scores in device memory,
# whichever attention it runs (SDPA's graph, eager's tensors: the device's, not
# the implementation's). Eager they are PyTorch tensors, ~8 bytes a score while
# the forward runs (7.3 to 8.6 measured at 268M to 806M scores), and they stay
# in PyTorch's cache until empty_cache (a tensor of 512 MiB or more in a heap
# of its own). A forward is cut to a share of the device's working set. The
# cost charged a score of a forward of several texts is the generous 40 it has
# always been, not the 8: at 10 a pass was slower (its bigger groups pad more:
# 0.13 -> 0.21 s a chunk) and, without the empty_cache after each forward, the
# cache grew to 12 GiB inside one pass. A text past what several may take
# goes alone, charged eager's own cost with a margin, 10 a score: a chunk of
# 2,000 tokens alone is ~0.6 GB, within the share of an 8 GB Mac's working set
# (2,113 tokens alone). Such a text went to a copy of the encoder on the CPU
# until 2026-12-05, 2.3 GB more RAM for the rest of the pass (B-25).
_MATERIALIZES_ATTENTION = {"mps"}
_ATTENTION_SHARE = 1 / 8        # of the device's working set, for one forward
_BYTES_PER_SCORE = 40
_BYTES_PER_SCORE_ALONE = 10

# MPS also keeps, for every (batch, length) a forward has had, the graphs of
# its ops on the HOST heap: 4 to 7 MB and some 60,000 allocations a shape for
# this encoder (torch 2.12, measured 2026-10-26), none of it ever given back —
# torch has no way to evict that cache, and empty_cache does not touch it. A
# forward padded to its own longest text is a new shape at nearly every turn:
# 1,746 shapes, ~10.8 GB, in 28 passes of a node. So a forward on MPS has only
# a shape of a closed set: its length a rung of the ladder (_rungs: a text is
# padded up to the first rung at or above its own, and the attention mask
# leaves its vector as it was, to bf16), its batch a power of two. The ladder
# ends at the lesser of the longest text the share admits alone, which the
# machine decides, and the longest the encoder takes at all: at most 51 shapes
# at the working set of a 24 GB Mac and a batch of 16 (82 on a 64 GB Mac) — 12
# of them rungs past what several texts may take, a text alone each, met only
# by a text that long — ~0.3 GB for good. A rung's texts are of one length,
# where a forward used to pack a short text after a long one, so a pass is no
# slower for it: 10 % faster (a pass of 500 bios: 55 s against 61). Steps of
# 128 tokens were no faster, and steps of 192, a ladder fitted to a node's
# lengths in ten rungs, and one of nine coarse rungs were 8, 11 and 19 % slower
# (measured).
_FIRST_RUNGS = (64, 128, 256)
_RUNG_STEP = 160                # tokens, from the last of those up to the top

# A CPU pays for a forward's pad tokens as for its words, and for reading the
# encoder's weights once a forward, however many texts it carries: so its
# forwards are runs of texts of about one length (_runs). Against the caller's
# padded batch, on an x86 machine (the node's image, the arms interleaved in
# one process; EMBED-CPU-1, 2026-12-10): track texts, 16 a batch, 1.17x at 2
# threads, 1.00x at 8 and 1.05x at 16, where a text a forward ran 1.05x, 0.77x
# and 0.80x; bios, 4 rows a batch, 1.92x, 1.91x and 1.76x, at 0.97x, 1.06x and
# 0.99x of a chunk a forward. A spread of 10 % ran the tracks at 0.95x at 8
# threads; one of 50 %, the bios at 0.93x of a chunk a forward at 2. The
# vectors are the same (cos >= 0.99999976)
_RUNS_OF_ONE_LENGTH = {"cpu"}
# How much longer than its shortest text a run's longest may be
_SPREAD = 0.25


def encode(model, texts: List[str], *, batch_size: int,
           device: str) -> Tuple[List[Optional[np.ndarray]], Set[int]]:
    """`texts` embedded and normalized on `model`, which runs on `device` (the
    one it was loaded on, get_text_embedder's key), as every pass of the text
    encoder asks, and the indices of the texts left out
    (None in their place): a text the device cannot take alone fails its own
    row, the rest are written. On a CPU a forward is a run of texts of about
    one length, at most the batch size (_runs). On a device that materializes
    its attention (MPS), the texts go in forwards of the closed set of shapes
    (_rungs) within its share, each forward's cache given back after it, and a
    text over what the share admits alone is left out. Out of memory, a
    forward's texts go one at a time (_encode_on); a device that does not take
    a text of a few tokens either is OutOfMemory."""
    from device import empty_cache
    if device in _RUNS_OF_ONE_LENGTH:
        lengths = _counts(model, texts)
        return _in_forwards(model, texts, _runs(lengths, batch_size), lengths, device)
    if device not in _MATERIALIZES_ATTENTION:
        return _encode_on(model, texts, batch_size, device)
    out: List[Optional[np.ndarray]] = [None] * len(texts)
    forwards, too_long = _forwards(model, texts, batch_size)
    left_out = set(too_long)
    for i in too_long:
        logger.debug("A text of %d characters is over what %s takes alone", len(texts[i]), device)
    for rung, group in forwards:
        vectors, left = _encode_on(model, [texts[i] for i in group], len(group), device, rung)
        # The forward's scores are in PyTorch's cache now, none in use: across
        # forwards of different sizes that cache grew to 12 GiB inside one pass
        # at a relaxed share. Given back where the forward ends
        empty_cache(device)
        for j, i in enumerate(group):
            out[i] = vectors[j]
        left_out.update(group[j] for j in left)
    return out, left_out


class Batches:
    """The starts of a text pass's batches, in order (a console's progress
    bar beside them). A batch whose forward was cut (encode_at_seams) is
    taken again first, at the loop's next turn: after the pass's seam —
    which ends the pass, or waits the music out, a person's run — and after
    its load there, never inside the batch's own try. A pass with no seam
    (cancel_flag None: a stream's lyrics) ends at a cut: nothing would wait
    for the music, and its next forward would be cut at once."""

    def __init__(self, total: int, size: int, cancel_flag, desc: str):
        from tqdm import tqdm
        self._starts = deque(range(0, total, size))
        self._seamed = cancel_flag is not None
        self._bar = tqdm(total=len(self._starts), desc=desc, unit="batch")

    def __iter__(self):
        try:
            while self._starts:
                start = self._starts.popleft()
                self._bar.update(1)
                yield start
        finally:
            self._bar.close()

    def again(self, start: int) -> None:
        if not self._seamed:
            self._starts.clear()
            return
        self._starts.appendleft(start)
        self._bar.update(-1)


def encode_at_seams(encode, texts: List[str], db, batches: Batches, start: int):
    """`encode(texts)` for the batch at `start`, or None where the pass's
    stop cut its forward (device.ForwardCut: the music, the quiet hours, a
    Stop — whatever its `cut_forwards` reads): nothing of the batch encoded,
    the transaction ended as at every seam, and the batch put back to be
    taken again after the seam (Batches.again)."""
    from device import ForwardCut
    try:
        return encode(texts)
    except ForwardCut:
        db.commit()
        batches.again(start)
        return None


def encode_query(model, text: str, *, device: str, max_tokens: int) -> np.ndarray:
    """A search query's normalized vector, its text cut to `max_tokens` of the
    encoder's own tokens (_start), the bound of the chunks of the index it
    searches: a query is never a text the device would not take as it takes
    theirs, whoever asks (B-18). Discovery's binder cuts a query at 255
    characters, which bounds no tokens: 70 of English, 162 of Chinese, 1,022
    of U+FDFA, whose NFKC is 18 characters (measured 2026-12-05). Through the
    forwards of a pass's texts: on MPS a query is a shape of the closed set
    like any other, not one more for the host to keep until the process ends.
    A query the device cannot take fails."""
    vectors, left_out = encode(model, [_start(model, text, max_tokens)], batch_size=1,
                               device=device)
    if left_out:
        raise OutOfMemory(f"a query of {len(text)} characters does not fit on {device} alone")
    return vectors[0]


# Texts counted a group at a time: a group is padded to its longest, and a word
# of a script written without spaces may be the encoder's whole 8,192 tokens
_COUNT_GROUP = 256


def _counts(model, texts: List[str]) -> List[int]:
    """Each text's tokens, its two ends included, as the encoder counts them:
    model.preprocess, sentence-transformers' own tokenization at the settings
    every text of the index was made with — a call of the tokenizer with
    settings of its own would change them under another thread's search
    ("Already borrowed"). A text past the encoder's max_seq_length reads at
    it: the tokenizer cuts it there."""
    out: List[int] = []
    for i in range(0, len(texts), _COUNT_GROUP):
        mask = model.preprocess(texts[i:i + _COUNT_GROUP])["attention_mask"]
        out += [int(n) for n in mask.sum(1)]
    return out


def chunked(model, text: str, max_tokens: int) -> List[str]:
    """`text` in chunks of at most `max_tokens` tokens by the encoder's own
    count (_counts) — under what every device takes alone, so no text of a
    pass is over it on any machine, whatever its script — as even as its words
    allow: the text itself when it fits; else its words over about the fewest
    chunks that hold them, joined by one space (whitespace collapsed, as it
    always was), a word longer than what is left of a chunk (a script written
    without spaces) cut there, its rest going on in the next. The encoder's
    tokens never cross a space, so a chunk's tokens are its words' and its two
    ends: each word is counted alone."""
    words = text.split()
    if not words:
        return []
    whole, ends = _counts(model, [text, ""])
    if whole <= max_tokens:
        return [text]
    budget = max_tokens - ends
    sizes = [n - ends for n in _counts(model, words)]
    per_chunk = math.ceil(sum(sizes) / math.ceil(sum(sizes) / budget))
    chunks: List[str] = []
    held: List[str] = []
    tokens = 0
    for word, size in zip(words, sizes):
        if held and size <= budget and tokens + size > per_chunk:
            chunks.append(" ".join(held))
            held, tokens = [], 0
        while tokens + size > budget:
            head, word = _cut(model, word, budget - tokens + ends)
            chunks.append(" ".join(held + [head] if head else held))
            held, tokens = [], 0
            size = _counts(model, [word])[0] - ends
        held.append(word)
        tokens += size
    if held:
        chunks.append(" ".join(held))
    return chunks


def _start(model, text: str, max_tokens: int) -> str:
    """The longest start of `text` the encoder counts within `max_tokens`:
    the text itself, else its first words joined by one space and as much of
    the next as fits."""
    whole, ends = _counts(model, [text, ""])
    if whole <= max_tokens:
        return text
    budget = max_tokens - ends
    # a word is a token at the least: no more of them than that are counted
    words = text.split()[:budget]
    kept: List[str] = []
    tokens = 0
    for word, n in zip(words, _counts(model, words)):
        if tokens + n - ends > budget:
            head, _ = _cut(model, word, budget - tokens + ends)
            return " ".join(kept + [head] if head else kept)
        kept.append(word)
        tokens += n - ends
    return " ".join(kept)


def _cut(model, word: str, limit: int) -> Tuple[str, str]:
    """`word`, which the encoder counts over `limit` tokens with its two ends,
    at the longest start of it within them ("" where its first character is
    over), found by halves: (that start, the rest)."""
    fits, over = 0, len(word)
    while over - fits > 1:
        mid = (fits + over) // 2
        if _counts(model, [word[:mid]])[0] <= limit:
            fits = mid
        else:
            over = mid
    return word[:fits], word[fits:]


def _rungs(share: float, longest: int) -> Tuple[int, ...]:
    """The lengths a forward may have on this machine: _FIRST_RUNGS, then steps
    of _RUNG_STEP tokens, up to the longest text the share admits alone, and not
    past `longest`, what the encoder takes at all (its max_seq_length: the
    tokenizer cuts every text there, and a text padded beyond its position table
    does not run) — the last rung, which the machine decides: a text between the
    last step and it is padded to it and runs alone (as every text there did,
    more or less)."""
    top = min(math.isqrt(int(share)), longest)
    rungs = [r for r in _FIRST_RUNGS if r < top]
    rung = _FIRST_RUNGS[-1] + _RUNG_STEP
    while rung < top:
        rungs.append(rung)
        rung += _RUNG_STEP
    return tuple(rungs) + (top,)


def _forwards(model, texts: List[str],
              batch_size: int) -> Tuple[List[Tuple[int, List[int]]], List[int]]:
    """The texts' forwards on a device that materializes its attention —
    (rung, indices), the longest rung first: the texts of a rung in forwards of
    a power of two of them, as many as the batch size and the share allow — of
    one text, on a rung over what the share admits for several — a remainder
    split (11 = 8 + 2 + 1) so that no forward needs a row of nothing — and the
    texts whose attention exceeds the share even alone."""
    from device import available_accel_memory_gb
    lengths = _counts(model, texts)
    heads = model[0].auto_model.config.num_attention_heads
    # a forward's texts times its padded length squared: for several texts,
    # and for one alone at eager's own cost
    share = available_accel_memory_gb() * 1e9 * _ATTENTION_SHARE / heads
    several = share / _BYTES_PER_SCORE
    rungs = _rungs(share / _BYTES_PER_SCORE_ALONE, model.max_seq_length)
    by_rung: Dict[int, List[int]] = {}
    too_long: List[int] = []
    for i in sorted(range(len(texts)), key=lambda i: -lengths[i]):
        if lengths[i] > rungs[-1]:
            too_long.append(i)
        else:
            by_rung.setdefault(rungs[bisect_left(rungs, lengths[i])], []).append(i)
    forwards: List[Tuple[int, List[int]]] = []
    for rung in sorted(by_rung, reverse=True):
        left = by_rung[rung]
        cap = _power_of_two_within(max(1, min(batch_size, int(several // rung ** 2))))
        while left:
            size = min(cap, _power_of_two_within(len(left)))
            forwards.append((rung, left[:size]))
            left = left[size:]
    return forwards, too_long


def _power_of_two_within(n: int) -> int:
    return 1 << (n.bit_length() - 1)


def _runs(lengths: List[int], batch_size: int) -> List[List[int]]:
    """The forwards on a CPU of texts of `lengths` tokens, by their indices:
    sorted by length, a run while its longest is within _SPREAD of its
    shortest, and at most `batch_size` texts."""
    forwards: List[List[int]] = []
    for i in sorted(range(len(lengths)), key=lambda i: lengths[i]):
        run = forwards[-1] if forwards else None
        if run and len(run) < batch_size and lengths[i] <= lengths[run[0]] * (1 + _SPREAD):
            run.append(i)
        else:
            forwards.append([i])
    return forwards


def _in_forwards(model, texts: List[str], forwards: List[List[int]], lengths: List[int],
                 device: str) -> Tuple[List[Optional[np.ndarray]], Set[int]]:
    """`texts` of `lengths` tokens on `model`, a forward each of `forwards`
    (indices), each vector in its text's place (_encode_on)."""
    out: List[Optional[np.ndarray]] = [None] * len(texts)
    left_out: Set[int] = set()
    for group in forwards:
        vectors, left = _encode_on(model, [texts[i] for i in group], len(group), device,
                                   lengths=[lengths[i] for i in group])
        for j, i in enumerate(group):
            out[i] = vectors[j]
        left_out.update(group[j] for j in left)
    return out, left_out


def _encode_on(model, texts: List[str], batch_size: int, device: str,
               rung: Optional[int] = None,
               lengths: Optional[List[int]] = None) -> Tuple[List[Optional[np.ndarray]], Set[int]]:
    """`texts` on `model`, which runs on `device`, padded to `rung` tokens when
    it is given (the closed set of MPS: every try below, the text of a few
    tokens too, is a shape of it); their `lengths` are given on a processor,
    where every try is asked for first (_encoded). Out of device memory, the
    device's cache is freed and the texts go one at a time: one that does not fit alone is left
    out — too long for what the device has free; its row fails, the rest are
    written — unless a text of a few tokens does not fit either: a full
    device, OutOfMemory, which every later batch would meet the same (one
    error line each, 314 in one pass on 2026-10-18, which then said it was
    done)."""
    from device import empty_cache
    tokens = None if lengths is None else len(texts) * max(lengths)
    vectors, full = _encoded(model, texts, batch_size, rung, tokens)
    if full is None:
        return list(vectors), set()
    empty_cache(device)
    if len(texts) > 1:
        said = device in _one_at_a_time
        _one_at_a_time.add(device)
        (logger.debug if said else logger.warning)(
            "Text encoder out of memory on %s at %d texts a batch: such a batch goes one text at "
            "a time", device, batch_size)
    out: List[Optional[np.ndarray]] = [None] * len(texts)
    left_out: Set[int] = set()
    canary_rung = None if rung is None else min(_FIRST_RUNGS[0], rung)      # the smallest rung
    for i, text in enumerate(texts):
        if len(texts) > 1:          # a batch of one was its text alone
            one, _ = _encoded(model, [text], 1, rung, None if lengths is None else lengths[i])
            if one is not None:
                out[i] = one[0]
                continue
            empty_cache(device)
        _, full = _encoded(model, [_CANARY], 1, canary_rung, None if lengths is None else _CANARY_TOKENS)
        if full is not None:
            empty_cache(device)
            raise OutOfMemory(f"out of memory on {device}: {full}")
        left_out.add(i)
        logger.debug("A text of %d characters does not fit on %s alone", len(text), device)
    return out, left_out


def _encoded(model, texts: List[str], batch_size: int, rung: Optional[int] = None,
             tokens: Optional[int] = None) -> Tuple[Optional[np.ndarray], Optional[str]]:
    """(the vectors, None), or (None, why) when the device ran out of memory —
    on a processor, or has not what a forward of `tokens` takes
    (model_cache.commit_for_forward).
    Only the message is kept: the exception's traceback holds the tensors the
    try allocated, which the retry needs freed."""
    from device import out_of_memory
    try:
        if tokens is not None:
            import model_cache
            model_cache.commit_for_forward("text", "cpu", tokens)
        if rung is not None:
            return _padded(model, texts, rung), None
        return model.encode(texts, batch_size=batch_size, show_progress_bar=False,
                            normalize_embeddings=True), None
    except Exception as e:
        said = out_of_memory(e)
        if said is None:
            raise
        return None, said


def _padded(model, texts: List[str], rung: int) -> np.ndarray:
    """`texts` in ONE forward of len(texts) x `rung` tokens: what
    sentence-transformers' encode does for a batch, with the batch padded to
    the rung after the tokenizer. The tokenizer keeps its default settings
    for every call of every thread — a pass's and a search's meet on this one,
    and a per-call padding length would change it under the other."""
    import torch
    import torch.nn.functional as F
    with torch.inference_mode():
        features = model.preprocess(texts)
        pad = rung - features["input_ids"].shape[1]
        if pad < 0:         # cropped, not refused, by pad(): the vectors would be of fewer tokens
            raise ValueError(f"a text of {features['input_ids'].shape[1]} tokens is over its rung, {rung}")
        padding = {"input_ids": model.tokenizer.pad_token_id}
        features = {k: F.pad(v, (0, pad), value=padding.get(k, 0)) if torch.is_tensor(v) and v.dim() == 2
                    else v for k, v in features.items()}
        features = {k: v.to(model.device) if torch.is_tensor(v) else v for k, v in features.items()}
        model.eval()
        vectors = F.normalize(model(features)["sentence_embedding"], p=2, dim=1)
        return vectors.cpu().float().numpy()


# The devices whose fall-back to one text at a time was said: once a process,
# every batch of a pass may need it
_one_at_a_time: set = set()
