"""
The node's ML models: where they are loaded, and how long they stay.

Four models: CLAP (`clap`), BGE-M3 (`text` — one model behind the
`enrichment` and `lyrics` wrappers), the AST+PaSST instrument tagger
(`tagger`) and the MADLAD translator (`translate`). Their weights live in
their modules' caches (clap_model, text_embedder, instrument_tagger), the
translator's in its wrapper here; the other search wrappers (`get_model`,
keyed by the search's name for them) and every generator read their module's
cache at each use and keep no model of their own (since 2026-12-01,
MODELS-RUN-1): that cache is the one owner a give-back empties.

How long a model stays is the owner's choice (`compute.models_kept`,
routers.settings.models_kept): **kept** — the profile's set loads at the
start and whatever loads stays until the process ends — or **loaded when
needed**: every piece of work that uses a model holds it (`held`, `Hold`),
and the last hold's end gives it back (MODELS-ON-DEMAND-1). The end of a
hold is the event: one residency thread is woken by it, never a timer, and
gives the model back unless a hold took it meanwhile — its wrappers and its
module cache dropped, the accelerator's free blocks and the C library's free
heap returned (measured: without `malloc_trim` a given-back MADLAD keeps
2.4 of its 2.9 GB). Load/give-back cycles leave nothing behind
(expandable_segments, five cycles flat, 2026-11-28). A process that never
reads the setting (the CLI) keeps what it loads.

Typical first-request latency: 0.2-5s (a cold model load) plus the model
modules' import, once a process (~2 s).
"""

import contextlib
import ctypes
import importlib
import json
import logging
import mmap
import platform
import sys
import threading
import warnings
import weakref
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Union

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: dict[str, object] = {}
# Per-key Event so concurrent get_model callers wait on a single load
# without holding `_lock` for the entire 30-180s factory call.
_load_events: dict[str, threading.Event] = {}
# The same for what a load reads from the disk, where it is to be fetched or
# made first (one_at_a_time): a fetch under way, by the name of its files
_fetches: dict[str, threading.Event] = {}
# Every construction of a model serializes on this lock: HuggingFace loading
# machinery (accelerate's init_empty_weights meta-device context under the
# default low_cpu_mem_usage path) mutates process-global state and is not
# thread-safe — two concurrent from_pretrained calls can hand one loader
# meta tensors ("Cannot copy out of meta tensor" on .to(device)). Each loader
# takes it around its construction alone — the text encoder's, CLAP's, the
# instrument pair's, the translator's, the translator's conversion's load of
# its source —, never around what the load reads from the network, converts
# or warms up (fetch, one_at_a_time): those take minutes, and a pass whose
# load waited for them held the accelerator's lane (B-22). Re-entrant. A
# give-back takes it too, so no load runs beside one; and the model modules
# are first imported under it (model_module): transformers' lazy module
# loader is not thread-safe.
_factory_lock = threading.RLock()
# The pre-warm chains under way (prewarm: the start's, a change to "kept"),
# each from its first load to its last — the gaps between two loads included.
_warming = 0

# The commit each Hugging Face model loads at. A model's id in the database
# and on the network is uuid5 of its name alone (uuid_utils.embedding_model_id),
# so the commit is what that id means: moving one is a new model — a new
# identity, migrated as one — never an edit of its line here.
HUB_REVISIONS = {
    "laion/clap-htsat-unfused": "8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a",
    "BAAI/bge-m3": "5617a9f61b028005a4858fdac845db406aefb181",
    "MIT/ast-finetuned-audioset-10-10-0.4593": "f826b80d28226b62986cc218e5cec390b1096902",
    "google/madlad400-3b-mt": "fa184c675da0b5c9e1c8694fccd4e12e2d422094",
    "Nextcloud-AI/madlad400-3b-mt-ct2-int8": "aa32bbdeba7880eff2096ec044cb155a340a9400",
}


