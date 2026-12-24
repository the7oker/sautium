"""What the analysis passes cost on this machine, and the instrument pass's
estimate.

A node analyses its files in two passes, each one decode a track: the sonic
pass (the fingerprint, the segment grid, CLAP, librosa — embeddings.py) and
the instrument pass (the AST+PaSST tagger — audio_analysis.py), the second
behind the owner's switch (enrichment.instruments). The tagger is most of the
analysis on a CPU, so the Library screen says beside the switch what it would
cost here.

The pace is the wall seconds a pass spends per minute of audio on this
machine — its device and its core count, so a GPU added is another machine —
kept as the mean over the batches the pass finished here, each weighed by
its audio, forgetting what lies past the last ten hours of audio
(WINDOW_AUDIO_SECONDS). Each pass records after every batch, committed with
the batch; a seam's wait for another pass, a model's load and a batch whose
decode failed are no part of it.

The estimate is the instrument pass's pending audio (its own queue,
INSTRUMENTS_PENDING_SQL) at this machine's instrument pace. Until the pass
has run a batch here, the sonic pass's pace times the tagger-to-sonic ratio
stands in: on a CPU by the tagger's torch threads, between the two machines
it was measured on (CPU_RATIO_POINTS), and on CUDA (a laptop RTX 4090, where
the GPU's tagger is cheaper than the sonic pass's CPU work); a CPU node that
has run neither pass takes the tagger's own measured pace at its threads
(CPU_TAGGER_PACE_POINTS). On MPS nothing was measured, nor on a CUDA node
before its first sonic batch, so the row says it is measuring until a batch
records a pace. A track longer than this machine can hold now
(longest_track_seconds) is in no queue and in no estimate: it waits for free
memory, and is counted apart with what it needs (waiting). Nothing here loads
a model or imports the ML stack: the screen asks on every library event, a
lite Pi included.
"""

import math
import os
import sys
import threading
from typing import Any, Dict, List, Optional

from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

import provenance

SONIC = "sonic"
INSTRUMENTS = "instruments"
FEATURES = "features"       # the re-read of old tracks (reread.py): the sonic pass's decode with no model

# The tagger's pace against the sonic pass's, per device class where it was
# measured. On a CPU it falls with the torch threads the tagger gets, and two
# points were measured (s per minute of audio):
#   - a Raspberry Pi 5, four cores, 2 torch threads: 18.9 / 2.2 = 8.5;
#   - a 32-core x86 CPU on the lite profile, 16 torch threads: 2.89 / 1.09 =
#     2.66 (the synthetic lab library, 2026-11-11).
# Between them the ratio is linear in the log of the threads, and held at the
# nearer point outside them; a measurement on the Pi through the two passes
# (to come) refines both. On a CPU node with the instruments off no
# instrument batch ever replaces this figure, so it is the line the owner
# decides by. CUDA (2026-11-11): a laptop RTX 4090 with 32 cores on the same
# library, 0.15-0.19 / 0.50-0.82 s per minute (the sonic pass is librosa,
# decoding and fpcalc on the CPU) — 0.2 to 0.3, the warm runs 0.3.
CPU_RATIO_POINTS = ((2, 8.5), (16, 2.66))
CUDA_RATIO = 0.3

# The tagger's own pace on a CPU at the same two points (s per minute of
# audio), the estimate before this machine has run either pass: interpolated
# by the tagger's threads as the ratio is — the threads already say how much
# of the machine the tagger takes, so the cores scale nothing further.
CPU_TAGGER_PACE_POINTS = ((2, 18.9), (16, 2.89))

# A file of unknown length counts as five minutes, as the passes' batches do.
UNKNOWN_SECONDS = 300.0

