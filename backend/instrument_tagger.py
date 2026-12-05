"""Process-wide singleton for the AST+PaSST instrument ensemble tagger.

AST+PaSST load in 0.7-3.8 s and hold ~330 MiB on a card, ~650 MiB in RAM on
a CPU (measured 2026-11-28). The tagger is wrapped by
InstrumentEnsembleTagger which exposes load() + tag(). The tagger is loaded
once on first acquire and shared; how long it stays is model_cache's
residency (kept — the profiles below excepted — or given back when no work
holds it: release()).
"""

import logging
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[str, object] = {}


def get_instrument_tagger(device: str):
    """Acquire process-wide singleton InstrumentEnsembleTagger on device.

    Loads on first call; subsequent calls return the same instance. Its
    files are fetched first where they are missing, outside
    model_cache._factory_lock (InstrumentEnsembleTagger.fetch); the
    construction holds that lock: transformers' loading patches process-wide
    state, so no other load of the process runs beside it — and a caller for
    the same device waits on it and finds the pair loaded.
    """
    import model_cache
    with _lock:
        entry = _cache.get(device)
    if entry is not None:
        return entry
    from ensemble_instruments import InstrumentEnsembleTagger
    InstrumentEnsembleTagger.fetch()
    with model_cache._factory_lock:
        with _lock:
            entry = _cache.get(device)
        if entry is not None:
            return entry
        tagger = InstrumentEnsembleTagger(device=device)
        tagger.load()
        with _lock:
            _cache[device] = tagger
        model_cache.after_load("tagger")
    return tagger


def loaded(device: str) -> bool:
    with _lock:
        return device in _cache


def release() -> list:
    """Every loaded pair dropped from the cache, handed to model_cache's
    give-back, which unloads them."""
    with _lock:
        dropped = list(_cache.values())
        _cache.clear()
    return dropped


def release_instrument_tagger(device: str) -> None:
    """Drop the singleton and free its weights (AST+PaSST, ~0.5-2GB).

    Used on the standard/lite profiles after a bulk enrichment run and on
    the stream enricher's drain while the models are kept — machines where
    the resident pair costs more than the reload latency. The next
    get_instrument_tagger() reloads. No-op if not loaded; never called on
    the full profile (keeps re-runs instant)."""
    with _lock:
        tagger = _cache.pop(device, None)
    if tagger is not None:
        tagger.unload()
        import model_cache
        model_cache.trim()