# What the loaders read of each pinned model's snapshot, as the repository
# holds it at that commit, each by its SHA-256 (the Hub's own word for a file
# it keeps in LFS; a small one was read there and held against the commit's git
# object, 2026-12-29). A cache without one of them is a download that broke
# off, whatever a loader would make of the rest — sentence-transformers builds
# a mean-pooling model of its own when modules.json is missing — and one that
# holds another file is no whole one either: the Hub's client looks at a
# file's size alone, and a power cut leaves the last of it as zeros
# (make_whole).
HUB_FILES = {
    "laion/clap-htsat-unfused": {
        "config.json": "9efb9557bc804f2ca6e394486af2e45dfed0b18554909735a99c6220b84e4288",
        "merges.txt": "fe36cab26d4f4421ed725e10a2e9ddb7f799449c603a96e7f29b5a3c82a95862",
        "preprocessor_config.json": "9739f58296aa6f9ac18008fd0150fb2649bc554985fbde86d0a4041c882ac753",
        "pytorch_model.bin": "1cd3c601bc4afe0fa87be3de4c13dd2cfadd249fac1e29acf74a9b296c3219bb",
        "special_tokens_map.json": "06e405a36dfe4b9604f484f6a1e619af1a7f7d09e34a8555eb0b77b66318067f",
        "tokenizer.json": "77ef92283d67f0d97e1454909a964afcbfa2019f0fb9f18f8e88d5c25c3ba729",
        "tokenizer_config.json": "377f91458f7729a4574a84c77bdce67dbc3c58c1a345a29bbf8c4eb1307948a3",
        "vocab.json": "ed19656ea1707df69134c4af35c8ceda2cc9860bf2c3495026153a133670ab5e",
    },
    "BAAI/bge-m3": {
        "1_Pooling/config.json": "e54c164a07274f2eb45bb724f54a79d1efcc90c41573887cd9a29aeee0597352",
        "README.md": "0b81ccf9134e5874d620a86e6905062ea999e779c34eb1a7e65eaeb7fe00e450",
        "config.json": "26159e7ad065073448460117eb24b7a4572f6f4e78eadff65dc0a11c052449fa",
        "config_sentence_transformers.json": "1eef72430e7194a1e59680e635aed81ffa083f05668dbc5bb1c56c04c0999c38",
        "modules.json": "84e40c8e006c9b1d6c122e02cba9b02458120b5fb0c87b746c41e0207cf642cf",
        "pytorch_model.bin": "b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38",
        "sentence_bert_config.json": "eb9b44b13c0f52a3b3685c3b1cbdea1ba8b04bea123b98f61610048940776eb1",
        "sentencepiece.bpe.model": "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865",
        "special_tokens_map.json": "8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835",
        "tokenizer.json": "21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08",
        "tokenizer_config.json": "a62b2b6784f990259fddef5f16388693a8043be4f69179e6a5257eeb3f9abac4",
    },
    "MIT/ast-finetuned-audioset-10-10-0.4593": {
        "config.json": "a93d525511d77e8ecc933d09674b85099815bbbb417c228a4edd655e252fb9ff",
        "model.safetensors": "ae0c1e2ad4e1381d851fa9bf298ba13ebc9c5a914cdee2dbe427a6583869924d",
        "preprocessor_config.json": "8d04ba5a9c6fca5d39d0de2b1fd05ecf79deb589fbba279728bbebac39934231",
    },
    # Its tokenizer: a node that converted the translator itself reads it
    # here (translation.QueryTranslator)
    "google/madlad400-3b-mt": {
        "added_tokens.json": "d914176fd50bd7f565700006a31aa97b79d3ad17cee20c8e5ff2061d5cb74817",
        "config.json": "cad399cab799b99409a6ec2d90d72552257c2bb752861261d2016691e0643e7c",
        "special_tokens_map.json": "7f79f1d5063d56c4b980eec0692f3c7429bdef335071d34e566bd00fd4b5e3e0",
        "spiece.model": "ef11ac9a22c7503492f56d48dce53be20e339b63605983e9f27d2cd0e0f3922c",
        "tokenizer.json": "a2799ccc696b752ba00c34f58726bfe253a04921ceb6cfc620400f560474790b",
        "tokenizer_config.json": "641fc660745306dfb935f666a68f8bc10a44c39241cfb357be518fda8c09662d",
    },
}


def _cached(name: str, revision: str, file: str) -> Optional[Path]:
    from huggingface_hub import try_to_load_from_cache
    path = try_to_load_from_cache(name, file, revision=revision)
    return Path(path) if isinstance(path, str) else None


def _missing_from_cache(name: str, revision: str, files: Iterable[str]) -> list:
    return [f for f in files if _cached(name, revision, f) is None]


# The model files this node found good, {path: [size, mtime_ns, sha256]}: a
# file is read through once, and again only when it is another one. Kept in
# the node's own folder: the cache is every program's on this machine, and one
# node's word would stand there for a file another has replaced. None until
# this process asked
_good: Optional[dict] = None
_good_lock = threading.Lock()


def _good_path() -> Path:
    from claude_code_runner import IN_DOCKER
    if IN_DOCKER:
        from config import settings
        folder = Path(settings.data_dir)
    else:
        from desktop.config_manager import get_data_dir
        folder = get_data_dir()
    return folder / "models_checked.json"


def _read_good() -> dict:
    path = _good_path()
    try:
        said = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("%s does not read (%s): the models' files are checked again", path, e)
        return {}
    return said if isinstance(said, dict) else {}


def _seen(path: Path, digest: str) -> list:
    st = path.stat()
    return [st.st_size, st.st_mtime_ns, digest]


def known_good(path: Path, digest: str) -> bool:
    """Whether the file at `path` was found to be the one of SHA-256 `digest`
    and is the same file since: read off the note, nothing hashed."""
    global _good
    with _good_lock:
        if _good is None:
            _good = _read_good()
        noted = _good.get(str(path))
    return noted is not None and path.exists() and noted == _seen(path, digest)


def vouch(path: Path, digest: str) -> None:
    """The file at `path` was read through and is the pinned one: put on the
    disk, then noted. Where the disk refuses the flush (a volume mounted read
    only, on a Mac), or the note cannot be written, it holds for this process,
    and the next one reads the file through again."""
    global _good
    from desktop.config_manager import flush_tree, write_whole
    seen = {str(path): _seen(path, digest)}
    with _good_lock:
        _good = {**_read_good(), **(_good or {}), **seen}
    try:
        flush_tree(path.parent, [path.name])
        with _good_lock:
            write_whole(_good_path(), json.dumps({**_read_good(), **seen}, indent=1).encode("utf-8"), mode=0o644)
    except OSError as e:
        logger.warning("The models' files found good are not noted (%s): the next start reads them through again", e)