# The sonic pass's queue, driven from media_files (is_analysis_source) — the
# OWNED set. tracks holds millions of trackless phantom rows; driving from
# tracks would scan them all to find owned ones needing analysis. Material
# under one grid window is never queued: no fingerprint, no address, no
# analysis (provenance.MIN_MATERIAL_SECONDS), nor is a file of a copy that is
# away (album_variants.absent_since): nothing can read it until it is back,
# nor a file whose decode was refused (provenance.analysable_file_sql).
# Each row says which of the pass's two records it lacks, so one decode makes
# exactly those — by provenance.pending_sql, the one rule the Library's
# coverage rows read too. A file that returned after a prune is linked back
# to its analysis (provenance.relink_returned_files) after the import's canon
# and again before each pass reads this queue, so it is not pending here.
# Kept here, not with the pass (embeddings.py), so the screens read it without
# the ML stack.
_SONIC_ROWS_SQL = f"""
    SELECT mf.track_id, mf.id AS media_file_id,
           mf.file_path, mf.bit_depth,
           mf.sample_rate, mf.is_lossless,
           mf.duration_seconds,
           mf.cue_start_seconds, mf.cue_end_seconds, mf.file_modified_at,
           mf.file_size_bytes, mf.stat_mtime_ns, mf.stat_ctime_ns,
           (e.id IS NULL OR af.id IS NULL) AS gap,
           {provenance.pending_sql("embeddings", "e", "easrc")} AS embedding_pending,
           {provenance.pending_sql("audio_features", "af", "fasrc")} AS features_pending
    FROM media_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    LEFT JOIN embeddings e ON e.track_id = mf.track_id
    LEFT JOIN analysis_sources easrc ON easrc.id = e.analysis_source_id
    LEFT JOIN audio_features af ON af.track_id = mf.track_id
    LEFT JOIN analysis_sources fasrc ON fasrc.id = af.analysis_source_id
    WHERE {provenance.analysable_file_sql()}
"""

SOURCE_FILES_SQL = f"SELECT * FROM ({_SONIC_ROWS_SQL}) q WHERE true"

PENDING_SQL = (f"SELECT * FROM ({_SONIC_ROWS_SQL}) q"
               " WHERE (q.embedding_pending OR q.features_pending)")

# The instrument pass's queue, from the analysis-source files whose
# instruments are pending by provenance.pending_sql — the one rule the
# Library's coverage rows read too. Material under one grid window is never
# queued (provenance.MIN_MATERIAL_SECONDS), nor a file of a copy that is
# away (album_variants.absent_since), nor one whose decode was refused
# (provenance.analysable_file_sql). Kept here, not with the pass, so the
# estimate reads it without the ML stack.
INSTRUMENTS_ROWS_SQL = f"""
    SELECT mf.track_id, mf.id AS media_file_id, mf.file_path, mf.bit_depth,
           mf.sample_rate, mf.is_lossless, mf.duration_seconds,
           mf.cue_start_seconds, mf.cue_end_seconds, mf.file_modified_at,
           mf.file_size_bytes, mf.stat_mtime_ns, mf.stat_ctime_ns,
           ti.id IS NULL AS gap
      FROM media_files mf
      JOIN album_variants av ON av.id = mf.album_variant_id
      LEFT JOIN track_instruments ti ON ti.track_id = mf.track_id
      LEFT JOIN analysis_sources asrc ON asrc.id = ti.analysis_source_id
     WHERE {provenance.analysable_file_sql()}
"""

INSTRUMENTS_PENDING_SQL = INSTRUMENTS_ROWS_SQL + f"""
       AND {provenance.pending_sql("track_instruments", "ti", "asrc")}
"""


# The running mean forgets: past this much audio (ten hours) the sums are
# scaled down before a batch is added, so the pace follows the machine as it is
# now — a card replaced at the same core count, a backup restored on another
# machine of the same shape — rather than all it ever was.
WINDOW_AUDIO_SECONDS = 36000.0


def _machine():
    """The pace's key: the device, the cores and the CPUs the background's
    model work runs on (a weak supply's one CPU is a pace of its own)."""
    from hardware_profile import resolve, share_width
    profile = resolve()
    return profile.device, profile.cores, share_width(profile)


