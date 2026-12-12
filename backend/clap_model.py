"""Process-wide singleton for CLAP (laion/clap-htsat-unfused) processor + model.

CLAP loads in 0.2-0.8 s and holds ~300 MiB on a card, ~400 MiB in RAM on a
CPU (measured 2026-11-28). Multiple subsystems need it:
AudioEmbeddingGenerator (the sonic pass's 512d segment embeddings, and the
stream enricher's) and search/discovery handlers. The model is loaded once
on first acquire and shared; how long it stays is model_cache's residency
(kept, or given back when no work holds it — release()).
"""

import logging
import threading
from typing import Tuple

# Top-level import: the transformers lazy-module loader is not thread-safe;
# putting `from transformers import ...` inside get_clap_model would race with
# sibling pre-warms (BGE-M3 via sentence_transformers, which also touches the
# transformers lazy loader) and intermittently fail with ImportError.
from transformers import ClapProcessor, ClapModel

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[Tuple[str, str], Tuple] = {}


def get_clap_model(model_name: str, device: str):
    """Acquire process-wide singleton (ClapProcessor, ClapModel) on device.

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
        entry = _cache.get(key)
    if entry is not None:
        return entry
    model_cache.fetch(model_name)
    with model_cache._factory_lock:
        with _lock:
            entry = _cache.get(key)
        if entry is not None:
            return entry
        from device import get_model_dtype
        dtype = get_model_dtype(device)
        logger.info(f"Loading CLAP model: {model_name} on {device} ({dtype})")
        processor = model_cache.from_hub(ClapProcessor.from_pretrained, model_name)
        model = model_cache.from_hub(ClapModel.from_pretrained, model_name,
                                     torch_dtype=dtype).to(device)
        model.eval()
        # A pass that runs it stops at a module once its stop is set (B-417)
        from device import watch_forwards
        watch_forwards()
        if device == "cuda":
            import torch
            mem = torch.cuda.memory_allocated() / 1e9
            logger.info(f"CLAP loaded, GPU memory: {mem:.2f} GB")
        with _lock:
            _cache[key] = (processor, model)
        model_cache.after_load("clap")
    return processor, model


def loaded(model_name: str, device: str) -> bool:
    with _lock:
        return (model_name, device) in _cache


def release() -> list:
    """Every loaded copy dropped from the cache, handed to model_cache's
    give-back, which frees them."""
    with _lock:
        dropped = [model for _, model in _cache.values()]
        _cache.clear()
    return dropped