def _differs(path: Path, digest: str) -> Optional[str]:
    """The SHA-256 of the file at `path` where it is not `digest`, or None."""
    from desktop.downloads import sha256_of
    if known_good(path, digest):
        return None
    found = sha256_of(path)
    if found != digest:
        return found
    vouch(path, digest)
    return None


def _drop(name: str, path: Path, pinned: str, found: str) -> None:
    """The wrong file at `path` out of the cache, and every copy of it: a
    snapshot's file is a link to its blob, or on a Windows without links the
    blob itself, moved — or copied, and then the Hub's client would make the
    next one from the copy that stayed."""
    from desktop.downloads import sha256_of
    size = path.stat().st_size
    path.unlink()
    for blob in _blobs(name).glob("*"):
        if blob.name != pinned and blob.stat().st_size != size:
            continue
        held = sha256_of(blob)
        if held == found or (blob.name == pinned and held != pinned):
            blob.unlink()


def _blobs(name: str) -> Path:
    from huggingface_hub import constants
    return Path(constants.HF_HUB_CACHE) / f"models--{name.replace('/', '--')}" / "blobs"


def _cut_partials(name: str, digests: Iterable[str]) -> None:
    """A partial another process left of one of the files loses its tail (what
    a power cut may have left as zeros, config_manager.cut_tail): the Hub's
    client goes on from its length. A partial's name is its file's SHA-256
    where the Hub keeps it in LFS; the others are too small to go on from. One
    another program downloads now is under the client's own lock, and left."""
    from desktop.config_manager import cut_tail
    from filelock import Timeout
    from huggingface_hub.utils import WeakFileLock
    blobs = _blobs(name)
    for digest in digests:
        partial = blobs / f"{digest}.incomplete"
        if not partial.exists():
            continue
        lock = blobs.parent.parent / ".locks" / blobs.parent.name / f"{digest}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        try:
            with WeakFileLock(lock, timeout=0.1):
                cut_tail(partial)
        except Timeout:
            logger.info("%s is being downloaded by another program", partial)


def make_whole(name: str, pins: Dict[str, str], bring: Callable[[list], None]) -> Path:
    """The files `pins` ({file: its SHA-256}) of the Hub model `name` in the
    cache at its pinned commit, each the file its pin names; the snapshot's
    folder. `bring(missing)` downloads what the cache lacks. A file that is
    not the pinned one — the Hub's client goes on from a partial by its
    length and asks for no more than the size — is removed and brought anew,
    once: still another, it is an OSError that names it, and the file is
    gone. Hashes at the first sight of a file alone (known_good), and never
    under _factory_lock."""
    revision = HUB_REVISIONS[name]
    for _ in range(2):
        missing = _missing_from_cache(name, revision, pins)
        if missing:
            logger.info("%s at %s is not in the cache whole: fetching it", name, revision[:8])
            _cut_partials(name, [pins[f] for f in missing])
            bring(missing)
            missing = _missing_from_cache(name, revision, pins)
            if missing:
                raise OSError(f"{name} at {revision[:8]} is not in the cache whole and could "
                              f"not be fetched: {', '.join(missing)}")
        wrong = []
        for file, digest in pins.items():
            path = _cached(name, revision, file)
            found = _differs(path, digest)
            if found is not None:
                logger.warning("%s of %s is not the file this release pins (sha256 %s, expected %s): removed",
                               file, name, found, digest)
                _drop(name, path, digest, found)
                wrong.append(file)
        if not wrong:
            return Path(_cached(name, revision, "config.json")).parent
    raise OSError(f"{name} at {revision[:8]}: what was downloaded is not the file this release pins, and was "
                  f"removed: {', '.join(wrong)}")


def one_at_a_time(name: str, bring) -> None:
    """`bring()` — what a load of `name` reads, made whole on the disk: a
    download, a conversion; it finds what is missing itself — run by one
    thread of the process at a time, outside _factory_lock: it takes minutes
    where a construction takes seconds, and the loads of other models go on
    beside it (B-22). A caller that meets one under way waits for its end,
    its event, and then runs `bring()` itself: what that one brought is
    found whole, what it failed at is tried again."""
    while True:
        with _lock:
            evt = _fetches.get(name)
            if evt is None:
                evt = _fetches[name] = threading.Event()
                break
        evt.wait()
    try:
        bring()
    finally:
        with _lock:
            del _fetches[name]
        evt.set()


def fetch(name: str) -> None:
    """The pinned snapshot of the Hub model `name` in the cache, every file
    HUB_FILES names, each the file it pins (make_whole, one_at_a_time): those
    files fetched at that commit where the cache lacks one — a first start, a
    download that broke off. Raises OSError naming what is still missing —
    offline, snapshot_download hands back whatever folder it has, unchecked.
    A model with no pinned commit or no file list is refused (KeyError)."""
    revision, pins = HUB_REVISIONS[name], HUB_FILES[name]

    def bring(_missing: list) -> None:
        from huggingface_hub import snapshot_download
        snapshot_download(name, revision=revision, allow_patterns=list(pins))

    one_at_a_time(name, lambda: make_whole(name, pins, bring))