# What one track holds at once while a pass works on it, in MiB per minute of
# its audio (measured 2026-11-11 on x86, the release image's librosa and soxr):
# the sonic pass holds the 48 kHz decode (11.0) and its 22 050 Hz resample
# with the resampler's transient (10.1); the instrument pass holds the decode
# and the tagger's two resamples, to 16 and 32 kHz, with their transients
# (18.3). Beside them, whatever the length: the features' chunks (80 MiB at
# most in 31 tracks, 2026-12-23: the key's, audio_analysis._key; the amplitude
# block's, amplitude_frames, ~50) and a model's forward over one
# track's windows (FORWARD_MB, measured on x86 the same day, the release image
# and the pinned models in fp32, 2 and 16 torch threads): CLAP's peak above
# its loaded size was 407-467 MiB for 12 windows and 542-619 for 24, the most
# a track has, so it is counted by the track's length, as the grid's windows
# are (embeddings.balanced_k); the tagger's grows with the windows of its batch of 12 (one
# every 30 s) and was 1 720-1 790 MiB for a full batch (an 8-minute track,
# 1 865-1 933 with its resamples). On a CPU and in unified memory (MPS) that
# is RAM; on CUDA it sits in the card's memory, and the host keeps a little.
TRACK_MB_PER_MINUTE = {SONIC: 22.0, INSTRUMENTS: 30.0, FEATURES: 22.0}
TRACK_FIXED_MB = 96.0
# (a track of up to so many seconds, the forward's MiB), shortest first
_CLAP_FORWARD = ((480.0, 470.0), (1200.0, 520.0), (math.inf, 620.0))
FORWARD_MB = {SONIC: {"cpu": _CLAP_FORWARD, "mps": _CLAP_FORWARD, "cuda": ((math.inf, 64.0),)},
              INSTRUMENTS: {"cpu": ((math.inf, 1800.0),), "mps": ((math.inf, 1800.0),),
                            "cuda": ((math.inf, 64.0),)},
              FEATURES: {device: ((math.inf, 0.0),) for device in ("cpu", "mps", "cuda")}}

# The memory a pass's own model takes from what a track may hold, in GB, while
# it is not resident: its weights and runtime in RAM on a CPU and in unified
# memory (MPS), only the host side on CUDA, where the weights sit in the
# card's memory. The AST+PaSST pair's is the ~0.9 GiB a lite x86 node's peak
# rose by with it; CLAP's on a CPU its 0.6 GB of fp32 weights and the 0.2 GB
# the process keeps after its first track (the libraries' code, librosa's
# compiled loops; 2026-12-23).
MODEL_RAM_GB = {"clap": {"cpu": 0.8, "mps": 1.0, "cuda": 0.3},
                "tagger": {"cpu": 1.0, "mps": 1.0, "cuda": 0.3}}

# Of it, the weights that stay pages of their file on a CPU (CLAP's, AST's:
# fp32, never copied). Linux counts such pages as available though they are
# mapped: it can drop them, and a forward then reads them again.
MAPPED_GB = {"clap": 0.6, "tagger": 0.35}

PASS_MODEL = {SONIC: "clap", INSTRUMENTS: "tagger"}


def resident(model: str) -> bool:
    """Whether `model` is loaded in this process now — read off the
    process-wide caches the models are kept in (model_cache.resident), never
    off one pass's instance: a model given back counts as one to load again."""
    import model_cache
    return model_cache.resident(model)


def model_gb(model: str) -> float:
    """What `model` takes once loaded on this machine's device."""
    return MODEL_RAM_GB[model][_machine()[0]]


def reserve_gb(kinds) -> float:
    """What the passes `kinds` take for their own models from what a track may
    hold: each one's while it is not resident, and once it is, on Linux, the
    weights a forward reads that the system still counts as available
    (MAPPED_GB). Nothing is set aside for a model that is not theirs: one
    already loaded is gone from what is available, read again as each batch
    is planned, and one that comes while a batch runs — a search's text
    encoder, the translator — asks for its own room before it loads
    (model_cache.ask_room). Until 2026-12-23 both were set aside always, 2.1
    and 3 GB, and a computer of 8 GB analysed nothing."""
    counted_free = sys.platform == "linux" and _machine()[0] == "cpu"
    return sum(model_gb(m) if not resident(m) else MAPPED_GB[m] if counted_free else 0.0
               for m in {PASS_MODEL[k] for k in kinds if k in PASS_MODEL})


# Per hierarchy version: the group's use, its statistics, the statistics that
# count the page cache it may drop
_CGROUP_USE = {2: ("memory.current", "memory.stat", ("inactive_file", "active_file")),
               1: ("memory.usage_in_bytes", "memory.stat", ("total_inactive_file", "total_active_file"))}


