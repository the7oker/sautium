"""
Local query translation for the English-only CLAP text encoder.

MADLAD-400-3B-MT (google/madlad400-3b-mt, Apache 2.0) running on
**CTranslate2 int8, CPU** — 0 VRAM, ~3GB RAM, and the artifact doubles as
the future launcher-side chat translator (no torch in this module's
runtime path) and shares the runtime family with faster-whisper for the
voice roadmap. The one-time conversion (below) reads the BYO HF checkpoint
from the shared cache; the ~3GB int8 model then loads in seconds, so lazy
loading on the standard profile is painless (the torch bf16 path it
replaced held 5.5GB VRAM and cold-loaded for 3.5 minutes).

MADLAD needs NO source-language detection: the model infers the input
language itself and only the target is declared, as a `<2en>` prefix token.
That property is load-bearing — the previous NLLB setup required a source
tag, and its Cyrillic-only char heuristic silently skipped French/German/
Spanish/CJK queries (they hit CLAP untranslated, as noise). Every sound
query goes through translation when the translator is available; English
input passes as an identity translation. (LID-based alternatives were
considered and rejected for exactly this reason.)

Apache 2.0 also clears the commercial path — and permits redistributing
our own int8 conversion later so fresh nodes can skip the 12GB source
download. The contract stays text-in → text-out.
"""

import logging
import os
import time
from pathlib import Path

# Module-level so main.py's eager import resolves transformers through the
# main-thread import lock — its _LazyModule attr resolution is not
# thread-safe across sibling pre-warm threads (see main.py startup).
from transformers import AutoTokenizer

# On an Intel processor CTranslate2 packs every int8 weight for MKL, into
# buffers of about four times what it writes there. Linux gives only the pages
# written; Windows counts the whole promise against every other program: 11.8 GB
# at the load and 9.6 kept, of a 2.75 GB model (B-558). Unpacked, as it runs on
# any other make, it takes 2.8 GB, says the same words, and a warm query is
# about 0.1 s slower (measured on Linux, 2026-12-26). The library reads this
# once a process, at its first model; this module alone imports it. A value of
# the owner's stands.
os.environ.setdefault("CT2_PACKED_GEMM", "0")

logger = logging.getLogger(__name__)

MODEL_ID = "google/madlad400-3b-mt"

# Prebuilt int8 conversion (Apache 2.0, tokenizer bundled) — saves fresh
# nodes the 12GB source download + 10-min local conversion. Maintained by
# Nextcloud (ships MADLAD in their translate app). Its revision is pinned
# (model_cache.HUB_REVISIONS): verified byte-identical to our own
# conversion on the multilingual protocol (2026-07-21); a moving revision
# would let upstream silently swap weights under every fresh node.
CT2_REPO = "Nextcloud-AI/madlad400-3b-mt-ct2-int8"
# What the translator and its tokenizer read from it, by SHA-256 as
# model_cache.HUB_FILES: a snapshot without one of these is a download that
# broke off.
CT2_FILES = {
    "config.json": "90fb54962455a4e0a0bc7235c0f063d7e46d9c1a1ae003af8059809abd6aeece",
    "model.bin": "77b9fd9ab97c1259d07089b5f854393dad81bc5fb5647d3f9a5d101c94f40daa",
    "shared_vocabulary.json": "c327551ce3ca6efc7b437e11a267f79979893332dda8a1d146e2c950815193f8",
    "tokenizer_config.json": "641fc660745306dfb935f666a68f8bc10a44c39241cfb357be518fda8c09662d",
    "spiece.model": "ef11ac9a22c7503492f56d48dce53be20e339b63605983e9f27d2cd0e0f3922c",
    "tokenizer.json": "a2799ccc696b752ba00c34f58726bfe253a04921ceb6cfc620400f560474790b",
    "special_tokens_map.json": "7f79f1d5063d56c4b980eec0692f3c7429bdef335071d34e566bd00fd4b5e3e0",
    "added_tokens.json": "d914176fd50bd7f565700006a31aa97b79d3ad17cee20c8e5ff2061d5cb74817",
}
# What the local conversion reads of the source: its tokenizer
# (model_cache.HUB_FILES) and its weights
SOURCE_FILES = {
    "generation_config.json": "0849b38987568ccfe4ebefc22bbda1cec4bee01c345e93bfab207d4692b0a1d5",
    "model.safetensors": "66ff5f8fcaf92291da486fdfbd4d5233cec90e1359348a56e3172c978b3a76d4",
}