def _snapshot(name: str, revision: str) -> str:
    """The folder of the model's pinned snapshot, read from the cache alone:
    its loader runs under _factory_lock, and fetch() brought the files before
    it. Raises OSError naming what the cache lacks."""
    missing = _missing_from_cache(name, revision, HUB_FILES[name])
    if missing:
        raise OSError(f"{name} at {revision[:8]} is not in the cache whole (fetch it first): "
                      f"{', '.join(missing)}")
    from huggingface_hub import snapshot_download
    return snapshot_download(name, revision=revision, local_files_only=True)


# What a model's load commits on Windows at its peak, in MB, by its name in
# MODELS, its weights a read-only view (_weights_read_only) that commits
# nothing — for the tagger, AST and PaSST together. Measured 2026-12-22 by the
# process's own peak counter through each model's own path (960, 985 and
# 1 604, a second load in the process the same): transformers builds each
# layer in memory before the file's weights take its place, BGE-M3's 1 GB of
# words in one piece.
LOAD_COMMIT_MB = {"clap": 1000, "text": 1050, "tagger": 1700}
# And a forward's on a processor: its own, and for each token (padding
# included) of a text, each window of a track. Measured the same day over the
# loaded model, on 32 cores (part of it is the threads', so this is the high
# side): 742 MB for 16 texts of 510 tokens, 2 355 for 16 of 1 998; CLAP's 374
# for one window, 1 555 for 24; the tagger's 599 for one, 2 969 for 12.
FORWARD_COMMIT_MB = {"text": (250, 0.07), "clap": (350, 56), "tagger": (400, 230)}
# The Hub's name of each one's checkpoint, as its loader asks from_hub
_CHECKPOINTS = {
    "laion/clap-htsat-unfused": "clap",
    "BAAI/bge-m3": "text",
    "MIT/ast-finetuned-audioset-10-10-0.4593": "tagger",
}


def _ask_commit(megabytes: float, what: str) -> None:
    """MemoryError where Windows will not commit that much for `what`, asked
    before torch asks. A refusal inside torch's allocator is an error the
    first time, and at a later allocation a write to memory it never had,
    which ends the process (0xC0000005 in c10.dll; B-553): asked here, the
    load or the forward fails as one that ran out of memory, and what its
    caller does then — the texts or the windows one at a time, the pass's
    end — runs in a sound process. No reservation: what another program or a
    decode beside takes in the meantime can still be missing. Nothing where
    memory is not promised ahead (machine_tier.take_commit)."""
    from desktop.machine_tier import take_commit
    try:
        take_commit(int(megabytes * 1024 ** 2))
    except OSError as e:
        raise MemoryError(f"Windows has no {megabytes:.0f} MB of memory left to commit for {what}: {e}") from e


# What a load takes on Linux for as long as it lasts, in MB: memory of the
# process, which nothing can drop — the weights a checkpoint maps are pages of
# its file, and on a card they are the card's. Measured 2026-12-23 in the
# release image on a CPU: 53 for CLAP and 302 for BGE-M3 at their loads' peaks;
# the tagger's is what a node's peak rose by with it (analysis_pace.
# MODEL_RAM_GB), the translator's its peak over the asking, its weights unpacked
# (translation.py): 3084 at the load, 3154 with its first queries (2026-12-26).
LOAD_ROOM_MB = {"clap": 60, "text": 320, "tagger": 1000, "translate": 3200}


def ask_room(model: str) -> None:
    """MemoryError where this machine has not the memory `model`'s load takes
    (LOAD_ROOM_MB), on Linux: it promises more than it has, and ends the
    process that touches what is not there — the backend, for one search made
    while a pass holds a long track. Asked here, the load fails alone: the
    search says its model could not be loaded, and the pass goes on. macOS
    swaps instead, and Windows is asked for its commit (_ask_commit)."""
    if sys.platform != "linux":
        return
    import analysis_pace
    room = analysis_pace.grantable_memory_gb() * 1e9 / 1024 ** 2
    if room < LOAD_ROOM_MB[model]:
        raise MemoryError(f"this machine has {max(0.0, room):.0f} MB of memory left, and the load of "
                          f"{_NAMES[model]} takes {LOAD_ROOM_MB[model]} MB")


def commit_for_forward(model: str, device: str, units: int) -> None:
    """Before a forward of `model` over `units` (FORWARD_COMMIT_MB) on a
    processor. On a card nothing is asked: a refusal there came as an error
    at every limit tried."""
    if device == "cpu":
        own, each = FORWARD_COMMIT_MB[model]
        _ask_commit(own + each * units, f"a forward of {_NAMES[model]}")


# The torch whose UntypedStorage.from_file _weights_read_only stands in for,
# read by torch.load and by safetensors: another pin is read against this one
# first (tests/test_model_pins.py holds the two alike)
READ_ONLY_VIEW_TORCH = "2.12.0"