def _cgroup_room_bytes() -> Optional[int]:
    """What the process's control group still allows — the tightest memory
    limit on it or above it, less that group's use, the page cache it may
    drop not counted as use — or None where no limit is set. The active cache
    counts as droppable too, as in the system's own MemAvailable: the 2.1 GB
    of a search's text encoder on a CPU are pages of its file, read by every
    query, and in a container of 2 GB they left a pass no room at all, where
    both went on together (measured 2026-12-23)."""
    from desktop.machine_tier import cgroup_memory_limit
    found = cgroup_memory_limit()
    if found is None:
        return None
    limit, directory, version = found
    used_name, stat_name, reclaimable = _CGROUP_USE[version]
    try:
        used = int(open(os.path.join(directory, used_name)).read().strip())
    except (OSError, ValueError):
        return None
    try:
        stat = dict(line.split() for line in open(os.path.join(directory, stat_name)))
        used -= sum(int(stat.get(name, 0)) for name in reclaimable)
    except (OSError, ValueError):
        pass
    return limit - used


def available_memory_gb() -> float:
    """The memory this machine can still give, in GB: what the system says
    is available, within the container's limit where one is set."""
    try:
        import psutil
        available = psutil.virtual_memory().available
    except ImportError:
        available = None
        try:
            for line in open("/proc/meminfo"):
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
        except OSError:
            pass
        if available is None:
            available = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    room = _cgroup_room_bytes()
    if room is not None:
        available = min(available, room)
    return available / 1e9


def grantable_memory_gb() -> float:
    """What this machine can give before the system ends a process for the
    want of it, in GB: what is available, and the free swap where no
    container's limit stands under it."""
    available = available_memory_gb()
    if _cgroup_room_bytes() is not None:
        return available
    try:
        import psutil
        return available + psutil.swap_memory().free / 1e9
    except ImportError:
        return available


# How far what is available moves from the reading the screens went by last
# before they go by a new one, in GB: more than an idle machine's own coming
# and going
SAID_STEP_GB = 0.25
_said_gb: Optional[float] = None
_said_lock = threading.Lock()


def said_memory_gb(fresh: bool = False) -> float:
    """What is available as the screens go by it: the reading of last time
    until the machine's is SAID_STEP_GB away from it. A page asks at every
    library event, several a second while a pass drains, and a line that
    stands by a bound — the tracks that wait, the trail's Analyse library —
    came and went with each. `fresh`: the machine's own, which the screens
    then go by — a run's end, which met it."""
    global _said_gb
    now = available_memory_gb()
    with _said_lock:
        if fresh or _said_gb is None or abs(now - _said_gb) >= SAID_STEP_GB:
            _said_gb = now
        return _said_gb


# The share of what is available a track may take: the rest is left, as the
# batch budget leaves it
HEADROOM = 0.85


def _overhead_mb(kinds, seconds: float) -> float:
    """What a pass holds beside what grows with the track, for one of
    `seconds`, in MiB."""
    device = _machine()[0]
    return TRACK_FIXED_MB + max(next(mb for upto, mb in FORWARD_MB[k][device] if seconds <= upto)
                                for k in kinds)


def _left_mb(kinds, available: Optional[float] = None) -> float:
    """What is available — now, or as the caller read it, in GB — less the
    headroom and the passes' own models (reserve_gb), in MiB."""
    if available is None:
        available = available_memory_gb()
    return (available * HEADROOM - reserve_gb(kinds)) * 1e3 / 1.048576


def room_mb(kinds, seconds: float) -> float:
    """What a track of `seconds` may hold on this machine now, in MiB, for the
    passes `kinds`: what is left (_left_mb) less what a pass holds beside it
    (_overhead_mb)."""
    return _left_mb(kinds) - _overhead_mb(kinds, seconds)


