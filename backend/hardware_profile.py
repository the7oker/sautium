"""Hardware profile resolution — full / standard / lite.

One place that answers "how much machine is this node" and expands the
answer into the effective feature set consumed at the existing seams
(model pre-warm list, analysis availability, stream-enrichment mode,
pool sizes). See docs/design/HARDWARE-TIERS.md for the tier matrix.

Selection is AUTOMATIC (Valerii, 2026-07-10: no manual picker — the
detection must be good enough on its own). The only override is the
SAUTIUM_PROFILE env var, kept for diagnostics and for simulating a
weaker machine (mirrors SAUTIUM_ACCEL_MEMORY_GB). Resolution happens
once per process.

Auto-detection keys off TOTAL accelerator memory, not free — tiers
describe the machine, not the moment. Every figure is in GiB, the unit
the box and the spec sheet use: a "16 GB" card is 16 GiB, and printing
it as 17.2 decimal GB made the owner ask where the number came from.
- CUDA:  >=7.5 GiB VRAM -> full, >=5.5 GiB -> standard, else lite
- MPS:   >=23 GiB unified -> full, >=15 GiB -> standard, else lite
- CPU-only -> lite (a CPU runs the sonic pass at a second or two per minute
  of audio, and the instrument tagger at three to nine times that — fewer
  torch threads, the larger the factor: lite keeps the tagger behind the
  owner's switch, off by default)
A machine with <12 GB system RAM is demoted one tier: on CUDA the
whole-track audio buffers live in system RAM, and the model set +
Postgres + OS don't fit a full/standard working set below that.

How long a loaded model stays is a third choice, the owner's again
(`compute.models_kept`, MODELS-ON-DEMAND-1, 2026-11-28): kept in memory —
the profile's pre-warm set loads at the start and what loads stays — or
loaded when needed and given back at the work's end (model_cache's
residency). Its default is the profile's (`models_kept_by_default`): kept
on full and standard, whose card's memory is the models'; when needed on
lite, a CPU or a small card sharing memory with everything else. It applies
without a restart and removes nothing stored.

A node whose models run on the CPU keeps its background model work to half
of what it may use, at the lowest priority (QUIET-PI-1, B-291: a Pi's
lite cap leaked to 340 % of four cores): each thread whose work nobody
waits on — the background loop's, the analysis run's, a stream's analysis,
the CLI's analysis — calls `into_the_share` at its start, and Linux hands
its CPUs and its nice to every thread and process it makes after (torch's
and the Arm Compute Library's OpenMP teams, the decode pool, ffmpeg). A
person's work — a search's or the assistant's query, a page's warm-up —
keeps every CPU at normal priority. Such a node keeps quiet hours by
default too (`quiet_by_default`).

`models` is the separate axis — whether the model stack runs here — and
`ml_available` is its one reading (`models == 'on'`):
- 'absent': torch is not installed. The ML wheels do not exist for the
  platform (Intel macOS — PyTorch stopped at 2.2.2 there, see
  backend/requirements-ml.txt), the image was built without them
  (Dockerfile.mac's MODELS=0), or a launcher's stack is still on its way
  (backend/ml_stack.py) — or torch is installed and did not load in this
  process, or a launcher's stack is shadowed by what an old copy left
  (`ml_stack.foreign`; `not_loaded` says why);
- 'off': installed, and the owner switched "AI models on this machine" off
  (user_settings `compute.models`, PI-NODE-2B) — the choice a small board is
  born with (db_migrate's birth preset). Read once per process, here, before
  anything imports torch: an off node never loads it (181 MiB at rest on a
  Pi 5), and a change of the switch takes a restart — on a launcher, turning
  it on takes the stack at once (ml_stack.switch_on);
- 'on': everything else.
A node whose models are off or absent is lite by tier (no accelerator is
looked for). Every ML-gated property folds `ml_available` in, so one check
keeps such a node off the model paths even when SAUTIUM_PROFILE forces a tier
the machine cannot honour. Lite with no models is what a person meets as
"Nano" (`nano`): it analyses nothing, and sound features arrive from other
nodes.
"""