@contextlib.contextmanager
def _weights_read_only():
    """On Windows, for the block: a checkpoint's weights are a read-only view
    of their file (the caller holds _factory_lock: torch's function is the
    process's).

    torch maps them copy-on-write there, and Windows charges such a view to
    the commit limit whole, written or not: 2.2 GB for BGE-M3, on top of what
    a load needs. Where that much is not left the map is refused, and torch
    does not look: the tensors stand at the file's offsets from address 0,
    the load ends well and the first forward is an access violation (B-553,
    2026-12-22: a node of 4 GB, on its second load). A read-only view is
    charged nothing, its pages are the file's own as they were, and a refusal
    of it is Python's OSError. Nothing writes to loaded weights: a half dtype
    and a card's copy are new tensors, and every model runs in eval mode.

    There is no supported way to it: transformers asks torch.load for the map
    itself and takes no state_dict beside a folder, torch's mmap options are
    refused on Windows, safetensors maps through the same function, and a load
    without a map holds the 2.2 GB as memory of the process.

    To go once the pinned torch checks the map (pytorch issue #209362, PR
    #210245) and maps what it only reads read-only: the check alone makes the
    crash an error and leaves the charge."""
    torch = sys.modules.get("torch")
    if sys.platform != "win32" or torch is None:
        yield
        return
    storage = torch.UntypedStorage
    torchs_own = storage.from_file

    def from_file(filename, shared=False, nbytes=0):
        if shared:
            return torchs_own(filename, shared, nbytes)
        with open(filename, "rb") as f:
            view = mmap.mmap(f.fileno(), nbytes, access=mmap.ACCESS_READ)
        with warnings.catch_warnings():
            # torch says of any read-only buffer that a write to it is undefined
            warnings.simplefilter("ignore", UserWarning)
            return torch.frombuffer(view, dtype=torch.uint8).untyped_storage()

    storage.from_file = staticmethod(from_file)
    try:
        yield
    finally:
        # The class had none of its own: torch's is its base's
        del storage.from_file


def from_hub(load, name: str, **kwargs):
    """`load(folder, …)` — a from_pretrained, or a constructor that takes
    `local_files_only` — on the folder of the model's pinned snapshot, whole
    in the cache (_snapshot; fetch brings it), its weights a read-only view
    of their file on Windows (_weights_read_only). A folder, not the name:
    sentence-transformers' processor lookups drop the revision and the
    cache-only flag they are given, and would ask the Hub for the files at
    `main` on every load. A model with no pinned commit or no file list is
    refused (KeyError), one there is no memory for a MemoryError (_ask_commit,
    ask_room)."""
    folder = _snapshot(name, HUB_REVISIONS[name])
    if name in _CHECKPOINTS:
        _ask_commit(LOAD_COMMIT_MB[_CHECKPOINTS[name]], f"the load of {name}")
        ask_room(_CHECKPOINTS[name])
    with _weights_read_only():
        return load(folder, local_files_only=True, **kwargs)


# -- the models and their wrappers -------------------------------------------------------

# The four models by their weights' names (analysis_pace's names too), and the
# wrappers of each that `get_model` keeps under the search's keys: BGE-M3 is
# one model behind two wrappers, the instrument pair has none
MODELS = ("clap", "text", "tagger", "translate")
MODEL_OF = {"clap": "clap", "enrichment": "text", "lyrics": "text", "translate": "translate"}
_WRAPPERS = {m: tuple(k for k, of in MODEL_OF.items() if of == m) for m in MODELS}
# The module that keeps a model's weights, each with release() (its cache
# emptied, what it held handed back) and a `_cache` read for its presence;
# the translator is its wrapper alone
_MODULES = {"clap": "clap_model", "text": "text_embedder", "tagger": "instrument_tagger"}
_NAMES = {"clap": "CLAP", "text": "BGE-M3", "tagger": "AST+PaSST", "translate": "MADLAD"}


def _clap_loader():
    from embeddings import AudioEmbeddingGenerator
    gen = AudioEmbeddingGenerator()
    gen.load_model()
    return gen


def _enrichment_loader():
    from enrichment_embeddings import _BaseEnrichmentGenerator
    gen = _BaseEnrichmentGenerator()
    gen.load_model()
    return gen


def _lyrics_loader():
    from lyrics_embeddings import LyricsEmbeddingGenerator
    gen = LyricsEmbeddingGenerator()
    gen.load_model()
    return gen


def _translate_loader():
    gen = model_module("translation").QueryTranslator()
    gen.load_model()
    return gen


# The one factory of each wrapper: whoever loads one — a search, a kick, the
# pre-warm — loads the same thing
LOADERS = {"clap": _clap_loader, "enrichment": _enrichment_loader,
           "lyrics": _lyrics_loader, "translate": _translate_loader}


def model_module(name: str):
    """The model module `name` (clap_model, text_embedder, …), imported under
    _factory_lock the first time: its import runs transformers' lazy module
    loader, which is not thread-safe — two first imports in two threads
    (a pass's and a search's) surface as `cannot import name 'ClapProcessor'`."""
    if name in sys.modules:
        # import_module waits for a module another thread is still importing
        # (its body holds the lock below for seconds); sys.modules alone would
        # hand back a module without its names yet
        return importlib.import_module(name)
    with _factory_lock:
        return importlib.import_module(name)