def longest_track_seconds(kinds, available: Optional[float] = None) -> float:
    """The longest track the passes `kinds` (SONIC, INSTRUMENTS, or both)
    may take on this machine now, or with `available` GB free: room_mb at what one track holds per minute
    of its audio (TRACK_MB_PER_MINUTE, the larger of the kinds). The decode
    and its resamples scale with the track's length, so a track past this is
    left out — by its known duration where the queue reads it, at each
    batch's planning where what is available moved since, and by the decode
    itself where a duration under-stated it (audio_analysis.TrackTooLong) —
    never deleted; it waits for the memory (needed_gb, waiting), and its
    analysis can come from the network."""
    per_minute = max(TRACK_MB_PER_MINUTE[k] for k in kinds)
    left, device = _left_mb(kinds, available), _machine()[0]
    # by the forward's steps, the shortest tracks first: past a step the
    # forward takes more, so the longest held may stand at the step itself
    longest = 0.0
    for upto in sorted({upto for k in kinds for upto, _ in FORWARD_MB[k][device]}):
        held = min(upto, (left - _overhead_mb(kinds, upto)) / per_minute * 60.0)
        longest = max(longest, held)
        if held < upto:
            break
    return longest


def needed_gb(kinds, seconds: float) -> float:
    """The memory that has to be available for the passes `kinds` to take a
    track of `seconds`, in GB: longest_track_seconds the other way round."""
    held = _overhead_mb(kinds, seconds) + max(TRACK_MB_PER_MINUTE[k] for k in kinds) * seconds / 60.0
    return (held * 1.048576 / 1e3 + reserve_gb(kinds)) / HEADROOM


def stream_fits(data: bytes, lengths, kinds) -> tuple:
    """(fits, MiB a stream's analysis needs, MiB there is room for): a
    stream is decoded whole at its native rate and channels as float32,
    folded to mono and resampled to 48 kHz (librosa.load), so its decode,
    not a file's, bounds it — read from its own header (frames, rate,
    channels), which also outranks a catalogue length that lies. Checked
    against what a decode held (2026-11-11, x86): 33-34 MiB a minute for
    44.1 kHz/16-bit stereo, 66 for 96/24 stereo, where this model says 41
    and 77. A header the reader cannot parse, or one that leaves its length
    unsaid (a FLAC written to a pipe), counts as stereo at 48 kHz over the
    longest catalogue length. The compressed bytes are held throughout."""
    import io
    import soundfile
    try:
        info = soundfile.info(io.BytesIO(data))
        frames, rate, channels = info.frames, info.samplerate, info.channels
    except RuntimeError:
        frames = 0
    if frames <= 0 or frames >= 1 << 62:
        rate, channels = 48000, 2
        frames = int(max(lengths) * rate)
    seconds = frames / rate
    decode = (frames * 4 * (channels + 1) + seconds * 48000 * 4) / 2 ** 20
    minutes = seconds / 60.0
    analysis = max(TRACK_MB_PER_MINUTE[k] for k in kinds) * minutes
    need = len(data) / 2 ** 20 + max(decode, analysis)
    room = room_mb(kinds, seconds)
    return need <= room, need, room


def _interpolated(points, threads: int) -> float:
    (t0, v0), (t1, v1) = points
    t = min(max(threads, t0), t1)
    return v0 + (v1 - v0) * math.log(t / t0) / math.log(t1 / t0)


def _tagger_threads() -> int:
    """The torch threads the tagger runs with on a CPU (the profile's cap,
    else every core)."""
    from hardware_profile import resolve
    profile = resolve()
    return profile.torch_cpu_threads or profile.cores


def tagger_to_sonic(device: str) -> Optional[float]:
    """The tagger's pace against the sonic pass's on this device class, or
    None where it was never measured (MPS)."""
    if device == "cuda":
        return CUDA_RATIO
    if device != "cpu":
        return None
    return _interpolated(CPU_RATIO_POINTS, _tagger_threads())


def record(db: Session, kind: str, wall_seconds: float, audio_seconds: float,
           share: Optional[int] = None) -> None:
    """A batch of the pass `kind` (SONIC, INSTRUMENTS) finished: `audio_seconds`
    of audio analysed in `wall_seconds` on `share` CPUs (the batch's own,
    hardware_profile.thread_share; else the machine's share now). A batch
    that analysed nothing says nothing about the pace."""
    if audio_seconds <= 0:
        return
    device, cores, now = _machine()
    share = now if share is None else share
    db.execute(sa_text("""
        INSERT INTO analysis_pace (pass, device, cores, share, batches, audio_seconds, wall_seconds)
        VALUES (CAST(:kind AS analysis_pass), CAST(:device AS compute_device), :cores, :share, 1,
                :audio, :wall)
        ON CONFLICT (pass, device, cores, share) DO UPDATE
           SET batches = analysis_pace.batches + 1,
               audio_seconds = LEAST(analysis_pace.audio_seconds, :window)
                               + EXCLUDED.audio_seconds,
               wall_seconds = analysis_pace.wall_seconds
                              * LEAST(1.0, :window / analysis_pace.audio_seconds)
                              + EXCLUDED.wall_seconds,
               updated_at = CURRENT_TIMESTAMP"""),
        {"kind": kind, "device": device, "cores": cores, "share": share, "window": WINDOW_AUDIO_SECONDS,
         "audio": audio_seconds, "wall": max(0.0, wall_seconds)})