def ensure_ct2_model() -> Path:
    """Locate (or produce) the CTranslate2 int8 model; idempotent.

    Resolution order:
    1. A locally converted copy (nodes that predate the prebuilt source).
    2. The pinned prebuilt artifact (~3GB incl. tokenizer) — the fresh-node
       path: no 12GB source, no conversion. Read from the cache alone once
       it holds the whole snapshot, each file the pinned one
       (model_cache.make_whole).
    3. Local conversion from the BYO HF source, at its pinned commit — the
       independence fallback, taken only when the prebuilt repository or
       its revision is gone: a network that failed raises, and the next
       load asks again. Loads the source as fp16 (≈6GB transient RAM
       instead of 12GB fp32), writes to a tmp dir, puts it on the disk and
       renames — a crashed conversion never leaves a half-model that loads.

    Runs outside model_cache._factory_lock: of all this, only the source's
    load in a conversion takes it.
    """
    import model_cache
    from desktop.config_manager import flush_tree
    from huggingface_hub import hf_hub_download, snapshot_download
    from huggingface_hub.errors import RepositoryNotFoundError, RevisionNotFoundError

    out = model_cache.ct2_model_dir()
    if (out / "model.bin").exists():
        return out

    revision = model_cache.HUB_REVISIONS[CT2_REPO]

    def bring(missing: list) -> None:
        # File by file: snapshot_download hands back whatever folder it has,
        # unchecked, when the Hub does not answer — or when the repository is
        # gone; hf_hub_download says which (LocalEntryNotFoundError offline)
        for name in missing:
            hf_hub_download(CT2_REPO, name, revision=revision)

    try:
        return model_cache.make_whole(CT2_REPO, CT2_FILES, bring)
    except (RepositoryNotFoundError, RevisionNotFoundError) as e:
        logger.warning(f"Prebuilt ct2 model is gone ({e}) — converting locally")

    import ctranslate2.converters

    tmp = out.with_name(out.name + ".tmp")
    logger.info(f"Converting {MODEL_ID} to CTranslate2 int8 → {out} "
                "(one-time; downloads the 12GB source if not cached)")
    # From the pinned snapshot's own folder: the converter reads those files
    # and asks the Hub nothing
    pins = {**model_cache.HUB_FILES[MODEL_ID], **SOURCE_FILES}
    source = str(model_cache.make_whole(MODEL_ID, pins, lambda _missing: snapshot_download(
        MODEL_ID, revision=model_cache.HUB_REVISIONS[MODEL_ID], allow_patterns=list(pins))))

    class Converter(ctranslate2.converters.TransformersConverter):
        # The source's load alone holds the models' lock (a transformers
        # load), the conversion's minutes do not (B-22)
        def load_model(self, model_class, model_name_or_path, **kwargs):
            with model_cache._factory_lock:
                return super().load_model(model_class, model_name_or_path, **kwargs)

    converter = Converter(source, load_as_float16=True)
    converter.convert(str(tmp), quantization="int8", force=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        import shutil
        shutil.rmtree(out)
    flush_tree(tmp)
    os.replace(tmp, out)
    logger.info("CTranslate2 int8 conversion complete")
    return out


class QueryTranslator:
    """Search queries in any language → English for CLAP encoding.

    Not a general MT surface: inputs are ≤255-char search phrases, decoding
    is capped accordingly, and repeats (debounced search-as-you-type) hit a
    bounded in-process cache.
    """

    def __init__(self):
        self.tokenizer = None
        self.translator = None
        self._cache: dict[str, str] = {}

    def load_model(self):
        import ctranslate2
        import model_cache
        # What it reads made whole first, and its warm-up after: outside
        # model_cache._factory_lock, which only the construction holds — the
        # 3 GB download, the conversion and a cold warm-up take minutes, and
        # a pass's load waited for them holding the accelerator's lane (B-22)
        model_dir = ensure_ct2_model()
        # The prebuilt artifact bundles the tokenizer (fresh nodes never
        # touch the 12GB source repo; CT2_FILES holds it whole); a locally
        # converted dir doesn't — those nodes have the source cached anyway.
        converted = model_dir == model_cache.ct2_model_dir()
        if converted:
            model_cache.fetch(MODEL_ID)
        from desktop.machine_tier import usable_cores
        cores = usable_cores()
        logger.info(f"Loading translation model {MODEL_ID} (ct2 int8, cpu)")
        with model_cache._factory_lock:
            model_cache.ask_room("translate")
            if converted:
                self.tokenizer = model_cache.from_hub(AutoTokenizer.from_pretrained, MODEL_ID)
            else:
                self.tokenizer = AutoTokenizer.from_pretrained(str(model_dir),
                                                               local_files_only=True)
            self.translator = ctranslate2.Translator(
                str(model_dir), device="cpu", compute_type="int8",
                inter_threads=1,
                intra_threads=min(cores, max(2, min(8, cores // 2))),
            )
        # ct2 mmaps model.bin lazily; on slow storage (NTFS/drvfs) the
        # first real translation page-faults the whole 3GB in (~60s
        # measured cold). One warm-up call moves that cost into the
        # pre-warm thread, off the first user query.
        warm = time.monotonic()
        self.to_english("прогрів моделі")
        self._cache.clear()
        logger.info(f"Translation model loaded (warm-up "
                    f"{time.monotonic() - warm:.1f}s)")
        model_cache.after_load("translate")

    def to_english(self, text: str) -> str:
        cached = self._cache.get(text)
        if cached is not None:
            return cached
        source = self.tokenizer.convert_ids_to_tokens(
            self.tokenizer.encode(f"<2en> {text}")
        )
        results = self.translator.translate_batch(
            [source], beam_size=4, max_decoding_length=64,
            # Degeneration guards: MADLAD loops on prose without them
            # ("ThreeThree…" observed live on a bio sentence); short
            # queries are unaffected but the chat/prose path needs both.
            no_repeat_ngram_size=3, repetition_penalty=1.2,
        )
        tokens = results[0].hypotheses[0]
        result = self.tokenizer.decode(
            self.tokenizer.convert_tokens_to_ids(tokens),
            skip_special_tokens=True,
        ).strip()
        if len(self._cache) >= 512:
            self._cache.clear()
        self._cache[text] = result
        logger.debug(f"Translated {text!r} -> {result!r}")
        return result