@contextlib.contextmanager
def warming_up():
    global _warming
    with _lock:
        _warming += 1
    try:
        yield
    finally:
        with _lock:
            _warming -= 1


def loading() -> bool:
    """A model loads in this process now, or the startup chain is still
    going: CPU, disk and memory this machine's other work shares — a
    benchmark of an HQPlayer here refuses to start meanwhile."""
    with _lock:
        return bool(_warming or _load_events)


def is_loaded(key: str) -> bool:
    """Non-blocking check: is the model already in cache?

    Used by latency-sensitive endpoints (e.g., Discovery search) to
    decide whether to dispatch a query against the model or report
    `status: "loading"` and let the user proceed with results from
    non-ML blocks immediately. Acquires `_lock` only briefly — never
    blocks on a model load. A model can be given back between two reads:
    a reader that needs it to stay holds it first (`held`).
    """
    with _lock:
        return key in _cache


def is_loading(key: str) -> bool:
    """True iff a `get_model` / `kick_load` is currently running for this key."""
    with _lock:
        return key in _load_events


def kick_load(key: str) -> None:
    """Schedule a background load of the wrapper `key` if not already
    loaded/loading.

    Returns immediately — does NOT block on the load. Coordinates
    with `get_model` via the shared `_load_events` registry, so a
    foreground `get_model` call already in flight is not duplicated.
    What nothing holds once it has loaded is given back ("when needed").
    """
    factory = LOADERS[key]
    with _lock:
        if key in _cache or key in _load_events:
            return
        # Registered here, not in the thread: a state read right after the
        # kick says "loading", never "neither" (a page takes that for a load
        # that ended without its model)
        evt = _load_events[key] = threading.Event()

    def _bg_load():
        try:
            _load(key, factory, evt)
            logger.info(f"Background model load complete: '{key}'")
        except Exception as e:
            logger.error(f"Background model load failed for '{key}': {e}")

    try:
        threading.Thread(target=_bg_load, daemon=True, name=f"model-load-{key}").start()
    except BaseException:
        # No thread, no load: the registration goes, and its waiters with it
        with _lock:
            _load_events.pop(key, None)
        evt.set()
        raise


def get_model(key: str, factory):
    """Get or create a cached model instance.

    Single-flight: concurrent callers for the same key collapse onto
    a single `factory()` call. The factory runs OUTSIDE `_lock` so
    `is_loaded()` and other lock-protected operations stay non-
    blocking for the entire model-load duration (30-180s for ML
    models). Coordination uses a per-key Event registered under
    `_load_events` while the load is in flight (_load).

    Args:
        key: Cache key (e.g., "clap", "lyrics", "enrichment")
        factory: Callable that returns a loaded model instance.
                 Called only on cache miss.
    """
    while True:
        with _lock:
            instance = _cache.get(key)
            if instance is not None:
                return instance
            evt = _load_events.get(key)
            if evt is None:
                evt = threading.Event()
                _load_events[key] = evt
                break
        evt.wait()
    return _load(key, factory, evt)


def _load(key: str, factory, evt: threading.Event):
    """The load of the wrapper `key`, its `evt` registered in _load_events by
    the caller. The factory runs outside _factory_lock: the construction in
    it takes that lock itself, and what it fetches or warms up goes on beside
    other loads (B-22). The load holds its model from its start until its
    wrapper is in the cache, so a give-back never meets a model whose wrapper
    is still on its way there; its end, as any hold's, owes back what nothing
    else holds."""
    _changed()
    logger.info(f"Loading model '{key}' into cache")
    hold = Hold(why=f"the load of '{key}'")
    try:
        # In the try: a key of no model raises with its load's event set
        hold.add(MODEL_OF[key])
        instance = factory()
        with _lock:
            _cache[key] = instance
            _load_events.pop(key, None)
    except BaseException:
        with _lock:
            _load_events.pop(key, None)
        evt.set()
        hold.end()
        _changed()
        raise
    evt.set()
    hold.end()
    _changed()
    return instance


def shutdown():
    """Clear the wrapper registry on process shutdown. The weights the
    modules keep go with the process."""
    with _lock:
        _cache.clear()


# -- residency: how long a model stays ----------------------------------------------------

_kept = True            # until the backend reads the owner's setting (set_kept)
_holds: dict = {m: [] for m in MODELS}      # each hold's name, per model it holds
_owed: set = set()      # models to give back once nothing holds them
_wake = threading.Event()
_residency: threading.Thread = None
_listeners: list = []
_trim = None            # malloc_trim, False where the C library has none, None until looked up


def kept() -> bool:
    return _kept


def set_kept(kept: bool) -> None:
    """The owner's choice, at the start and at every change (no restart):
    off, every model no work holds now is given back."""
    global _kept
    with _lock:
        _kept = bool(kept)
        if not _kept:
            _owed.update(m for m in MODELS if not _holds[m] and _resident(m))
        owed = bool(_owed)
    if owed:
        _wake_residency()