def pace(db: Session, kind: str) -> Optional[float]:
    """The pass's wall seconds per minute of audio on this machine, or None
    before its first batch here."""
    device, cores, share = _machine()
    return db.execute(sa_text("""
        SELECT wall_seconds / (audio_seconds / 60.0) FROM analysis_pace
         WHERE pass = CAST(:kind AS analysis_pass) AND device = CAST(:device AS compute_device)
           AND cores = :cores AND share = :share"""),
        {"kind": kind, "device": device, "cores": cores, "share": share}).scalar()


# A queue's row this machine can hold now (longest_track_seconds), by the
# file's known duration — a file of unknown length is taken, as before.
def within_reach_sql(alias: str = "mf") -> str:
    return f" AND ({alias}.duration_seconds IS NULL OR {alias}.duration_seconds <= :longest)"


def beyond_reach_sql(alias: str = "mf") -> str:
    return f" AND {alias}.duration_seconds > :longest"


def audio_seconds(row) -> float:
    """A queue row's audio as a batch counts it."""
    return float(row.duration_seconds) if row.duration_seconds else UNKNOWN_SECONDS


def held_together(rows, longest: float) -> tuple:
    """A batch's rows against what this machine holds now
    (longest_track_seconds): (those that fit together from its head — whole
    tracks are held decoded for the batch —, those with no room alone, the
    rest of the batch). A file of unknown length is taken, alone if need be."""
    held, over, seconds = [], [], 0.0
    for at, row in enumerate(rows):
        if row.duration_seconds is not None and row.duration_seconds > longest:
            over.append(row)
            continue
        if held and seconds + audio_seconds(row) > longest:
            return held, over, rows[at:]
        held.append(row)
        seconds += audio_seconds(row)
    return held, over, []


_QUEUES = {SONIC: PENDING_SQL, INSTRUMENTS: INSTRUMENTS_PENDING_SQL}


def _wait(kind: str, tracks: int, shortest, longest, available: float) -> Dict[str, Any]:
    """`tracks` of a pass's queue that wait for free memory, the shortest and
    the longest of them in seconds, as the screens and the run say it:
    `needs_gb`, what the shortest and the longest need, rounded up, and
    `free_gb`, the reading they were held against, rounded down — so the two never read
    alike while a track waits."""
    needs: List[float] = [] if not tracks else [
        math.ceil(needed_gb([kind], float(s)) * 10) / 10 for s in (shortest, longest)]
    return {"tracks": int(tracks), "needs_gb": needs,
            "free_gb": math.floor(available * 10) / 10}


def waiting(db: Session, kind: str, reanalyze: bool, fresh: bool = False) -> Dict[str, Any]:
    """The tracks of a pass's queue this machine cannot hold, and what they
    need (_wait), by the reading the screens go by (said_memory_gb)."""
    available = said_memory_gb(fresh)
    row = db.execute(sa_text(f"""
        SELECT count(*), min(q.duration_seconds), max(q.duration_seconds)
          FROM ({_QUEUES[kind]}) q WHERE true{beyond_reach_sql("q")}"""),
        {"min_seconds": provenance.MIN_MATERIAL_SECONDS, "reanalyze": reanalyze,
         "longest": longest_track_seconds([kind], available)}).one()
    return _wait(kind, *row, available)