import functools
import importlib.util
import logging
import os
import threading
from dataclasses import dataclass
from typing import List, Optional

logger = logging.getLogger(__name__)

PROFILES = ("full", "standard", "lite")
MODELS_SETTING = "compute.models"
MODELS_KEPT_SETTING = "compute.models_kept"
_GIB = 1024 ** 3

_IO_WORKER_CAP = {"full": 16, "standard": 8, "lite": 4}
_PREFETCH_CAP = {"full": 4, "standard": 4, "lite": 2}
_PREWARM = {
    # Discovery degrades per-channel when a model is cold (is_loaded ->
    # "loading" + kick_load), so a shorter pre-warm list costs first-query
    # latency on the dropped models, never correctness. MADLAD is only used
    # for non-ASCII Sound queries — on standard it warms on first use. Read
    # only while the models are kept (model_cache.prewarm).
    "full": ("clap", "enrichment", "lyrics", "translate"),
    "standard": ("clap", "enrichment", "lyrics"),
    "lite": (),
}


# The wait after the music on a node with no accelerator, in minutes — the
# owner's idea (2026-12-12, B-417): "є сенс запускати фонову роботу не відразу
# на слабких машинах а з затримкою наприклад пів години". A pause is often a
# short one, and a model a CPU loads and runs in it holds the cores HQPlayer
# wants back at the next play; on an accelerator a pass costs the music
# nothing of the kind, and nothing waits by default
AFTER_MUSIC_MIN = 30