class Hold:
    """A piece of work's hold on models: none of them is given back while it
    lasts. A hold loads nothing itself — the work loads what it uses as
    before. `end()` is the work's end (idempotent); in "when needed" the last
    hold of a model ending gives the model back. `let_go()` counts the hold
    out for a while the work waits on something not its own — the music
    (LISTEN-YIELD-1) — as its end would, and `take_again()` counts it in
    again: the work then loads what it uses as it did at its start."""

    def __init__(self, models: Union[str, Iterable[str]] = (), why: str = ""):
        self.why = why
        self.models: set = set()
        self._ended = False
        self._lapsed = False
        self.add(models)

    def add(self, models: Union[str, Iterable[str]]) -> None:
        wanted = {models} if isinstance(models, str) else set(models)
        with _lock:
            if self._ended:
                raise RuntimeError(f"{self.why}: the hold has ended")
            if not self._lapsed:
                for model in wanted - self.models:
                    _holds[model].append(self.why)
            self.models |= wanted

    def end(self) -> None:
        with _lock:
            if self._ended:
                return
            self._ended = True
            if self._lapsed:
                return
            self._count_out()
        _wake_residency_if_owed()

    def let_go(self) -> None:
        with _lock:
            if self._ended or self._lapsed:
                return
            self._lapsed = True
            self._count_out()
        _wake_residency_if_owed()

    def take_again(self) -> None:
        with _lock:
            if self._ended or not self._lapsed:
                return
            self._lapsed = False
            for model in self.models:
                _holds[model].append(self.why)

    def _count_out(self) -> None:
        # under _lock
        for model in self.models:
            _holds[model].remove(self.why)
            if not _holds[model] and not _kept:
                _owed.add(model)


@contextlib.contextmanager
def held(models: Union[str, Iterable[str]], why: str):
    """Hold `models` for the block (a query, a pass)."""
    hold = Hold(models, why)
    try:
        yield hold
    finally:
        hold.end()


def holders(model: str) -> list:
    with _lock:
        return list(_holds[model])


def after_load(model: str) -> None:
    """A module's load of `model` is done: the heap its loading freed goes
    back to the system, in either mode, and a model nothing holds is owed
    back."""
    trim()
    _owe_if_unheld(model)


def _owe_if_unheld(model: str) -> None:
    with _lock:
        if _kept or _holds[model]:
            return
        _owed.add(model)
    _wake_residency()


def _resident(model: str) -> bool:
    if any(k in _cache for k in _WRAPPERS[model]):
        return True
    module = sys.modules.get(_MODULES.get(model, ""))
    # A module still being imported holds nothing yet, nor has its cache
    return bool(module is not None and getattr(module, "_cache", None))


def resident(model: str) -> bool:
    """Whether `model` is in memory in this process now — its module's cache
    or a wrapper of it; a module never imported holds nothing."""
    with _lock:
        return _resident(model)


def resident_names() -> list:
    """The models in memory now, as a person reads them."""
    with _lock:
        return [_NAMES[m] for m in MODELS if _resident(m)]


def state() -> dict:
    """The search wrappers loaded and loading now: what a page waiting for
    one reads (the Library's word `models`)."""
    with _lock:
        return {"loaded": sorted(_cache), "loading": sorted(_load_events)}


def on_change(fn) -> None:
    """fn() whenever a wrapper starts or ends loading or is given back —
    from whichever thread did it."""
    _listeners.append(fn)


def _changed() -> None:
    for fn in _listeners:
        try:
            fn()
        except Exception:
            logger.exception("A listener of the models' state failed")


def trim() -> None:
    """The C library's free heap returned to the system (glibc's
    malloc_trim). Python's and CTranslate2's freed allocations otherwise stay
    in the process for its next ones: a given-back MADLAD kept 2.4 of its
    2.9 GB (2026-12-26), a given-back tagger on the CPU all of its 1 GB
    (2026-11-28)."""
    global _trim
    if _trim is None:
        if platform.libc_ver()[0] == "glibc":
            _trim = ctypes.CDLL("libc.so.6").malloc_trim
        else:
            _trim = False
            logger.info("No malloc_trim in this C library: a given-back model's heap goes back "
                        "as the allocator returns it")
    if _trim:
        _trim(0)


def _wake_residency_if_owed() -> None:
    with _lock:
        owed = bool(_owed)
    if owed:
        _wake_residency()


def start_residency() -> None:
    """The give-backs' thread: the backend makes it at its start, on its
    main thread — a thread inherits its maker's CPUs and nice, and the
    background's threads run in their share at nice 19 (QUIET-PI-1). A
    process that never calls it (the CLI) has it made at its first
    give-back."""
    global _residency
    with _lock:
        if _residency is None:
            _residency = threading.Thread(target=_residency_loop, daemon=True,
                                          name="model-residency")
            _residency.start()


def _wake_residency() -> None:
    start_residency()
    _wake.set()


def _residency_loop() -> None:
    while True:
        _wake.wait()
        _wake.clear()
        while True:
            with _lock:
                owed = sorted(_owed)
                _owed.clear()
            if not owed:
                break
            for model in owed:
                try:
                    _give_back(model)
                except Exception:
                    logger.exception("The give-back of %s failed", _NAMES[model])