def waiting_said(wait: Dict[str, Any]) -> str:
    """waiting()'s answer in a run's outcome; nothing where no track waits.
    The Library screen says the same in its own words (_memoryWaitLine)."""
    n = wait["tracks"]
    if not n:
        return ""
    low, high = wait["needs_gb"]
    needs = f"{low} GB" if low == high else f"{low} to {high} GB"
    return (f"{n} track{'' if n == 1 else 's'} wait{'s' if n == 1 else ''} for free memory: "
            f"{'it needs' if n == 1 else 'they need'} {needs}, {wait['free_gb']} GB is free now")


def fit_now_said(n: int) -> str:
    """The tracks a run left for want of memory that has come back since, in
    its outcome."""
    return (f"{n} track{'' if n == 1 else 's'} waited for free memory, and it is free now: "
            "start the analysis again")


def outran_tags_said(n: int) -> str:
    """The tracks a run stopped decoding at what this machine holds, their
    tags saying less or nothing, in its outcome."""
    return (f"{n} track{' is longer than its tags say and needs' if n == 1 else 's are longer than their tags say and need'}"
            " more free memory than there was")


def sonic_work_now(db: Session, reanalyze: bool) -> bool:
    """Whether the sonic pass has a track to take on this machine: its queue
    less the tracks that wait for memory (waiting). EXISTS, not a count: it stops
    at the first hit."""
    return bool(db.execute(sa_text(
        f"SELECT EXISTS (SELECT 1 FROM ({PENDING_SQL}) q WHERE true{within_reach_sql('q')})"),
        {"min_seconds": provenance.MIN_MATERIAL_SECONDS, "reanalyze": reanalyze,
         "longest": longest_track_seconds([SONIC], said_memory_gb())}).scalar())


def instruments_pending(db: Session, reanalyze: bool) -> tuple:
    """(tracks, seconds of audio) in the instrument pass's queue that this
    machine can hold, and the tracks past it (_wait), by the reading the
    screens go by (said_memory_gb)."""
    available = said_memory_gb()
    longest = longest_track_seconds([INSTRUMENTS], available)
    params = {"min_seconds": provenance.MIN_MATERIAL_SECONDS, "reanalyze": reanalyze,
              "unknown": UNKNOWN_SECONDS, "longest": longest}
    within = "(q.duration_seconds IS NULL OR q.duration_seconds <= :longest)"
    row = db.execute(sa_text(f"""
        SELECT count(*) FILTER (WHERE {within}),
               COALESCE(sum(COALESCE(q.duration_seconds, :unknown)) FILTER (WHERE {within}), 0),
               count(*) FILTER (WHERE NOT {within}),
               min(q.duration_seconds) FILTER (WHERE NOT {within}),
               max(q.duration_seconds) FILTER (WHERE NOT {within})
          FROM ({INSTRUMENTS_PENDING_SQL}) q"""), params).one()
    return int(row[0]), float(row[1]), _wait(INSTRUMENTS, *row[2:], available)


def estimate(db: Session, reanalyze: bool) -> Dict[str, Any]:
    """What the instrument pass has left here and how long it would take:
    `tracks` and `audio_seconds` pending, `pace` (s per minute of audio) and
    `seconds` of analysis — both None while there is no pace to say —, and
    `basis`: 'measured' (this machine's instrument batches), 'sonic' (its
    sonic pace × the device class's ratio), 'reference' (the tagger's
    measured CPU pace at this machine's threads) or 'measuring' (no pace to
    start from — MPS, or a CUDA node before its first sonic batch: the first
    batch says); `waiting`, the pending tracks this machine cannot hold now (_wait),
    left out of the rest."""
    tracks, audio, beyond = instruments_pending(db, reanalyze)
    measured = pace(db, INSTRUMENTS)
    device = _machine()[0]
    ratio = tagger_to_sonic(device) if measured is None else None
    sonic = pace(db, SONIC) if ratio is not None else None
    if measured is not None:
        per_minute, basis = measured, "measured"
    elif sonic is not None:
        per_minute, basis = sonic * ratio, "sonic"
    elif device == "cpu":
        per_minute, basis = _interpolated(CPU_TAGGER_PACE_POINTS, _tagger_threads()), "reference"
    else:
        per_minute, basis = None, "measuring"
    return {"tracks": tracks, "audio_seconds": audio, "pace": per_minute, "basis": basis,
            "seconds": audio / 60.0 * per_minute if per_minute is not None else None,
            "waiting": beyond}