@dataclass(frozen=True)
class HardwareProfile:
    name: str                    # full | standard | lite
    source: str                  # 'auto' | 'user' | 'env'
    device: str                  # cuda | mps | cpu
    accel_name: Optional[str]    # the GPU / chip as the driver names it
    accel_memory_gb: float       # total VRAM / unified memory / RAM, GiB
    ram_gb: float                # GiB
    cores: int
    models: str = "on"           # on | off (the owner's switch) | absent (not installed)

    @property
    def ml_available(self) -> bool:
        """The model stack runs here: installed, and not switched off."""
        return self.models == "on"

    @property
    def nano(self) -> bool:
        """The smallest node: lite, and no model runs."""
        return self.name == "lite" and not self.ml_available

    @property
    def prewarm_keys(self) -> tuple:
        if not self.ml_available:
            return ()
        return _PREWARM[self.name]

    @property
    def models_kept_by_default(self) -> bool:
        """"Models in memory" while the owner never set it
        (compute.models_kept): kept on full and standard, loaded when needed
        on lite."""
        return self.name != "lite"

    @property
    def models_on_cpu(self) -> bool:
        """The models run here, on the CPU: no accelerator of their own."""
        return self.ml_available and self.device == "cpu"

    @property
    def after_music_by_default(self) -> int:
        """The wait after the music, in minutes, while the person never set
        it (enrichment.after_music_min): AFTER_MUSIC_MIN where nothing
        but the CPU runs the models or the similar artists' round — no
        accelerator, a node with no model included —, none elsewhere."""
        return AFTER_MUSIC_MIN if self.device == "cpu" else 0

    @property
    def quiet_by_default(self) -> bool:
        """The quiet hours while the owner never moved their switch
        (quiet.enabled): kept where the models run on the CPU — a Pi in a
        bedroom, whose fan the night hears —, off elsewhere."""
        return self.models_on_cpu

    @property
    def local_analysis(self) -> bool:
        """The sonic pass runs here — the segment grid, CLAP and librosa,
        the cheap part of the analysis — on every profile with the ML
        stack, lite included (a Pi analyses a 5 000-track library in about
        a day). The instrument pass follows the owner's switch
        (routers.settings.instruments_on)."""
        return self.ml_available

    @property
    def instruments_by_default(self) -> bool:
        """The switch's value while the owner never set it
        (enrichment.instruments): on for full and standard, off for lite,
        where the tagger costs ~19 s per minute of audio on a Pi — five days
        for 5 000 tracks. A profile decides what the node computes, never
        what it keeps: off, nothing stored is removed."""
        return self.ml_available and self.name != "lite"

    @property
    def translation_available(self) -> bool:
        """MADLAD ct2-int8 (~3GB RAM, CPU-only runtime): full pre-warms it,
        standard lazy-loads on the first non-ASCII sound query, lite never
        loads it — the sound scope degrades per query to English-only
        (HARDWARE-TIERS sound-scope policy)."""
        return self.ml_available and self.name != "lite"

    @property
    def unload_instruments_after_run(self) -> bool:
        """Release AST+PaSST after a bulk run (whichever "Models in memory"
        says) and, while the models are kept, at the stream queue's drain —
        given back, the residency releases it at the same ends. On CUDA-full the resident pair is cheap
        next to dedicated VRAM headroom and keeps re-enrichment instant. On
        MPS it is ALWAYS released — unified memory is shared with the OS, and
        holding tagger weights between rare runs is what a 24GB Mac notices
        as "memory never came back"."""
        if self.device == "mps":
            return True
        return self.name != "full"

    @property
    def torch_cpu_threads(self) -> int | None:
        """Intra-op thread cap for CPU inference; None = leave torch alone.
        Without it torch grabs every core and starves the decode pool +
        the event loop on small machines. An MPS node has it too: since
        2026-10-25, for the text encoder's copy on its CPU then (gone since
        2026-12-05, B-25), and for what torch still runs there."""
        if self.device == "cuda":
            return None
        if self.name == "lite" or (self.device == "cpu" and has_share()):
            # The background share's width (machine_tier.background_cpus:
            # half the usable cores, at least one): a background pass's team
            # must not exceed its CPUs. On x86 libgomp's workers spin-wait,
            # so a team wider than the share pays for it — a team of 6 on a
            # share of 4 cost a pass 19 % and a person's search during it
            # 117 against 77 ms (MORE-BUILD-1 § 0.13, Q9). The count is
            # process-wide (torch reads no per-thread one), so the person's
            # search takes it too: 52 against 44 ms with nothing running.
            # A weak supply's one CPU is the exception, on a Pi alone (B-302)
            return max(1, self.cores // 2)
        return min(self.cores, max(2, self.cores - 2))

    @property
    def io_workers(self) -> int:
        return min(self.cores, max(2, min(_IO_WORKER_CAP[self.name], self.cores)))

    @property
    def prefetch_workers(self) -> int:
        return max(1, min(_PREFETCH_CAP[self.name], self.cores))

    def describe(self) -> dict:
        return {
            "profile": self.name,
            "nano": self.nano,
            "models": self.models,
            "source": self.source,
            "detected": {
                "device": self.device,
                "accel_name": self.accel_name,
                "accel_memory_gb": round(self.accel_memory_gb, 1),
                "ram_gb": round(self.ram_gb, 1),
                "cores": self.cores,
                "ml_available": self.ml_available,
                "auto_tier": _auto_tier(self.device, self.accel_memory_gb,
                                        self.ram_gb),
            },
            "effective": {
                "prewarm": list(self.prewarm_keys),
                "local_analysis": self.local_analysis,
                "instruments_by_default": self.instruments_by_default,
                "io_workers": self.io_workers,
            },
        }


def cap_torch_threads(profile: Optional["HardwareProfile"] = None) -> Optional[int]:
    """Cap torch's intra-op threads at the profile's (torch_cpu_threads), the
    one place every process that runs a model does it — the backend at its
    start, the CLI's analysis commands — so a pass's pace is recorded under
    the threads the estimate reads. Returns the cap, or None where none
    applies."""
    profile = profile or resolve()
    if not (profile.ml_available and profile.torch_cpu_threads):
        return None
    import torch
    torch.set_num_threads(profile.torch_cpu_threads)
    return profile.torch_cpu_threads


# The background share's priority: the lowest a thread can take
BACKGROUND_NICE = 19


# The power supply as this process knows it (B-302 (a)): the host agent's
# read of the current it negotiated — the kept answer at the start, this
# start's when it comes (the route), the CLI's the kept one — and a dip of
# the voltage this start (power_watch). Set by those events, never polled.
SUPPLY_NEEDED_MA = 5000          # a Raspberry Pi 5's official supply
# The supply as this process knows it — the one source of what the share
# runs by and what This machine says of it. `read`: the host agent's last
# read ({max_current_ma, usb_high, read_at, kept}: kept = an earlier start's
# answer, until this start's comes), or None
_supply = {"read": None, "dipped": False}
_share_threads = threading.local()


def has_share() -> bool:
    """Whether this platform has the background's share: a thread affinity
    the threads a thread makes inherit (Linux). macOS has none, and Windows
    copies neither priority nor affinity into new threads (B-294)."""
    return hasattr(os, "sched_setaffinity")


def supply_weak() -> bool:
    """Under 5 A read, or a dip seen: the background's share is one CPU."""
    read = _supply["read"]
    ma = read and read["max_current_ma"]
    return _supply["dipped"] or (ma is not None and ma < SUPPLY_NEEDED_MA)


def supply_read() -> Optional[dict]:
    return _supply["read"]


def note_supply_read(max_current_ma: Optional[int], *, usb_high: Optional[bool] = None,
                     read_at=None, kept: bool = False) -> None:
    """The host agent's read of the supply: it narrows (or widens) the share
    from each in-share thread's next model pass (device.heavy_pass)."""
    before = supply_weak()
    _supply["read"] = {"max_current_ma": max_current_ma, "usb_high": usb_high, "read_at": read_at, "kept": kept}
    if supply_weak() != before:
        logger.warning("the power supply reads %s mA: background work runs on %s", max_current_ma,
                       "one CPU" if supply_weak() else "its usual share")


def note_supply_dip() -> None:
    if not _supply["dipped"]:
        _supply["dipped"] = True
        logger.warning("the voltage dipped: background work runs on one CPU from its next model pass")


def supply_from_kept() -> None:
    """At a start: the kept answer of the last read (a supply is changed with
    the power off, so the last start's read is almost always this one's —
    the design session's Q1). This start's answer corrects it either way;
    where no agent is now none will, so an old read governs nothing."""
    from db_pool import db_query
    import host_channel
    if not host_channel.available():
        return
    row = db_query("SELECT report, answered_at FROM host_requests WHERE verb = 'power' AND outcome = 'done'")
    view = host_channel.read_power(row[0]["report"]) if row else None
    if view is not None:
        note_supply_read(view["max_current_ma"], usb_high=view["usb_high"], read_at=row[0]["answered_at"],
                         kept=True)


def into_the_share(profile: Optional["HardwareProfile"] = None) -> bool:
    """The calling thread's work is nobody's wait: on a node whose models
    run on the CPU it runs on the background share (half of what the node
    may use, machine_tier.background_cpus) at nice 19 from here on — and so
    does every thread and process it makes after, which Linux copies both
    into. Called first thing on such a thread, before any model work: a
    pool it makes before the call keeps the CPUs it was made with. Numpy's
    and scipy's BLAS, whose threads the importing thread made, do one thread
    of work from here on (the sonic pass's librosa). True where it applied;
    False on another node, and on macOS and Windows, which hand neither on
    (B-294)."""
    profile = profile or resolve()
    if not profile.models_on_cpu:
        return False
    from desktop import machine_tier
    cpus = machine_tier.background_cpus(weak_supply=supply_weak())
    if cpus is None:
        return False
    if threading.current_thread() is threading.main_thread():
        # The process's affinity reads as its main thread's: entering the
        # share, a CLI's analysis keeps the process's CPUs as they were. A
        # node's main thread never enters, and its reads follow a cpuset
        # changed under way (docker update --cpuset-cpus)
        machine_tier.remember_process_cpus()
    tid = threading.get_native_id()
    os.sched_setaffinity(tid, cpus)
    # device.heavy_pass calls reshare on such a thread, so a supply read or a
    # dip after its start narrows it from its next model pass
    _share_threads.inside = True
    # One way: a thread without privilege may lower its priority, never
    # raise it again — the threads this is called on are the work's own
    os.setpriority(os.PRIO_PROCESS, tid, BACKGROUND_NICE)
    # librosa → scikit-learn brings threadpoolctl wherever the models run
    from threadpoolctl import ThreadpoolController
    ThreadpoolController().select(prefix="libscipy_openblas").limit(limits=1)
    logger.debug("this thread's work is the background's: CPUs %s, nice %d", cpus, BACKGROUND_NICE)
    return True


def share_width(profile: Optional["HardwareProfile"] = None) -> int:
    """How many CPUs the background's model work runs on: the share's width
    (machine_tier.background_cpus) on a node whose models run on the CPU and
    whose platform hands an affinity on; every core elsewhere. The analysis
    pace is kept per width (analysis_pace._machine)."""
    profile = profile or resolve()
    if profile.models_on_cpu:
        from desktop.machine_tier import background_cpus
        cpus = background_cpus(weak_supply=supply_weak())
        if cpus is not None:
            return len(cpus)
    return profile.cores


def thread_share() -> int:
    """The CPUs the calling thread's model work runs on now: its own affinity
    where it is in the background's share — which another share thread's
    reshare may have moved — else the share's width."""
    if getattr(_share_threads, "inside", False):
        return len(os.sched_getaffinity(0))
    return share_width()


def share_narrowed(profile: Optional["HardwareProfile"] = None) -> bool:
    """A weak supply took the background's model work to one CPU it would
    not otherwise be on (a node of one or two CPUs, or one capped to them,
    has a share of one either way)."""
    profile = profile or resolve()
    if not (supply_weak() and profile.models_on_cpu):
        return False
    from desktop.machine_tier import background_cpus
    usual = background_cpus()
    return usual is not None and len(usual) > 1


def reshare() -> None:
    """At a model pass's start on a background thread (device.heavy_pass):
    the share as it is now — one CPU once the supply reads weak or dipped
    after the thread's start, the usual share again once a read says so.
    What the thread makes from here follows it (a decode pool and ffmpeg
    made per batch); a pool it made earlier — torch's OpenMP team, made at
    its first parallel region and kept, measured 2026-12-08 — keeps the CPUs
    it was made on, so every thread of this process on the thread's present
    CPUs moves with it: only the share's own threads run there (a person's
    run on every usable CPU, the share is never all of them). Another share
    thread already moved finds nothing to do. A person's thread was never
    put in the share: nothing here."""
    if not getattr(_share_threads, "inside", False):
        return
    from desktop.machine_tier import background_cpus, process_cpus
    cpus = background_cpus(weak_supply=supply_weak())
    now = os.sched_getaffinity(0)
    if cpus is None or set(cpus) == now:
        return
    if now == set(process_cpus()):
        # On every CPU of the process: a cpuset changed under way took the
        # thread off its share (the kernel's fallback), and the process's own
        # threads are on the same CPUs — this thread alone goes back
        os.sched_setaffinity(0, cpus)
        logger.info("this background thread's share is CPUs %s again", cpus)
        return
    moved = 0
    for tid in _tasks():
        try:
            if os.sched_getaffinity(tid) == now:
                os.sched_setaffinity(tid, cpus)
                moved += 1
        except ProcessLookupError:
            continue        # a thread that ended since the folder was listed
    logger.info("the background's share is now CPUs %s (%d threads moved)", cpus, moved)


def _tasks() -> List[int]:
    return [int(name) for name in os.listdir("/proc/self/task")]


def _total_ram_gb() -> float:
    """The memory this node may have, in GiB: its container's limit where
    one is set, else the machine's (a container capped at 4 GiB on a 16 GiB
    host is a 4 GiB node)."""
    from desktop.machine_tier import memory_limit_kib
    kib = memory_limit_kib()
    if kib is None:
        logger.warning("RAM detection failed — assuming 16 GB")
        return 16.0
    return kib * 1024 / _GIB


def models_switch() -> bool:
    """The owner's switch "AI models on this machine": on while never set."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": MODELS_SETTING})
    return row is None or row["value"] is not False


# Why the installed torch did not load in this process (its import, or its
# CUDA context): None where it did. Logged at the profile's resolve, and
# said by a launcher's attach (ml_stack._take)
not_loaded: Optional[str] = None


def _detect_hardware() -> tuple:
    """(device, accelerator name, total accel memory GiB, total RAM GiB,
    cores, models: on | off | absent)."""
    global not_loaded
    from desktop.machine_tier import usable_cores
    ram_gb = _total_ram_gb()
    cores = usable_cores()
    # The switch before the import: an off node never loads torch
    if importlib.util.find_spec("torch") is None:
        return "cpu", None, ram_gb, ram_gb, cores, "absent"
    if not models_switch():
        return "cpu", None, ram_gb, ram_gb, cores, "off"
    import ml_stack
    left = ml_stack.foreign() if ml_stack.applies() else {}
    if left:
        # A launcher's stack beside what an old copy left in site-packages:
        # none of this release's stacks, never run (ml_stack.foreign)
        not_loaded = ("an old copy of the AI models is still installed ("
                      + ", ".join(f"{n} {v}" for n, v in sorted(left.items())) + ")")
        logger.warning("The model stack is not loaded: %s; they run from the next start, once it "
                       "is removed", not_loaded)
        return "cpu", None, ram_gb, ram_gb, cores, "absent"
    try:
        import torch
        from device import get_device
        device = get_device()
        if device == "cuda":
            _free, total = torch.cuda.mem_get_info()
    except Exception as e:
        # An install whose torch does not import, or whose GPU gives it no
        # context (another program's memory, a driver fault) — every ML
        # feature is unavailable anyway: the node runs as one without them
        not_loaded = f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:300]
        logger.warning("PyTorch is installed and did not load: no model runs in this process (%s)",
                       not_loaded)
        return "cpu", None, ram_gb, ram_gb, cores, "absent"
    not_loaded = None
    if device == "cuda":
        return device, torch.cuda.get_device_name(0), total / _GIB, ram_gb, cores, "on"
    # MPS unified memory == system RAM; CPU works out of RAM anyway.
    name = "Apple Silicon (Metal)" if device == "mps" else None
    return device, name, ram_gb, ram_gb, cores, "on"


def _auto_tier(device: str, accel_gb: float, ram_gb: float) -> str:
    """The one rule, shared with the launcher's wizard and the console setup."""
    from desktop.machine_tier import auto_tier
    return auto_tier(device, accel_gb, ram_gb)


def _configured_profile() -> tuple:
    """(profile-or-'auto', source): SAUTIUM_PROFILE env or auto-detect."""
    env = os.environ.get("SAUTIUM_PROFILE", "").strip().lower()
    if env in PROFILES or env == "auto":
        return env, "env"
    return "auto", "auto"


_decided_again: Optional[HardwareProfile] = None


@functools.lru_cache(maxsize=1)
def resolve() -> HardwareProfile:
    """Process-lifetime profile. First call logs the decision."""
    return _decided_again or _decide()


def resolve_again() -> HardwareProfile:
    """The profile decided anew by a launcher's attach of the models
    (ml_stack.attach): on the attach's thread, the one before it answering
    until it is there — a reader never decides one itself, on the event
    loop least of all (the owner's switch is a row, torch's first context a
    second and more)."""
    global _decided_again
    _decided_again = _decide()
    resolve.cache_clear()
    return resolve()


def _decide() -> HardwareProfile:
    device, accel_name, accel_gb, ram_gb, cores, models = _detect_hardware()
    configured, source = _configured_profile()
    if configured == "auto":
        name = _auto_tier(device, accel_gb, ram_gb)
        source = "auto" if source != "env" else "env"
    else:
        name = configured
    profile = HardwareProfile(
        name=name, source=source, device=device, accel_name=accel_name,
        accel_memory_gb=accel_gb, ram_gb=ram_gb, cores=cores,
        models=models,
    )
    logger.info(
        "Hardware profile: %s (%s; %s %.1fGiB accel, %.1fGiB RAM, %d cores, "
        "models=%s) — prewarm=%s local_analysis=%s",
        profile.name, profile.source, profile.device, profile.accel_memory_gb,
        profile.ram_gb, profile.cores, models,
        ",".join(profile.prewarm_keys) or "none",
        profile.local_analysis,
    )
    return profile