def _give_back(model: str) -> None:
    """`model` out of memory, unless a hold took it meanwhile or the owner
    chose to keep the models. Under _factory_lock: no load runs beside it.
    The caches are emptied under `_lock` in one step with the check, so a
    hold taken after it finds the model gone and loads it again."""
    with _factory_lock:
        with _lock:
            if _kept or _holds[model]:
                return
            dropped = [_cache.pop(k) for k in _WRAPPERS[model] if k in _cache]
            module = sys.modules.get(_MODULES.get(model, ""))
            released = module.release() if module is not None else []
        if not dropped and not released:
            return
        # What holds the weights: the module's copies, else (the translator)
        # its wrapper — the other wrappers hold none, and one still in a
        # search's frame a moment after its hold ended keeps no memory
        survivors = [weakref.ref(o) for o in (released if module is not None else dropped)]
        dropped += released
        del released
        for o in dropped:
            # The instrument pair frees its two models itself
            if callable(getattr(o, "unload", None)):
                o.unload()
        del dropped, o
        if any(r() is not None for r in survivors):
            import gc
            gc.collect()
        import device
        device.empty_cache()
        trim()
        alive = sum(r() is not None for r in survivors)
    if alive:
        logger.error("%s is still referenced after its give-back: its memory stays until "
                     "that reference goes", _NAMES[model])
    else:
        logger.info("%s given back", _NAMES[model])
    _changed()


def prewarm(keys: Iterable[str], stop: Optional[Callable[[], bool]] = None) -> None:
    """Kept models: the profile's set loaded now, one after another,
    search-critical first (the profile's order) — so a first query does not
    wait for its load. Stops at a change to "when needed", and at `stop` (a
    launcher's attach: the node's stop, the switch turned off), between two
    models; a model that failed is said and skipped."""
    with warming_up():
        for key in keys:
            if not _kept or (stop is not None and stop()):
                return
            try:
                get_model(key, LOADERS[key])
                logger.info("%s pre-warm complete", _NAMES[MODEL_OF[key]])
            except Exception as e:
                logger.warning("%s pre-warm failed: %s", _NAMES[MODEL_OF[key]], e)
    # Model loads stage tensors through the caching allocator (HF
    # from_pretrained staging, dtype conversions); the freed blocks
    # otherwise sit reserved for the process lifetime and read as
    # startup VRAM growth in nvidia-smi. Weights stay resident. The log line
    # reports the BACKEND'S OWN footprint — the whole-GPU nvidia-smi number
    # also contains host apps (HQPlayer's CUDA DSP) and WSL can't attribute
    # per-process, so this is the only ground truth for "what does Sautium
    # itself hold".
    import device
    device.empty_cache()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        logger.info("Pre-warm chain complete — backend VRAM: %.2f GB allocated, %.2f GB reserved",
                    torch.cuda.memory_allocated() / 1e9, torch.cuda.memory_reserved() / 1e9)
    else:
        logger.info("Pre-warm chain complete")


# -- the downloaded models, as files ----------------------------------------------------

def store_is_own() -> bool:
    """Whether the model cache is this node's alone: on a node its image
    holds, where the cache root is the node's own folder (./data/cache). A
    launcher reads the machine's Hugging Face and torch caches, every
    program's on that machine — never this node's to count or to remove."""
    import claude_code_runner
    return claude_code_runner.IN_DOCKER


def ct2_model_dir():
    """The translator a node converted locally (translation.ensure_ct2_model
    reads it first): beside the HF hub cache, so it rides the same
    persistent mount (Docker: ./data/cache; launcher: ~/.cache)."""
    import os
    from pathlib import Path
    hub = os.environ.get("HF_HUB_CACHE") or os.environ.get("HF_HOME")
    root = Path(hub).parent if hub else Path.home() / ".cache"
    return root / "sautium-ct2" / "madlad400-3b-mt-int8"


def store_dirs() -> list:
    """Where this node's downloaded models lie: the Hugging Face hub cache,
    the converted translator beside it (ct2_model_dir) and
    torch hub's checkpoints (the instrument pair's) — each under the cache
    root of the node's user (Docker: ./data/cache); none where the cache is
    not the node's own (store_is_own). Never the node's own rows: a profile
    decides what is computed, and these are what computing downloaded."""
    import os
    from pathlib import Path
    if not store_is_own():
        return []
    hub = os.environ.get("HF_HUB_CACHE") or os.environ.get("HF_HOME")
    root = Path(hub).parent if hub else Path.home() / ".cache"
    return [root / "huggingface", root / "sautium-ct2", root / "torch"]


def store_bytes() -> int:
    """What the downloaded models take on the disk: each file once (the hub
    cache names a blob by links, which are not followed)."""
    import os
    total = 0
    stack = [str(d) for d in store_dirs()]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


def remove_store() -> int:
    """The owner's "Remove" of the downloaded models on a node that runs
    none: the bytes freed. A model wanted again downloads again."""
    import shutil
    freed = store_bytes()
    for folder in store_dirs():
        if folder.is_symlink():
            folder.unlink()
        elif folder.is_dir():
            shutil.rmtree(folder)
    logger.info("downloaded models removed (%.1f GiB)", freed / 1024 ** 3)
    return freed
