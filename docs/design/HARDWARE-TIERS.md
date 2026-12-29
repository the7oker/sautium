# Hardware Tiers & Graceful Degradation

**Status:** analysis complete (2026-07-10); **profile mechanism SHIPPED same day**
(P0 + P1 + parts of P2 — see §6 for per-item status). Sections 1–3 describe the
PRE-fix state as found by the audit; where a finding is now fixed, §6 says so.
Verified live on the reference rig: profile auto-resolves to `full`
(cuda 17.2 GB / 16.6 GB RAM / 32 cores), BGE-M3 loads bf16 (−1.1 GB weights,
whole-GPU −0.7 GB observed), PaSST-net bf16 scores match the fp32 baseline to
±0.001 on a reference track, `SAUTIUM_PROFILE=lite` resolves prewarm=none /
analysis-off (lite runs the sonic pass since 2026-11-11, §6.8a) / trickle (retired 2026-12-01, §2.7) / io=4, Discovery semantic search returns sane results
end-to-end, `/api/settings/hardware` serves the UI block.
**Method:** full code audit (4 parallel deep-dives: ML paths, background processes,
DB footprint, launcher/install) + live measurements on the reference rig
(i9-14900HX, RTX 4090 Laptop 16GB, 32GB RAM → WSL2 envelope 15.5GB; library
~41k files / 37k analyzed tracks).

The project was built and optimized on high-end hardware only. This doc maps
where the resources actually go, which degradation mechanisms already exist,
what is broken for weak hardware today, and proposes a hardware-profile layer
plus user-facing minimum/recommended configurations.

---

## 1. Measured resource map (reference rig, 2026-07-10)

### Disk
| Item | Size | Notes |
|---|---|---|
| Docker image `djai-backend` | **24 GB** | CUDA + torch stack; distribution barrier by itself |
| HF model cache (`data/cache`) | **11.3 GB** | NLLB 4.7 + BGE-M3 4.3 + CLAP 1.2 + AST 0.33 + PaSST(torch hub) 0.33 + 2×MiniLM 0.55 — as measured; the translator has since become MADLAD-400 in a CTranslate2 int8 build (~3 GB, §6.17), so the cache is smaller today |
| Database total | **32 GB** | for ~37k analyzed tracks |
| — of which `mb_*` dump | ~19 GB | **optional layer** (API fallback / P2P slices) |
| — `lb_*` statistics | 0.85 GB (measured 2026-09-20: 4.9 M recordings + 0.67 M artists) | **optional layer** (ListenBrainz statistics / P2P slices per artist; a ~0.2 GB archive of ready tables since 2026-12-27, ~25 GB + 5 GB of staging before) |
| — `embedding_segments` | 3.36 GB | 451,693 rows; HNSW index alone 1.18 GB |
| — phantom surface | ~2.5 GB | `tracks` = **3.0M rows** (879 MB) + `album_tracks` 1.13 GB + `albums` 274k rows — phantom minting, not owned files |
| — text stack | ~1.9 GB | text/lyrics/bio embeddings + HNSW |
| Fresh-node download (native launcher) | ~10–11 GB | models 8–9 GB from HF + portable PG ~200 MB + media tools ~100 MB + venv |

### RAM / VRAM (runtime)
| Item | Measured/estimated | Notes |
|---|---|---|
| Backend idle RSS | 709 MB | models live on GPU; on CPU-only they'd sit in RAM instead |
| Postgres RSS | 1.32 GB | stock config (`shared_buffers=128MB` — untuned everywhere) |
| VRAM resident after prewarm | ~~4.3 GB~~ → 2.68 GB (2026-07-11) → **1.44 GB measured** (2026-07-21, §6.17) | CLAP bf16 0.31 + BGE-M3 **bf16 1.14**; allocated == reserved (zero parked cache). The translator left the GPU entirely (MADLAD on CTranslate2 int8, CPU). History: the 2.68 GB figure included NLLB bf16 1.2, and before the bf16 switch BGE-M3 ran fp32 (2.27 GB) |
| VRAM during analysis | +0.5–2 GB + batch audio | AST+PaSST lazy-load; adaptive budget `device.py` |
| Whole stack envelope | fits in **15.5 GB** WSL2 VM | i.e. real floor is ~16 GB host for the full profile, not 32 |
| Model cold-load from NTFS | BGE-M3 **2m15s–5m10s** (logged) | startup latency driver; worse on HDD |

### Key model facts
- 5 singletons (`model_cache.py`), **never unloaded**; `InstrumentEnsembleTagger.unload()` exists with zero callers (`ensemble_instruments.py`).
- 4 models pre-warmed unconditionally at every boot (`main.py`), no toggle.
- dtype tiers (`device.py`): CUDA Ampere+ → bf16, Turing → fp16, MPS → bf16, CPU → fp32.
- **dtype variance is an accepted property, not corruption.** Vectors were
  never bit-deterministic across the network — the tier policy itself gives
  different nodes different dtypes, and GPU inference isn't bit-stable even
  at a fixed dtype. Measured on the reference node (2026-07-10) after the
  BGE-M3 bf16 switch: cos(fp32, bf16) for identical texts mean ≈ 1.000 /
  min 0.998, and top-20 ranking overlap of a bf16 query against the stored
  fp32 corpus = 19–20/20 — i.e. the drift sits 2–3 orders of magnitude
  below inter-candidate ranking gaps. Consequences: (a) NO re-embedding
  after dtype changes — a mixed-precision corpus is fine, and the stored
  fp32 vectors are strictly higher-precision than a bf16 re-run would be;
  (b) any P2P verify-by-recompute (P2P-SYNC-INTEGRITY: "recompute is the
  detector") must compare with a tolerance, never byte-equality.
- **fp32 holes on the bf16 tiers:** BGE-M3 (`text_embedder.py`) and PaSST
  (`ensemble_instruments.py`) call `.half()` only on the fp16 tier, so on
  Ampere/MPS they run fp32 → ~+1.5 GB VRAM vs what the tiering intends.
  Ironic consequence: a 6 GB Turing card holds the resident set (~2.5 GB, all fp16)
  while a 4 GB Ampere card OOMs on prewarm (~4.3 GB).

---

## 2. Cost drivers by subsystem

### 2.1 One-time/incremental: audio analysis (the big one)
Per track: ffmpeg full decode to 48kHz mono f32 (**11.5 MB/min RAM**), CLAP over
K segment windows (balanced K = 12/16/24 by duration), librosa amplitude pass
(whole track, CPU), AST+PaSST windowed instruments (10s window / 30s stride,
batch 12). CLAP's zero-shot values left the analysis on 2026-11-10: the
database derives them from the segments. Already well-guarded on VRAM: adaptive duration budget
(`device.py`, env `SAUTIUM_ACCEL_MEMORY_GB`, `SAUTIUM_AUDIO_BUDGET_MIN`),
OOM catch-and-skip, NaN guard, per-batch `empty_cache`.

**Not guarded on CPU:** hardcoded 16-worker I/O pool (`embeddings.py`,
comment says "for i9-14900HX"), the features pass's batch of 16 hardcoded (`audio_analysis.py`),
and **no `torch.set_num_threads` anywhere** — torch grabs all cores. On a 4-core
laptop this oversubscribes badly.

Throughput reality (order-of-magnitude, needs a bench command to confirm):
full pipeline on a 30k library ≈ hours–a day on a 4090-class GPU; ~2–4× that on
a 3060-class; ~5–10× on Apple Silicon; **30–100× on CPU (weeks — impractical
beyond ~2–3k tracks)**. Feasibility of local analysis is a function of
`library_size × GPU class`.

### 2.2 Steady-state background load
| Loop | Interval | Toggle today |
|---|---|---|
| HQPlayer status poller (`playback/hqp_backend.py`, `_poll_loop`) | **1 s** while HQPlayer is the active output | owned by the active backend (§6.12); at the time of the audit it ran always, even with no HQPlayer configured |
| DHT alert pump (`desktop/p2p/dht_service.py`, one per runtime) | **0.5 s** | via `p2p_enabled` only |
| DHT re-announce (∝ enriched artists) | 15 min | announce_limit setting |
| Background enrichment (network-only) | 30 min interval; a network backlog drains pass-to-pass (DB-only steps stay on the timer); wakes on the playback falling edge and the canon trigger — no sync coupling since 2026-09-22 (the Last.fm layer is node-local); 1s cancel ticks | `enrichment.background_enabled` (default **on**) |
| P2P auto-sync (launcher) | first source after start (LAN beacon / DHT ready, ≤60 s), after a scan that added files, when a LAN peer appears, then every `sync.auto_interval_min` (30 min) | interval setting — no manual button since 2026-09-05 |
| Launcher stats poll / health watchdog / friend resolve | 60 s / 10 s / 15 s | none |
| Model prewarm at boot | every boot | profile-driven (§6.6); none at the time of the audit |
| 2 idle psycopg2 LISTEN connections (launcher chat+sync) | permanent | — |

Frontend is clean — SSE-driven, zero `setInterval` polling.

### 2.3 Database
- Stock PG defaults everywhere; the only tuning in the repo is `shm_size: 1gb`
  in the main compose. **`docker-compose.wsl.yml` / `docker-compose.mac.yml`
  lack `shm_size` and use the abandoned `ankane/pgvector:latest` image** — the
  18 GB MB dump load can OOM there (parallel index builds hit /dev/shm).
- All 6 HNSW indexes are `m=16, ef_construction=64` (memory-friendly). Filtered
  KNN overscans with `ef_search` 500–1000 + `iterative_scan=relaxed_order` via
  `db_pool.db_query_with_ef_search`.
- `embedding_segments` ≈ **52 KB/track incl. HNSW** — the dominant local cost.
  Was not synced when this audit ran — **fixed since**: segments travel with
  their seals and are verified on import (the P2P sync refactor,
  P2P-SYNC-INTEGRITY; segments are the signed entities, so syncing them also
  transports the signatures).
- Optional layers degrade cleanly when empty: `mb_*` (API fallback +
  `mb_slice_client`), phantoms, text-embedding stack.

### 2.4 P2P as the weak-node escape hatch (verified)
A weak node **can** import from peers: `embedding_segments` with their seals
(the node derives the track-level mean itself), `audio_features`,
`track_instruments` (a record of their own since 2026-11-10),
`analysis_sources` (marked `imported=true`). Local first-hand analysis always outranks
peer copies; a sealed imported record gives way only to a sealed one of a
newer methodology, no newer than the release computes. Last.fm rows are NOT among them — that layer is node-local since
2026-09-19 and every node fetches its own by name. State of the world for an
import-only node:
- HNSW similarity, radio, home shelves, Discovery mean-vector channels: **work**.
- Segment-MAX Discovery channel: **works on imported data** — segments arrive
  sealed and are verified on import.
- Sizing note: importing segments costs ~52 KB/track (≈1.5–2 GB per 30k
  imported tracks) plus an HNSW build on the receiving node — with stock
  `maintenance_work_mem=64MB` that build is slow on weak CPUs.

### 2.5 Search-time compute
Per text query: encode on whichever of CLAP-text/BGE/the translator is
**already warm** —
cold models are skipped gracefully (block shows `loading`) and `kick_load`ed in
background (`discovery_engine.py`). Similar-tracks/radio = pure pgvector,
zero inference. This means search degrades *already*; the missing piece is only
a policy for what to warm per profile. On CPU, single-query encodes are 1–3 s —
acceptable.

### 2.6 Output expansion (built-in player, DLNA) — resource & architecture view

Outputs beyond HQPlayer — a built-in no-upsampling player, DLNA renderers and
browser playback — have all shipped since this audit (`backend/playback/`).
Resource-wise all of them are ~free (plain FLAC decode is a few % of one core;
DLNA is SSDP multicast + HTTP serving + SOAP; browser playback costs the backend
nothing) — **outputs are not a hardware-tier concern and profiles must not gate
them**. They matter for tiers in two other ways:

1. **They complete the lite tier as a product.** Until 2026-07-10 playback
   required HQPlayer — a heavy, paid, enthusiast component. Without it Sautium
   was a library/discovery app with no sound. The built-in player is effectively
   a *prerequisite* for the lite tier, not an optimization.
2. **They multiply stream-enrichment contribution** (§2.7): until then only
   HQPlayer owners could stream phantoms at all, because HQP was the only
   consumer of the streaming proxy. The enrichment hook fires on the proxy's
   *fetch* loop (`proxy.track_ready_hooks`), not on the output — so built-in player,
   DLNA renderers and browser playback all trigger the same enrichment with
   zero extra wiring. Mass-audience outputs = mass-audience network contribution.

Architecture sketch — an output-backend abstraction:
- `PlayerBackend` interface: transport commands, `capabilities()`, and a status
  event stream. The consolidated play tracker (source-agnostic on `track_id`)
  subscribes to the *active* backend's status stream — one tracking point, as
  today, just moved above the abstraction.
- **Status acquisition is owned by the active backend**; no active output = no
  status loop at all. Per backend: HQPlayer = 1 s poll (boundary adapter — the
  control protocol cannot push; documented exception to the no-polling rule);
  built-in player = fully event-driven (we own the engine); DLNA = GENA event
  subscription for state changes + `GetPositionInfo` poll only *while playing*
  (RelTime is not evented — another boundary-forced poll).
- What the refactor cost (all shipped 2026-07-10/11): (a) **queue ownership**
  — HQP owned its playlist; local/DLNA outputs needed a Sautium-canonical
  queue with an HQP adapter mirroring into HQPlayer; (b) **browser playback
  auth** — `<audio>` elements can't set HMAC headers (the `auth.js` fetch
  monkey-patch doesn't cover them), so media URLs carry signed query params
  (`backend/media_urls.py`, Security Posture rule 3); (c) DLNA renderer quirks
  (FLAC support, DLNA.ORG content-features headers) — a capability probe.

**This node's tier is not the HQPlayer host's headroom** (2026-10-02). The
profile above decides what Sautium computes on the machine it runs on. What
HQPlayer can run is a property of the machine HQPlayer runs on — often
another one (a Pi 5 running HQPlayer OS, a second PC), and even when it is
this one, HQPlayer's filters and modulators load it in their own way (filters
can offload to CUDA, modulators never do). That headroom is never inferred
from the profile or from a spec sheet: it is measured from HQPlayer's own
`process_speed`, per HQPlayer endpoint and build — samples while the owner
listens, a benchmark for the settings never listened through
(`docs/HQPLAYER_INTEGRATION.md` § "DSP load") — and shown in the HQPlayer
screen's pickers. The one place the two meet: on a machine that runs both,
Sautium's own GPU and CPU work competes with HQPlayer's, so a benchmark run
counts as playback (the model steps yield, backups wait), a manual
analysis and a benchmark of this machine's HQPlayer refuse each other, and a
benchmark does not start while the node still loads its models (the startup
pre-warm included: a run started a minute after a restart measured its
first point — the owner's own, the drift reference — under the translation
model's CPU load, 2026-10-03).

### 2.7 Stream enrichment is network contribution — do not shed it first

When a node streams a phantom track, the post-buffer enrichment (CLAP + librosa
+ AST/PaSST on the streamed bytes, tier-3 signed, `provider_id` = the provider's manifest id)
is how the network gains analysis for tracks **nobody owns**. Unlike library
analysis — which a weak node can import from any peer who owns the same files —
streamed-phantom analysis is produced exactly when someone cares enough to play
the track, and it feeds every peer's phantom discovery. Disabling it on weak
nodes (the original lite proposal) would cut the mass audience out of the
contribution loop precisely as outputs expand (§2.6).

The reconciliation is that stream enrichment has a **natural real-time budget**:
it only has to beat 1× listening pace (one track per track-length), not bulk
throughput. Estimated CPU cost of the full per-track pipeline (CLAP K-windows +
zero-shot + AST/PaSST windows + librosa) on a mid 4-core is ~0.5–3 min per
~4-min track — around real time; `sautium bench` should confirm. Hence
**trickle mode** for CPU-only nodes instead of "off":
- keep the existing single-worker `PreviewEnricher`, add a bounded queue with
  drop-on-backlog (idempotency guarantees a dropped track gets another chance
  on its next stream);
- lazy-load the audio models on first stream, **idle-unload after** (finally a
  real caller for `unload()`); on an 8 GB node the ~2–2.5 GB fp32 model set is
  the peak consumer, so it must be transient;
- keep the full pipeline per track (no partial features rows — they'd complicate
  `analysis_version` semantics and signing). Since 2026-11-11 the instruments
  are a record of their own and the tagger runs on a stream only while the
  instruments switch is on (`enrichment.instruments`, §6.8a): a stream of a
  track whose sonic records are held runs the tagger alone;
- user-facing off-switch stays (`streaming_preview_analyze`), plus an optional
  "pause on battery" nicety for laptops.

Since 2026-12-01 (MODELS-RUN-1) the bounded queue is retired on every profile:
a stream's bytes wait for their analysis in the spool on disk (2 GiB, beside
the transcode cache), the worker waits while HQPlayer plays on this machine,
and a stream past the spool's bound is the one not analysed — the queue's
bound was there for bytes held in RAM.

---

## 3. Broken paths that block weak hardware today (fix regardless of profiles)

1. **CPU install path is dead from version drift:** `requirements-torch-cpu.txt`
   pins torch 2.1.2 / transformers 4.37.2 while the backend needs torch 2.12 /
   transformers 4.57.6 / sentence-transformers 5.5.1 / hear21passt≥0.0.26.
2. **Media tools bootstrap had no retry:** ffmpeg/fpcalc installed only inside
   the first-run wizard (`wizard.py`). As of 2026-12-20 every launcher
   start installs a missing one (`service_manager.py` →
   `db_init.ensure_media_tools`); Linux never auto-installs them
   (`db_init.py`).
3. **WSL/Mac compose regressions:** no `shm_size`, abandoned pgvector image (§2.3).
4. **4 GB Ampere GPUs OOM on prewarm** due to the BGE-M3 fp32 hole (§1).
5. UPnP maps once with a 1 h lease and no renewal loop (`upnp_service.py`,
   `p2p_manager.py`) — reachability lapses; found during audit, not a
   resource item.
6. Dead config: `audio_analysis_batch_size=8` (`config.py`) unreferenced;
   real value 16 hardcoded.

---

## 4. Proposal: hardware profile layer

Selection is **automatic** (Valerii, 2026-07-10: no manual picker — detection
must be good enough on its own; `SAUTIUM_PROFILE` env stays as the diagnostics
override). Auto-detection via `mem_get_info`/psutil at backend startup:
- NVIDIA ≥8 GB (7.5 GiB measured) or Apple Silicon ≥24 GB unified (23 GiB)
  → **full**
- NVIDIA ≥6 GB (5.5 GiB) or Apple Silicon ≥16 GB (15 GiB) → **standard**
- a machine with less than 12 GB of system RAM drops one tier
- else → **lite** — a smaller GPU, and every CPU-only machine, whatever its RAM. (`standard`
  there would switch the instrument tagger on by default, which costs ~19 s
  per minute of audio on a Pi 5 — about five days for 5 000 tracks. This doc
  used to promise `standard` to ≥16 GB CPU-only boxes; the code never did,
  and since the phantom layer left the tier matrix — see §6.14 — `lite`
  costs no data, so the code's rule stands.)

A small resolver (`hardware_profile.py`) expands the profile into effective
flags consumed at the existing seams (most gates already exist — this is mostly
wiring, not new machinery):

| Feature | full | standard | lite |
|---|---|---|---|
| Prewarm at boot (while the models are kept) | all 4 | CLAP + BGE; the translator lazy on the first non-ASCII Sound query | none — everything lazy |
| "Models in memory" (`compute.models_kept`, since 2026-11-28) — the default | kept | kept | **loaded when needed**: held by the work that uses a model, given back at its end (MODELS-ON-DEMAND-1) |
| Local audio analysis — the sonic pass (CLAP+librosa) | on | on, smaller budgets | **on** (since 2026-11-11; ~10 s a 4.5-min track on a Pi 5) |
| Instruments — the instrument pass (AST+PaSST) | the owner's switch, **on** by default | the owner's switch, **on** by default; `unload()` after each run | the owner's switch, **off** by default (since 2026-11-11; it was off with no switch) |
| `embedding_segments` (local computation) | balanced K | balanced K | balanced K (the sonic pass); a gap a peer holds arrives by P2P import too (§2.4) |
| Stream enrichment (`streaming_preview_analyze`) | on (GPU) | on (GPU, or the CPU) | **on** (§2.7) — off only by user switch or below floor; the tagger runs on a stream only while the instruments switch is on; on every profile a stream waits in the spool until the music here stops (since 2026-12-01) |
| Phantom layer (similars / missing albums) | **owner's switch, on in all profiles** — `discovery.phantom_layer` (off = nothing new minted, existing rows stay); removal only by the explicit Settings action, never by tier | | |
| Background enrichment | on | on | on — since 2026-09-05 the manual button is analysis-only, so the loop is the sole network path on every profile |
| Player status loop | owned by the active output backend (§2.6) — no configured output, no loop | | |
| torch threads (CPU and MPS; on CUDA torch's default on every tier) / I/O pool | max(2,cores−2) / max(2,min(16,cores)) | max(2,cores−2) / max(2,min(8,cores)) | max(1,cores/2) — the background's share since 2026-12-07 (§ 7) / max(2,min(4,cores)) |
| P2P sync + chat + DHT | **on in all profiles** — sync is the lite node's lifeline | | |

The MB dump is **not** in the matrix: it is already an independent opt-in today
(manual load; `musicbrainz.auto_update` default off) and slices arrive via P2P
on every profile. Profiles must not gate what is already optional — the tier
descriptions only note its +26 GB disk / shm requirement, which makes it
realistic on full-tier machines.

Search UX per profile: full/standard = as today; lite = SQL/filter blocks
instant, semantic blocks show `loading` on first use while the encoder
cold-loads (CPU, one-off); the segment-MAX block runs on imported segments.

## 5. User-facing configurations

**Smallest ("Nano", since 2026-11-19):** the lite tier with no model running
— the owner's switch "AI models on this machine" off (More › This machine
› AI models since 2026-12-08; `compute.models`, applied at a restart), or an image built
without the model stack (`backend/Dockerfile.mac`, `MODELS=0`). A node the
console setup (`./sautium`) makes is born so on a machine with under 8 GB of
memory, or whose Docker data sits on a microSD card or a USB stick (since
2026-11-22: the medium is read, an SSD in a USB case is no card) or has under 25 GB free
(`desktop/machine_tier.py`), with Discover new off and relaying
for nobody; each is a switch afterwards. Since 2026-11-22 it passes on what
it holds, like every node (a node born Nano before that keeps the off its
birth wrote, the owner's switch in More › Network). It analyses nothing and embeds no
query: sound features and artist recognition arrive from other nodes, and
Sound, Bio and Lyrics search are not offered. The offline databases are no
part of it (since 2026-12-22, B-556): whether a machine is offered them
follows its memory and the medium under its database
(`dump_common.obstacle`), so a strong machine with its models off is, and a
4 GB board or one on a memory card is not. Its identity comes from a
verified email, never a mined proof. Measured at rest on a 16 GB Raspberry
Pi 5: 445 MiB (the backend 255, PostgreSQL 190). Smaller boards are not
measured yet. The seed's import, which runs at the start after the owner
switches Discover new on, was killed for memory in a 1 GB board's
container budget (460 MiB for the backend and PostgreSQL, no swap; SITE-PI-1,
2026-12-07). Since 2026-12-08 (SEED-MEM-1) it reads the bundle a chunk at a
time and completes there (the backend's anonymous memory at most 190 MiB
during it, against 347 before), and an import cut off is never run again by
a start under the same release (`docs/RELEASING.md` § "The seed bundle"). Since 2026-11-30 a node's image is the one its release names
by digest, pulled (`desktop/release_images.json`); building it on the
machine — its Python compiled there, about 1 GB at its peak (1.6–1.75 GB
until 2026-11-30, when the link was partitioned) — is what a machine does where
the release names no image for its
install or no registry serves it. A machine with under 2.5 GB of memory
cannot build (`machine_tier.image_build_refusal`), so there the console
setup and the host agent's update refuse instead, only there, and say which
of the two it was (the setup before any root step where the release names
no image for the install; after them where no registry answered).

**Minimum ("Lite" — listener node):** x86-64 w/ AVX2, 4 cores / any Apple
Silicon / a 64-bit Arm Linux board such as a Raspberry Pi 5 (Docker,
`docker-compose.pi.yml`, since 2026-11-09); **8 GB RAM** (the floor of 2026-07; Nano since 2026-11-19); **25 GB free SSD** (HDD unsupported — model cold-loads
take minutes even on NTFS SSD); no GPU; broadband (first run downloads ~6–8 GB).
Works: library, player/HQPlayer, metadata enrichment, P2P sync/chat, text +
semantic search (first semantic query warms the encoder for 1–3 min), similarity
/radio over its own or imported embeddings; the sonic pass over the library
(since 2026-11-11: CLAP segments and librosa features, about a day per 5 000
tracks on a Pi 5); stream enrichment on the CPU, from the spool (§2.7 — the
node still contributes phantom analysis to the network); phantom discovery
(the layer is the owner's switch, `discovery.phantom_layer`, sized by what they
listen to — never by tier). Off by default, the owner's to switch on:
recognising instruments (Settings › Library › "Recognise instruments",
`enrichment.instruments`, with this machine's estimate beside it — about five
days per 5 000 tracks on a Pi 5); off, the instruments arrive from peers.
MB dump technically possible but infeasible at this disk
size (+26 GB) — slices via P2P cover canon needs.

**Recommended ("Standard"):** 6+ cores; **16 GB RAM**; 40 GB SSD; NVIDIA ≥6 GB
(Turing OK — fp16 tier) or Apple Silicon 16 GB. Everything works; analyzing a
large library is an overnight-scale job; instruments optional.

**Full ("Curator"):** 8+ cores; **32 GB RAM** (Mac: 24 GB+ unified); NVIDIA
≥8 GB Ampere+ / M-Pro-class; NVMe with 100 GB+ free (image/venv + models 11 GB
+ DB ~13 GB per 40k tracks + optional 26 GB MB dump). Analysis of a 30k library
in hours–a day; serves MB slices and analysis to peers.

Unsupported: <8 GB RAM (the floor of 2026-07; Nano since 2026-11-19; a
launcher with its AI models off since 2026-12-22, § 7), HDD, 32-bit.

Post-bf16 note (2026-07-11): 4 GB NVIDIA cards are now a fully functional
**lite** (the whole resident model set is 2.68 GB, so warm semantic search
and trickle stream-enrichment fit) — they are no longer "unsupported". The
standard-tier VRAM floor stays at ≥5.5 GB until `sautium bench` data on such
hardware says otherwise: the audio-batch memory model (`device.py`
`fixed=4.0`, marked provisional) is uncalibrated on small cards. Since
2026-11-11 such a card, and an 8 GB Apple Silicon Mac (MPS), runs the sonic
pass in bulk (§6 8a). It does so within what lite nodes already ran for
streams: CLAP encodes one track's windows at a time (12, 16 or 24 of them
— the same forward a stream's analysis makes), and the decoded batch is the
budget's floor (5 minutes of audio) wherever that model leaves less room
than its fixed part, which on these devices it always does; a forward the
device refuses fails its track alone. Measured on neither yet: a 4 GB card
and an 8 GB Mac are owed a sonic pass under a watch of their memory (on the
Mac, the Metal side as well — MPS keeps a graph per shape).

What one track holds grows with its length, on every device, and so does
not fit every machine (measured on x86, 2026-11-11, per minute of audio):
the 48 kHz decode 11.0 MiB — read into one array since 2026-11-11, where it
was held twice (bytes and a copy, ~22) — and its 22 050 Hz resample with
the resampler's transient 10.1 MiB; the amplitude block a constant ~50 MiB
whatever the length, computed chunk by chunk since 2026-11-11 (the same
per-frame values bit for bit, on synthetic signals and the 90 files of the
lab library) where its whole-signal frame arrays took ~63 MiB a minute — a
20-minute track then needed ~2 GiB on its own. The instrument pass holds the
decode and the tagger's two resamples, 18.3 MiB more. Beside what grows
with the length, a model's forward over one track's windows holds a
constant (measured on x86 the same day, fp32, 2 and 16 torch threads):
CLAP's peak above its loaded size 407-467 MiB for 12 windows and 542-619
for 24, the most a track has (470, 520 or 620 counted, by the track's
length); the tagger's 1 720-1 790 MiB for a full batch of its 12 windows
(1 800 counted) — on CUDA both sit in the card's memory. So a pass takes a
track only up to the longest this machine can hold now
(`analysis_pace.longest_track_seconds`): what is available (within a
container's limit, its page cache counted free, as the system's own
`MemAvailable` counts it) less 15 %, less the pass's own model, less
96 MiB and the forward, at 22 MiB a minute for the sonic pass and 30 for the
instruments. The bound is read when the queue is read and again as each
batch is planned, and after a wait for the music: a batch, decoded whole, is
no more audio together than the bound, and one that finds no room beside the
one at work is planned again once that one is done. The decode itself stops
past it; a track stopped there says less in its tags than it holds, and is
counted and said apart from those that wait.

**A pass sets aside its own model and nothing else** (since 2026-12-24,
BACKGROUND-1). CLAP is 0.8 GB on a CPU while it is not loaded (0.6 GB of
weights, 0.2 the process keeps after its first track), the tagger 1 GB, both
0.3 on CUDA; loaded, on Linux, 0.6 and 0.35 of them stay counted, for on a CPU
in fp32 the weights are pages of their file and the system calls them free. A
model that is loaded beside it is already gone from what is available. One
that is not — a search's text encoder, the translator — asks for its own room
before it loads: on Windows the commit below, on Linux
`model_cache.ask_room`, which refuses a load the system would end the process
for, and the search says that the model could not be loaded. Until then the
pass set 2.1 GB aside for the text encoder at all times, and 3 GB for the
translator on standard: a computer of 8 GB with 2-4.5 GB free analysed not
one song and called the run a success.

Measured 2026-12-24 with the real CLAP on made songs, 4 CPUs, the process's
peak over its start (what it holds itself, file pages aside); all songs were
analysed, and beside each pass a search by sound and by text loaded its
encoder anew and ran 9-18 times (73 in all: 1.4 s at the median, 11.5 the
first of a process):

| Memory allowed | Songs | Pass alone | Beside searches |
|---|---|---|---|
| 6 GB | 4 of 4 min | 1.04 GiB | 1.24 GiB |
| 6 GB | 3 of 12 min | 1.23 | 1.34 |
| 6 GB | 2 of 40 min | 1.70 | 1.63 |
| 4 GB | 4 of 4 min | 1.07 | 1.36 |
| 4 GB | 3 of 12 min | 1.18 | 1.57 |
| 4 GB | 2 of 40 min | 1.96 | 1.81 |

A track longer than that waits — never deleted, taken by the first run that
finds the memory; its analysis can come from the network meanwhile. The page
says so (Library › Enrichment, `analysis_pace.waiting`): how many tracks
wait, what they need (`needed_gb`) and what is free now; so do the run's
outcome and its log, and a run that left tracks for the memory and analysed
none is no success. The page's lines and the trail's mark go by one reading,
held until the machine's is 0.25 GB away from it (`analysis_pace
.said_memory_gb`): a page asks at every library event, and a line that stood
by its bound would come and go with each; the passes read the memory as it
is, and a run's end sets the reading. Nothing tells a program that memory came
free, and the node does not ask over and over. The run looks a second time
after its text half, so a moment's want of memory — a search's model beside the
pass — costs it no track; what is left then is said with its number, and the
next run is the owner's tap.

A stream is decoded whole at its native rate and channels before its resample
(`librosa.load`), so its own header bounds it (`analysis_pace.stream_fits`):
41 MiB a minute for 44.1 kHz/16-bit stereo and 77 for 96/24 in the model,
where a decode held 33-34 and 66.

On Windows a load, and each forward on a processor, first asks the system to
commit what it takes since 2026-12-22 (CRASH-BGE-1;
`model_cache.LOAD_COMMIT_MB`, `FORWARD_COMMIT_MB`): Windows counts a promise
of memory whether it is used or not and refuses past its limit with memory
free, and torch's allocator does not outlive a refusal. A forward refused so
goes as on a full device — the texts or the windows one at a time, then the
pass's end at that track —, a load refused ends the pass. The asking is given
back at once and reserves nothing.

Worked from that formula on a CPU, not measured on a Pi: a 10-minute track
needs 2.0 GB available for its sonic pass and 3.9 GB for its instruments with
nothing loaded, 1.7 and 3.1 with the pass's model loaded. With 3 GB available
and nothing loaded a machine holds a track of 43 min in its sonic pass and
none in its instrument pass (6 min with the tagger loaded); with 10 GB, about
5 h and 2 h 55 min; with 20 GB, 11 h and 7 h 25 min. On CUDA a 10-minute
track needs 0.8 and 0.9 GB of the computer's own memory.

## 6. Prioritized backlog

**P0 — unblock (SHIPPED 2026-07-10):**
1. ✅ Torch install pinned to the requirements.txt trio; dead
   `requirements-torch-{cpu,gpu}.txt` deleted; index cu124→cu126 (cu124
   stopped at torch 2.6 — fresh Windows installs were silently ending up on
   the CPU wheel); `service_manager` self-heals a CPU build on a CUDA
   machine (`torch.version.cuda` build check); installer command pinned.
2. ✅ `ensure_media_tools()` now runs on every backend start (idempotent-fast
   when present) — the wizard is no longer the only install path.
3. ✅ `docker-compose.wsl.yml`/`.mac.yml`: `shm_size: 1gb` +
   `pgvector/pgvector:pg18`.

**P1 — big wins (SHIPPED 2026-07-10):**
4. ✅ BGE-M3 + PaSST-net → bf16 on half tiers (`text_embedder.py`,
   `ensemble_instruments.py`; PaSST mel stays fp32 — no stft half kernels,
   and scores verified ±0.001 vs baseline). Also fixed en route: `psutil`
   added to backend requirements (image lacked it; resolver has a
   no-psutil fallback until the rebuild).
5. ✅ Hardware profile layer: `backend/hardware_profile.py` — fully automatic
   (auto-detect + `SAUTIUM_PROFILE` env override for diagnostics; the manual
   user_settings picker was built and then REMOVED same day per Valerii's
   call), `/api/settings/hardware` GET (read-only), Library-screen info block.
   (Since moved and widened — 2026-12-05: the block is on More › Profile ›
   Hardware profile, since 2026-12-08 on More › This machine, and the owner's two model switches write through
   `PUT /api/settings/hardware/models` and `/hardware/models/kept`.)
6. ✅ Prewarm list is profile-driven (full = all 4; standard leaves the
   translator lazy — since §6.17 it loads on the first non-ASCII Sound
   query, not on a Cyrillic trigger; lite warms nothing).
7. ✅ `torch.set_num_threads` on CPU device (MPS too since 2026-10-25, for the text
   encoder's CPU copy then — gone 2026-12-05, B-25) + I/O pool (was hardcoded 16) and analysis prefetch sized
   from profile × cores.
8. ✅ `release_instrument_tagger()` after bulk runs on standard/lite.
8a. ✅ Two passes on every profile, the instruments behind a switch
    (SHIPPED 2026-11-11). The run already decoded every track twice, one
    decode per stage; the stages are now split by what they make. The
    **sonic pass** (`embeddings.AudioEmbeddingGenerator.sonic_pass`: the
    fingerprint, the balanced grid, CLAP and librosa — segments v3 and
    features v4, the zero-shot scores following by trigger) runs on every
    profile with the ML stack, lite included (`HardwareProfile.local_analysis`
    = `ml_available`). The **instrument pass**
    (`audio_analysis.AudioAnalyzer.instrument_pass`: the AST+PaSST tagger —
    instruments v1) follows it while `enrichment.instruments` is on — a
    computed default: on for full and standard, off for lite
    (`instruments_by_default`). Every track's sonic pass goes before any
    track's instruments: the instrument pass gives way at its batch seams to
    files a scan added after the sonic pass read its queue. Both passes
    register before they compute and skip what the material group holds at a
    rank no lower. Each records its pace after every batch (`analysis_pace`:
    wall seconds per minute of audio, per device, core count and — since
    2026-12-08, delta 097 — the CPUs the background's model work runs on,
    so a weak supply's one CPU is a pace of its own), and the
    Library screen shows the instrument pass's pending audio at that pace
    beside the switch — before the first instrument batch, the sonic pace ×
    the tagger-to-sonic ratio: on a CPU by the tagger's torch threads,
    linear in their log between a Pi 5 with 2 (the tagger 18.9 s per minute
    against the sonic pass's ~2.2: 8.5) and a 32-core x86 CPU with 16
    (2.89 against 1.09: 2.66); × 0.3 on CUDA (a laptop RTX 4090: the tagger
    0.15–0.19 s per minute against the sonic pass's 0.5–0.8, mostly librosa
    and fpcalc on the CPU); a reference pace scaled by the cores on a CPU
    that ran no sonic batch; "measuring" on MPS, where no ratio was
    measured. The switch is read at every seam of the instrument pass. Off
    computes no instruments and removes none: the node still pulls, serves
    and carries those other nodes made.
9. ✅ `python cli.py bench` — tracks/hour + library ETA + slower-than-realtime
   warning. The number is not shown in the UI (as of 2026-11-18).
10. ✅ Trickle mode in `PreviewEnricher`: bounded backlog (1 running +
    1 queued, drop = retry on next stream) — retired 2026-12-01 for the
    spool's bound (MODELS-RUN-1); AST+PaSST released at the
    queue's drain while the models are kept (the 10-min idle timer retired
    2026-11-28 for the drain event); CLAP/BGE stay — shared with search.
11. ✅ Segment sync (P2P) — shipped with the sync refactor: segments ride the
    wire under their seals and are verified on import, so the full search
    surface works on an import-only node (§2.4 sizing note applies).

**P2 — polish:**
12. ✅ Per-output-backend abstraction (§2.6) SHIPPED 2026-07-10, and the
    backends that plug into it followed — DLNA, browser and local output
    are live (`backend/playback/`):
    `backend/playback/` — `PlayerBackend` (transport + capabilities() +
    status emit), `PlaybackManager` (activation lifecycle, SSE payload +
    `output` field, tracker feed above the abstraction), Sautium-canonical
    `CanonicalQueue` with a one-way HQP mirror (the stored queue — HQPlayer's
    own files among it since 2026-12-10 — is restored after a backend
    restart, HQPlayer's playlist adopted only where none was stored; a
    30-tick drift canary logs external
    HQPlayer edits, never reconciles — what plays is identified on every
    tick from the entry HQPlayer's status names, since 2026-10-04). HQPlayer
    = 1 s poll (documented boundary exception), gated on a configured
    endpoint as before.
13. ✅ Per-tier Postgres tuning (SHIPPED 2026-07-10): compose files run
    `postgres -c` with env-overridable defaults targeting the 16GB+ Docker
    host (`PG_SHARED_BUFFERS:-1GB`, `PG_EFFECTIVE_CACHE_SIZE:-6GB`,
    `PG_MAINTENANCE_WORK_MEM:-512MB`, `PG_WORK_MEM:-16MB`; weak hosts
    override via .env); embedded PG gets RAM-tiered values written by
    `db_init._pg_memory_tier()` (≥24GB / ≥15GB / stock below). The Linux
    arm64 file (`docker-compose.pi.yml`, 2026-11-09) defaults to 2GB / 8GB
    with NVMe costs (`random_page_cost=1.1`, `effective_io_concurrency=200`)
    and `checkpoint_timeout=15min`, for a 16 GB Pi 5. Since 2026-11-29 every
    file reads its `shm_size` from `.env` too (`PG_SHM_SIZE:-1gb`): the
    room a restore's index build takes in its own session
    (`machine_tier.restore_build`). `./sautium` and the host agent write the
    line by `machine_tier.pg_settings` (3 GB from 12 GiB up) on the Linux
    file's nodes; on the other three it is set by hand, and a restore on a
    machine of 12 GiB or more without it builds at the server's own
    settings (a smaller machine's build fits the 1 GB).
14. ❌ Phantom prune for lite (SHIPPED 2026-07-10, **REMOVED 2026-08-27**):
    a startup job pruned the phantom layer after a 3-consecutive-lite-boots
    streak (`hardware.lite_streak`). It measured the wrong thing — `lite`
    means "no CUDA", not "small disk": a 32-core / 16 GB laptop switched
    to iGPU-only mode would have lost 3.09M phantom tracks + 288k albums
    on its third start, and on a genuinely lite node the deletion is
    one-way (the re-mint needs the MB dump it cannot hold). Rule now
    (CLAUDE.md): **a hardware profile governs compute, never retention.**
    The layer is the owner's switch `discovery.phantom_layer` (default on,
    every tier; off = no minting, existing rows stay) and removal is the
    explicit, confirmed "Remove phantom layer" job in Settings › Library
    (`prune_phantom_layer` with progress said by Library wakes).
15. ✅ UPnP lease renewal (SHIPPED 2026-07-10): `renew_ports()` re-adds each
    mapping at 75% of the lease from a p2p_manager task; falls back to
    full re-discover on failure and pushes a changed external port into the
    DHT announce state. The lease was 1 h; since 2026-12-16 (NET-ADDR-1) it
    is 10 min, and the keeper also follows a move of the LAN address
    (P2P_NETWORK § the mapping follows the LAN address).
16. ✅ Dead `audio_analysis_batch_size` removed.
17. ✅ MADLAD translator off the GPU (SHIPPED 2026-07-21): CTranslate2 int8
    CPU (~3 GB RAM — on Windows with an Intel processor 9.6 GB of commit
    until 2026-12-26, PROGRESS § The translator's weights are not packed —, 0 VRAM — backend resident VRAM 1.44 GB measured, was
    ~7 GB with torch bf16 MADLAD); a fresh node downloads the prebuilt
    conversion at a pinned revision, and converting the BYO HF source
    locally (fp16 staging, tmp-dir + rename) is the fallback; the warm-up call at load pays the
    cold-mmap page-in (~60s on NTFS) inside the pre-warm thread. Per-query
    sound-scope gating shipped with it: `_clap_servable` = clap AND
    (ascii OR translate-ready), profile-vetoed kick-loads, `limited` UI
    flag distinct from `warming`. ASCII queries bypass MT on EVERY profile
    — verified 2026-07-21: int8 beam dropped "with saxophone" from a plain
    English phrase (guards irrelevant), so EN identity is guaranteed by
    construction instead of by model behavior. Verification protocol:
    uk/ru/fr/de/es/zh byte-identical to the bf16 reference; warm int8
    latency 0.3-0.5s/query (bf16 GPU was 0.3-0.45s). Follow-up RESOLVED
    same day without self-hosting: fresh nodes pull the prebuilt
    `Nextcloud-AI/madlad400-3b-mt-ct2-int8` (~3 GB, tokenizer bundled,
    Apache 2.0, revision-pinned; verified 6/6 byte-identical to our own
    conversion) with local conversion from the BYO source as the
    independence fallback. Mega.nz was evaluated and rejected as a
    bootstrap source (encrypted links need a Mega client, per-IP transfer
    quotas, not a CDN).

---

## 7. The owner's switches and background work (records)

The records behind CLAUDE.md's rules "A hardware profile governs compute,
never retention" and "Background work waits while HQPlayer plays on this
machine", and the night window of the dumps' updates — moved here from
CLAUDE.md on 2026-12-05.

### A hardware profile governs compute, never retention; the model switches; the start-up steps at the owner's yes

**A hardware profile governs compute, never retention.** `full/standard/
lite` decides what the node derives locally (analysis, pre-warm, thread
caps); it never decides what the node stores. The model axis is the
owner's switch since 2026-11-19 (`compute.models`, "AI models on this
machine": `hardware_profile.models` is `on`, `off` or `absent`, read once
a process before anything imports torch — but for a launcher's one move,
`absent` to `on` when its model stack lands (`ml_stack.attach`, since
2026-12-19, FIRST-RUN-1); lite with no model is "Nano") —
off, nothing stored is removed. A node with no model starts and stops
without the model stack: `device.py` imports torch only in the functions
that ask it, since its heavy-pass lane is every node's (2026-12-12, B-414:
0.3.9's `artist_kin` start reached torch through it and an m0 image did
not come up), held by `tests/test_nano_node.py`'s start of the lifespan
with the stack absent. How long a loaded model stays is the
owner's too since 2026-11-28 (`compute.models_kept`, "Models in memory",
MODELS-ON-DEMAND-1; no restart): kept — the profile's pre-warm and
whatever loads stays — or loaded when needed, held by each piece of work
that uses it (`model_cache.held`/`Hold`: a query, a page's search
session, the assistant's turns, a pass, a drain) and given back at the
last hold's end — an event, never an idle timer; the default kept on
full and standard, when needed on lite. Every load and give-back trims
the C library's heap (`model_cache.trim`). Rows the owner can see are
deleted only by an explicit, confirmed user action (Settings › Library ›
"Remove phantom layer", Rescan's question, the Away row — a copy whose
files a Rescan did not find is away, never gone, since 2026-11-09) — no
startup job, boot-streak counter or tier
heuristic may drop them. The phantom layer's growth is the owner's switch
(`discovery.phantom_layer`, default on). The lite phantom prune of
2026-07-10 broke this rule and was removed 2026-08-27. One start-up step
removes such rows, once a database, at the owner's own yes of 2026-11-24
for that named step: `db_migrate`'s `tracklist_leftovers_v1` completes
removals he had confirmed — the albums they left with no copy, no release
group and no imported row or slot (never one the seed picked), their
slots, and those slots' tracks nothing else refers to.
A second, `lastfm_bio_stubs_v1` (B-27), at his own yes of 2026-12-05 for
that named step, clears what was never a bio — Last.fm's link and
licence stored as one — and its embeddings, a row of no counts with them:
the node's own copy of Last.fm, asked again by the bio step.
A third, `left_cards_v1` (DISC-LEFT-1, B-727), at his yes of 2026-12-27
that Sautium takes such cards away by itself: an album with no release
group, no file on it and every song of it in the files of other albums goes
into the one that holds them, with its sessions, rating and descriptions.
All three, or it stays; the files, their analysis and the listens are as
they were. The same rule holds from then on wherever files change albums
(`canon.identity.fold_left_cards`).
A fourth, a background step at each pass, not a start-up one: "the Last.fm
layer's cap" (`lastfm_layer.keep_to_cap`, LASTFM-WORKER-2, at his yes on
the slice's numbers, which its merge is) removes the node's copy of Last.fm
that no one here engages with, whose page no one opened within 30 days and
whose answer is past the Worker's word on it, then holds what is left to
50 MB from the bottom of the node's rank; the values derived from it stay
(DATABASE_ARCHITECTURE § "The Last.fm layer"). Last.fm's 9.3 step
(`forget_all`) is written and run by a person alone.

### A launcher is Nano until its model stack lands (FIRST-RUN-1)

Since 2026-12-19 a launcher's first start installs only the core (stage 1:
PostgreSQL without pgAdmin, the backend's Python and its core packages from
the release's lock) and opens as Nano by absence (`models` = `absent`).
Stage 2 is the backend's (`backend/ml_stack.py`): the model stack, from the
same lock, into a folder of its own beside the runtime (NODE-RUNTIME § "A
launcher's packages"), then the live attach — torch imported in this
process (and on CUDA its context made: a refusal there is the check's,
said), the profile resolved again, the torch threads capped, the load meter
re-tiered, the models kept as the owner's switch says, streaming's
enrichers, the background loop and HQPlayer's machine facts told — with no
restart, and the profile's pre-warm after it, on a thread of its own that
the stage's stop ends between two models and the node's stop waits for
(held by `tests/test_nano_node.py`'s attach in a running lifespan, the
stack imported from its folder). An update whose lock moved the stack runs
the same road: a stack runs only on the core it was resolved with, so the
node starts Nano and takes the new one live (NODE-RUNTIME § "A launcher's
packages"). The pages hear
each phase on the Library stream (`models_stage`, the word the stage's
thread makes), This machine says it. Its rules (the owner's D6–D9 of
2026-12-19):
- **The owner's switch** (D9): with "AI models on this machine" off nothing
  downloads; turned on later, stage 2 runs and attaches, no restart. A
  stack this process can import (the switch off at its start) is taken at
  once; a folder that passed its check and was not taken yet (the switch
  turned off while the attach waited) is attached, not built again.
- **The disk first** (D6): it starts only with room for the wheels, what
  they unpack to, the tier's pre-warm models the Hugging Face cache (or a
  translator the node converted) does not hold yet and 2 GB; short, it says
  both numbers and waits for Try again or the next start. Since
  2026-12-22 (B-556) an offline database's download beside it counts what the
  stage has still to write as taken (`ml_stack.to_write`,
  `dump_common.disk_budget`), and the wizard ticks the catalogue beforehand only
  where the disk holds both: a CUDA node's stage writes about 13 GB, the
  catalogue asked 33 then, and each used to price the disk alone.
- **A CUDA build that does not run** (D7) — no CUDA under the driver, or a
  GPU that answers and cannot run it — is replaced by the processor's
  build, and This machine says which. A GPU out of memory or held by
  another program (HQPlayer's filters) is no refusal: the check fails, said,
  with Try again. A torch that imports and does not load in the running
  process (its CUDA context refused) is said with its reason, and Try again
  takes it — at a start too, where the node then runs without the models
  (`hardware_profile.not_loaded`) instead of stopping.
- **The music** (D8): the download runs while HQPlayer plays on this machine;
  each wheel's unpack, the ready check, the look at the wheels after a failed
  one (4.6 GB on CUDA), the attach and the pre-warm after it wait for a
  pause (`ml_stack._hold`: the music alone, never the quiet hours).
- **A download that met no network goes on by itself** (since 2026-12-29,
  POWER-CUT-1): at the word that the internet answers
  (`seed_import.internet_answers`, `ml_stack.network_answers`) the stage is
  tried once more, where it waited for Try again while the database went on.
  An event, never a timer; a refused file, a server's own no, a full disk, a
  failed check and the switch turned off are not tried again by it.
- **A failure no step names** (a file Windows holds, a full disk mid-merge)
  is said with its error and Try again, never left as "Installing…" — only
  while the switch asks for the models: turned off, a failure is no longer
  said, and the switch is back on the row.
- A Docker node is unchanged: its image holds the stack or not, and its
  switch still says "Sautium restarts".
- **What the node will have keeps its place** (since 2026-12-22,
  TILE-PENDING-1, B-556; until then the first minutes read as a Nano
  node's). "Will have" is judged once, by `ml_stack.coming()` (the hardware
  answer's `models_coming`): true from the start's first moment to the
  attach, and for a stack taken at the next start; false once the stage
  failed, with the owner's switch off, on a machine no stack exists for and
  in an image. What needs a model stands in its place, unavailable for now
  (backend/static/CLAUDE.md § "Unavailable for now keeps its place"); what
  only looked as if it did — the instruments' switch, "Re-analyze synced
  audio" — is there from the start; words true of a Nano node for good are
  not said. A stage that failed ends all of it. The offline databases are no
  part of it: their job imports none of the stack (`tests/test_nano_node.py`
  loads a catalogue whole without it).

A launcher set up on a machine with under 7 GiB of memory fitted (7.5 until 2026-12-27) is born
with its models off since 2026-12-22 (CRASH-BGE-1, the owner's word) — the
fitted memory, not what Windows may use of it: an 8 GB laptop whose graphics
keep a part reads 7.4 there, some 5.9 (`machine_tier.installed_memory_gib`).
The wizard reads it once, its first step says so, and
the node's first migration writes the owner's ordinary switch
(`compute.models`, the preset `models_off` beside the console setup's `nano`:
`machine_tier.launcher_preset`, `db_migrate.BIRTH_PRESETS`). Stage 2 then
downloads nothing until he turns it on in More › This machine. Discover new,
relaying and the rest stay as on any launcher, and a node installed before
keeps its models — one restored on its own machine from its own backup too,
whatever the wizard said before the backup was picked.

### Background work waits while HQPlayer plays on this machine

**Background work waits while HQPlayer plays on this machine** (since
2026-11-28, LISTEN-YIELD-1): one switch, `load_meter.listening`, set where
every status passes (`PlaybackManager._push_status`: HQPlayer here playing,
starting or building, or lent to a job — never another machine's HQPlayer,
the browser, DLNA or the built-in player) and, while the node's output is
elsewhere, by HQPlayer here's own pushed Status — playing for Roon,
HQPlayer Client or another node (since 2026-12-02, HQP-HERE-1: the link of
the driven HQPlayer on this machine keeps one read-only subscribed
connection, `hqp_here.follow`; a dial it lost is made again at an event or
after a pause growing to 5 min, never at once — B-231); the switch is the
OR of the two sources, and it is followed across processes
through `PLAYBACK_LOCK_KEY` + `NOTIFY sautium_listening`
(`backup.PlaybackSignal`, `load_meter.PlaybackLockFollower`). Every
self-initiated pass waits on it at an item boundary — `hold()` /
`hold_async()`, no timer, never inside a transaction or under a lock another
party needs (the canon before `algo_canon`) — and goes on at the stop; a new
background loop does the same. A pass that holds models lets its hold go
for the wait — in "loaded when needed" they are given back, a person's
analysis run's among them, and its next batch loads them again (since
2026-12-01, MODELS-RUN-1: no generator keeps a model of its own; the
module's cache is its one owner) —, and a stream's analysis and its
lyrics' embed wait too, each job at its start, the stream's bytes on disk
(below) — the lyrics' fetch from LRCLIB does not, the assistant reads them
while the stream plays (since 2026-12-01, PASSES-FIXES-1). A person's
analysis run waits for the music before it asks for its turn on the
accelerator, and its Stop ends a wait for that turn.
A dump job holds before it begins and, since
2026-11-30 (DUMP-NIGHT-1), between its items (a download's chunk — the
connection closed and resumed by Range —, a checksum's block, a table with
its indexes, a staging batch; `dump_common.Hold`): those past the first
COPY under its own load lock — its try-lock readers back off as for the
whole load, its blocking takers (a slice import, a slice rebuild) wait the
listen too — and the downloads before it is taken. What never
waits: playback, the queue, the tracker and scrobbles, the Web UI and the
assistant, a person's Scan, a backup a person starts (`backup create
--now`: the Web UI's and the launcher's button; the weekly task waits —
since 2026-12-01, B-214 — and gives its place to a person's that comes
while it waits: its part removed, the person's file its result, standing
for the week — B-244), an artist page's LB request, a shown artist's or
genre's Last.fm request (an opened page, Now Playing, the queue's next item
— since 2026-12-09, LASTFM-LAZY-1: what the person is looking
at is the Web UI's own), serving peers (a carry push included), chat and
Support, the DHT's key re-announce and the capability directory's listing
(`node_hints.Volunteer`: a request an hour at most, the node's presence as
the key re-announce is — since 2026-12-14, DOCKER-HINTS-1), This machine's count of the text
embeddings (`background_enrichment.recount`, a read of about 0.2 s for the
page, at the library's word that its owned set changed and a pass's or an
analysis run's end — since
2026-12-11, BG-ROWS-1).

### A CPU node's background work runs in its share and waits through the quiet hours

**The share** (since 2026-12-07, QUIET-PI-1, B-291): on a node whose models
run on the processor (`HardwareProfile.models_on_cpu`), on Linux, each
thread whose work no person waits on — the background loop, the analysis
run, the CLI's analysis, a stream's analysis, the similar artists' rounds
(the worker's and the CLI's, since 2026-12-09) — first moves itself into the
background's share (`hardware_profile.into_the_share`): the last half, at
least one, of the CPUs the node may use (`machine_tier.background_cpus`:
the affinity cut to the CFS quota), at nice 19. Linux copies both into
every thread and process that thread makes after it: torch's OpenMP team,
the Arm Compute Library's teams the arm64 torch's oneDNN sends fp32
matmuls to (they run at every CPU whatever torch's cap, and libgomp makes
their extra workers again for each — the Pi master's 340 % of 2026-12-06),
the sonic pass's decode pool, ffmpeg. numpy's and scipy's OpenBLAS pools,
made by the main thread at the backend's import (both libraries are loaded
by then), do one thread of work there (`threadpoolctl`); lite's torch team
is the share's size, and since 2026-12-08 (MORE-BUILD-1 § 0.13) every
profile's whose models run on the CPU where the share exists (Linux): from
QUIET-PI-1 (B-291) until then standard, curator and full kept a team of the
cores less two, wider than their share — on an 8-core x86 box a team of 6
on 4 CPUs, whose spinning workers cost the pass 19 % (7.0 against 5.65 s a
minute of audio) and a person's search during it 117 against 77 ms at the
median. The team is process-wide, so a person's search with nothing running
takes it too: 52 against 44 ms there. macOS and Windows, with no share,
keep the cores less two. A person's thread — a search's or the assistant's
query encode — keeps every CPU at nice 0. PostgreSQL's processes are not
reached: the quiet hours are their lever. Nice ranks the share against the
threads of its own control group — the container's, on a Docker node —;
against a process outside it (HQPlayer on the host) what leaves CPUs free
is the share's affinity, the other half kept whole.
Windows (a thread's priority and affinity are not copied into the threads
it makes) and macOS (no thread affinity) keep the torch cap and the quiet
hours: B-294.
Measured 2026-12-07 on an x86 lab node held to four CPUs (lite): the
analysis run's sonic pass 291 → 179 % of one CPU, every thread of it at
nice 19 on the share's two; beside four busy loops at normal priority in
the same container (HQPlayer's stand-in) the bio pass 125 → 31 %, and a person's bio search
during it 626 → 352 ms at the median; with the pass alone the search took
204–219 ms against 205–210 once the VM's idle CPUs were kept awake
(Hyper-V's wake of a halted vCPU made it 230–250 ms otherwise). The
arm64 torch under qemu on four CPUs, a forward loop on a thread of its
own: 399 → 209 % of one CPU, its churned teams in the share with it.

**A weak supply narrows the share to one CPU** (since 2026-12-08,
MORE-BUILD-1, B-302 (a)): under 5 A negotiated (the host agent's `power`
read, a Raspberry Pi 5's official supply being 5 A) or after a dip of the
voltage this start (`power_watch`), the share is the last CPU alone
(`hardware_profile.supply_weak`) — a board that browns out under load draws
less with one core busy; a person's thread is untouched. Until this start's
read the kept answer of the last one decides (a supply is changed with the
power off, so it is almost always this one's); this start's answer corrects
it either way, a dip only narrows; a node with no agent now takes no kept
read (none would correct it). A background thread takes the share as it is
now at each model pass's entry and at each of its batch seams
(`device.heavy_pass`, `give_way`, `step_out` → `hardware_profile.reshare`:
an analysis run holds the lane for its whole audio half, hours on a Pi):
what it makes after — a batch's decode pool, ffmpeg — follows, and every
thread of the process on the old share moves with it, since torch's OpenMP
team is made at its first parallel region and keeps the CPUs it was made on
(measured 2026-12-08 in MORE-BUILD-1's review). The CLI's
analysis reads the kept answer at its start (its process hears no dip). The
share's width keys the kept pace (`analysis_pace.share`, delta 097): the
narrowed share's slower pace is a pace of its own, and a batch whose share
moved under it is recorded under neither (`hardware_profile.thread_share`,
read off the thread's own affinity: another share thread's pass may have
moved it). The share is cut from the process's CPUs as they were before its
first thread entered it (`machine_tier.remember_process_cpus`): the CLI's
analysis enters with its main thread, whose affinity is what the process's
reads as, and read after that the share was half of itself — one CPU on a
good supply (review of MORE-BUILD-1, 2026-12-08); a node's own main thread
never enters, so its reads follow a cpuset changed under way, and a share
thread such a change moved onto the process's CPUs goes back alone. A node of one or two CPUs,
or one capped to them, has a share of one either way: there the row says
nothing narrowed (`hardware_profile.share_narrowed`). This
machine's Power supply row says "Background work uses one processor;
playback and what you ask for are untouched." while it holds; the row
never says a supply is fine (B-297), only what it offers and whether the
voltage dipped since Sautium started.
The narrowing is the affinity alone: torch's team stays the profile's,
process-wide, so a person's search keeps it (torch 2.12 reads no
per-thread OpenMP count). Measured 2026-12-08 (MORE-BUILD-1 § 0.12): on
x86 a team of two on the one CPU costs the instrument pass about 52 % of
its throughput against a team of one (33–36 against 16–17 s a minute of
audio: libgomp's spin-wait, two workers time-sharing a CPU); the Pi's torch
(aarch64, the Arm Compute Library's per-op teams, measured under qemu as a
Cortex-A76, not on a real board) loses nothing (39–42 forwards a minute
against 41–42). No x86 path narrows: the power read and the dip flag are a
Raspberry Pi's. `OMP_WAIT_POLICY=PASSIVE` gave the x86 throughput back but
slowed a person's search beyond the run's noise (+20 to +30 ms at the
median during a pass), so it is not set. The check on a real board is the
product's own: a narrowed share's pace is its own row (`analysis_pace`,
`share` 1) beside the good supply's, so the first Pi that reads weak
records its true cost — read there (the owner's or a node in support); a
loss over a third reopens the question (B-302).

**The quiet hours** (since 2026-12-07, QUIET-PI-1): a second reason on the
same switch. A hold of the heavy class (`hold(quiet=True)`,
`hold_async(quiet=True)`) waits for the music or the hours, and its line
says which ("Waits for the quiet hours to end at 08:00"), again when the
reason changes; `active` and the load meter stay the music's. Heavy: the
background loop's text half and DB steps (in the hours each ends at its
seam, `_heavy_seam`, and the hours' end wakes the loop for them; its
network steps — a lyric, a paced Last.fm call — go on), the analysis
run's seams and turns (a person's "Analyse library" pressed at night runs
from the hours' end; one under way waits for their end outside the
accelerator's lane, `device.step_out`, so a stream's analysis is never
held behind it), the canon trigger, AI canon, the gear research
drain, the dump jobs, the walk, the rounds of our own similar artists
(`artist_kin`, since 2026-12-09: before a round, between its chunks of
200 seeds and, since 2026-12-24, between the blocks of its vote graph; 63 s a whole round on the master's size in a four-CPU
container's share, DATABASE_ARCHITECTURE § "Our own similar artists are
computed on the node"), the database's maintenance after a crash recovery
(`db_migrate.recover_maintenance`, since 2026-12-11: before each index it
rebuilds and each table it ANALYZEs or VACUUMs; DATABASE_ARCHITECTURE §
"Autovacuum per table"). Not
held by them: a stream's analysis (a
person is listening; it runs in the share), the CLI's analysis (a command
a person types; its process keeps no hours), the slice cycles, the history
imports, the notary, `mb_answers`, the album credits' derive, and what
never waits for the music (above). `tests/test_quiet_hours.py` classifies
every hold on the switch in the tree: a new one fails it until it is
classified. One thread (`load_meter.QuietHours`) sleeps to the hours' next
boundary — the boundary is the event —, and a change of the setting wakes
it, and so does a set of the wall clock (an NTP step at the boot of a Pi
whose clock came from a file; on Linux the kernel's word, a timerfd armed
with `TFD_TIMER_CANCEL_ON_SET`, `load_meter.on_clock_step`, passed on once
the wall has moved `CLOCK_STEP_S` (30 s) from the monotonic clock since the
waiters last read it, the sets adding up — a VM's time sync sets the wall
every 32–34 s while its monotonic clock runs slow, on a WSL2 lab by
+0.4..0.6 s a set on 2026-12-21 and +1.4..2.4 s on 2026-12-20 (B-525): no
set alone is a step, and a wait to a time of day lands within 30 s of it,
never a night's drift late —; the dumps' night hears it too). On Windows and
macOS a timed wait counts only the time the machine was awake, so a laptop
closed over the hours' end held the night's work as many hours more; since
2026-12-24 (BACKGROUND-1) `on_clock_step` hears there the system's own word
that the machine woke, given to a process with no window too: the power
manager's callback (`PowerRegisterSuspendResumeNotification`,
`PBT_APMRESUMEAUTOMATIC`) and IOKit's (`IORegisterForSystemPower`, on a
thread with its own run loop, which answers the two messages before a sleep
at once: unanswered, each holds it 30 s). A set of the clock with no sleep is
still not heard on those two. The hours, the music and a
Stop hold the analysis run at its next track (since 2026-12-09, QUIET-WORDS-1,
B-295; before it, at its next batch — on a Pi's CPU up to an hour of
instruments): each pass asks before every track of a batch
(`end_batch`, the run's `_ends_batch`, never waiting) whether a reason its seam
holds for or ends on has come — those, a pass waiting for the lane, the node
stopping — and the batch ends there, what it made committed; the rest goes
first after the seam, should the pass go on, decoded again (a couple of seconds a track on a Pi; held
through the wait, its audio would keep the batch's budget for a night), and
the sonic pass saves the rest's features at the cut, those tracks going again
for CLAP alone. A cut batch records no pace; a pass waiting for the lane cuts a batch only
once it has worked a track, so the run works a track a turn however soon the
next pass asks. The chunked text passes (bios, genre texts, lyrics) take four
rows a batch on a CPU (`device.text_batch_rows`; 16 elsewhere), so their seam
comes within a minute (about 35 s at the 8.6 s a bio a Pi 5 took with a chunk
a forward); the track metadata pass, a short text a row, keeps 16. On a CPU
the text encoder's forwards are runs of texts of about one length, whoever
asks: sorted by tokens, a run's longest within 25 % of its shortest, at most
the caller's batch (since 2026-12-10, EMBED-CPU-1, B-329; `text_embedder._runs`,
read off the device the encoder runs on). A CPU pays for a forward's padding
as for its words — a bio took 17.7 s in a batch's padded forward on a Pi 5's
two-CPU share against 8.6 s alone (INT8-EMBED-1, 2026-12-09) — and for reading
the weights once a forward, which short texts of one length share: a track
text a forward ran at 0.77–0.80× the padded batch at 8 and 16 threads. Against
the padded batch the runs give the bios 1.8–1.9× at 2, 8 and 16 threads and
the track texts 1.17× at 2, 1.00× at 8 and 1.05× at 16, the vectors the same
(cos ≥ 0.99999976) — measured on an x86 machine; a Pi's A76 has not run them.
Each heavy
hold's line is said where its work is shown (B-296): AI canon's under its
"Canonizing" strip (`job.held`), the gear research drain's on a queued model's
chip and sheet in place of "Awaiting research" (`research_waits`, woken
through the gear pages' `research` word), the canon trigger's in the node's
log. A launcher's process keeps the hours its backend says (`quiet.kept`,
`NOTIFY sautium_quiet`; its walk holds for them). Settings › Profile ›
"Quiet hours": whether they are kept is the machine's (`quiet.enabled`; by
default where the models run on the processor), the hours the person's
(`quiet.window_start`/`_hours`/`_zone`, 23:00 for nine hours in the zone
of the first page that connects while the node knows none — a container's
own clock is UTC — or of the page that set them; a life merge's hours are
resolved again at its `NOTIFY sautium_hours`).

### A model's forward is left at the next module; a CPU node waits after the music

**A pass leaves its forward at Play** (since 2026-12-12, LISTEN-YIELD-2,
B-417). A seam comes between batches, and on a CPU a batch is minutes: on
the master (a Raspberry Pi 5 with HQPlayer on it) the bio pass read its
stop at 15:52:55 and ended at 15:53:51 — a batch of five chunks took 3.5 min
in fp32 —, HQPlayer stuttering for those 56 s. Now every torch module's
forward in the process reads, before it runs, the stop of the pass on its
thread (`device.watch_forwards`, one global forward pre-hook, set at the
load of BGE-M3, CLAP and AST+PaSST; `device.cut_forwards(stop)` around a
pass's forwards, a context variable): set, the forward raises
`device.ForwardCut` — a BaseException, so no `except Exception` that counts
a row or a track failed takes it. The stop is the call's, never the
model's: a person's search, the assistant, or a forward on any other thread
reads none. Where it is caught: the text passes (track texts, lyrics, bios,
genre texts) at their encode (`text_embedder.encode_at_seams`: nothing of
the batch written, the batch put back to be taken first at the loop's next
turn, `text_embedder.Batches` — after the seam, which ends the background's
pass or waits a person's run through the music, and after the load there,
outside the batch's try; a pass with no seam, a stream's lyrics, ends); the sonic and instrument
passes at the track (the batch ends there as at `end_batch`, the cut track
first after the seam); a stream's analysis at its job (its spool pair kept,
the job queued again; its stop is the music alone). The stops: the
background loop's text half, `_forward_stop` (its stop, the music, the
quiet hours, the wait below); the analysis run's audio half and its text
phase, `_must_stop` (its Stop, the music, the hours, the node stopping — what its seam waits out or ends on, so a cut never spins); a
stream's job and its lyrics' embed, the music. A pass waiting for the
accelerator's lane cuts no forward: it is given the lane at the seam, so a
stream's analysis every few minutes never keeps a CPU node's batch from its
end. Measured 2026-12-12 on x86, four CPUs,
the cached BGE-M3 in fp32 through `text_embedder.encode`, a batch of eight
1 720-token chunks: a layer 2.3–2.6 s, the longest gap between two modules
0.68 s (the attention, which is no module), Play to the pass's exit 50 and
83 ms in two runs; a Pi's A76 is slower by the factor its batches show.
`tests/test_forward_cut.py` measures it on a small BERT built from a config.
Not cut: a model's load (seconds; a pass holds before it loads), the
translation model (CTranslate2, no torch module; a person's query alone runs
it), the similar artists' rounds (numpy in chunks of 200 seeds and blocks
of the vote graph, their stop read between them), librosa's features (a track's, seconds).

**A CPU node waits after the music** (since 2026-12-12, LISTEN-YIELD-2, the
owner's idea and word: "Час затримки можна вказати в налаштуваннях"): a
third reason on the switch, `hold(quiet=True, tail=True)` — the music, the
quiet hours, then the wait after HQPlayer here last paused or stopped (a
Play ends it, the next stop starts it again). One deadline, `wait_for`'s
timeout on the switch's condition, no poll; its line "Waits 30 min after
HQPlayer stopped · resumes at 16:23" (in the quiet hours' zone). Held by it:
the background loop's text half (its network and DB steps go on; the loop's
idle wait ends at the wait's end, and a wait that ends while its DB steps
run sends it round again at once) and the similar artists' rounds;
`tests/test_quiet_hours.py` classifies them "tail". Not held by it: a
person's analysis run — the wait spares a short pause a model's load, and a
person who pressed Analyse chose "now" (the design session, 2026-12-12); it
waits for the music and the hours as before, and Play cuts its forward. Its length is the person's — This machine › Background work › "Wait
after the music": at once, 10, 30 or 60 min (`enrichment.after_music_min`,
in `PERSON_SETTINGS` and the life merge's allowlist); never set, the
profile's (`HardwareProfile.after_music_by_default`: 30 min where the
models run on the CPU or not at all, at once with an accelerator); once
chosen it stays the person's, no choice gives it back to the profile. A change
reaches the switch at once (`settings.tail_changed` → `set_tail`, which
wakes every hold and the background loop); a life merge's, at its `NOTIFY
sautium_hours` (`quiet_changed`).

### The re-read of old tracks

**The re-read of old tracks** (since 2026-12-23, KEY-TEMPO-2; `reread.py`):
each owned file whose track's features are by an older method
(`provenance.older_features_sql`) is decoded once more and its record made
anew: those this node made from the file and, since 2026-12-24
(REREAD-ALL-1), those it received whose material the file here is — where the
file is lossy, only those their author calls lossy, so no poorer copy takes a
better one's place; one of another length is the passes' work. A received one
becomes the node's own: the file is printed and registered as its source in
the record's own transaction, about 5 % more work a track (16 files, x86); the
track's embeddings and instruments stay received — the passes' work only where
the print says the file is another recording —, and "Re-analyze synced audio"
changes nothing here: whichever of the two comes first makes the record, and
the other leaves it. A save holds the track, its file and its record for its
moment, so a scan's re-read, a rename, a merge and a peer's record come wholly
before it or wholly after; a file read again, another file elected or a track
renamed since the queue was read is taken by the pass that follows in the same
run. It starts at the
owner's switch alone (`enrichment.reread`, Library › Enrichment), never with a
release, and goes on over restarts until its queue is through, which clears the
switch. The queue is what is left: a track read again leaves it by its version.
It holds as the similar artists' rounds do —
the music, the quiet hours, the wait after the music —, in one place
(`Reread._rests`), before each track, the tracks under way finished and saved
first. It loads no model and never holds the accelerator's lane: it works only
while no other pass does (`device.idle`, woken by `on_idle`), so neither the
analysis run nor a stream nor the text half waits for more than those tracks.
At once: the profile's prefetch workers, as many as fit the machine's memory,
in the share on a CPU node; it reserves nothing for a model
(`analysis_pace.FEATURES`). A file that fails keeps its record and is tried
at the next pass; tracks whose file is not there, or that this
machine has no memory for now, or a received one while no fingerprinter
works, keep the switch on, as the database gone does,
and the library's word that its files changed or the database is back
(`library_counts.OWNED_CHANGED`) goes on with them.

### Where the MusicBrainz dump comes from

**From the project's mirror, MetaBrainz's own server behind it** (since
2026-12-27, DB-MIRROR-1; `mb_dump_load`, `worker/mirror.js`). That server gives
a connection 0.4 to 1.9 MB/s (measured 2026-12-27), so the 8.4 GB of the two
archives took hours of a new node's first evening, and every node more was its
load. The mirror is a Cloudflare Worker over a private R2 bucket. It takes one
version a week, in the night after Saturday's dump, serves that version and, for
a day, the one before, and keeps no word of who asked.

**It is trusted to be there, never for what it gives.** The archive's SHA-256
is held against the version's `SHA256SUMS`, and the mirror's copy of those
counts only under MetaBrainz's signature of them (`metabrainz_key`: RSA and
SHA-512 by `cryptography`, the key of their database dumps pinned in the tree,
fingerprint `D5E63B4BDCCE195642948684B8FC2375C777580F`, as
https://musicbrainz.org/doc/MusicBrainz_Database/Download prints it). The sums
do not name their version, so the signature's time does: within three days of
it, or an old dump could be handed out as a new one. Sums that do not hold, or
do not name the archive, are passed over for those MetaBrainz's server gives
over HTTPS. The day MetaBrainz
signs with another key costs the mirror alone, until a release pins the new one.

**Which version a load takes** (`latest_version`): the mirror's. MetaBrainz's
newest, where the mirror does not answer or offers one over three weeks old
(`MIRROR_DAYS`: its keeper missed two weeks and more). The mirror is given
ten seconds, twice for LATEST and once for the sums, and MetaBrainz's server
three times thirty: some networks swallow the mirror's address without a word,
and a person waits. A node that took a newer
one from MetaBrainz's server is up to date, for the night's check, for Update
and for a forced load alike: an older version never takes a newer one's place.
Where that newer one lacks tables a later Sautium reads, its own version's
archives are asked for at MetaBrainz's. A cut load whose archives are gone takes
the mirror's, whatever it was of.

**The bytes are the same wherever they come from**, so a download goes on from
the byte it reached at either source (`dump_common.download_resumable`,
`behind`). A connection that ends goes to the mirror first again; one that
brings nothing from the mirror goes on at MetaBrainz's server at once, and only
where neither gives a byte does the job wait. A mirror behind a poor road is
left: after two connections in a row given up as slow and under 0.6 MB/s (half
of `PACE_AT_FIRST`; a fast line grown slower is none) MetaBrainz's server is asked first for the rest
of that archive, the mirror only where it gives nothing. A refusal ends the
download where both refuse. A version MetaBrainz's server has no more (it kept
one whole on 2026-12-27) is given up after eight tries in a row in which it said
so and the mirror gave nothing, about six minutes, and the load takes another
version, once (`NotOffered`); an outage in which nobody answers counts for
nothing. Bytes that
are not the version's are thrown away and fetched whole in the same run, the
last time from MetaBrainz's server alone; not even those, and the version is
refused as below.

**How the mirror takes a version** (`MirrorCopy`, a Workflow): by parts of 64
MB over one connection, resting between them, each part a step whose result is
kept, so a copy goes on where it was cut. What lies in R2 is read back and
hashed against MetaBrainz's sums, and only then does the pointer move
(`musicbrainz/current.json`), the one object that says what is offered; each
copy writes into a folder of its own. The reading back is by the same parts
(since 2026-12-28), a step's result being the hash's own state, which the next
goes on from: the first real copy (2026-12-27) brought both archives in 2 h 47
min and fell seven times of seven at the 7.9 GB one read into a `DigestStream`
in one pipe, "Worker exceeded memory limit". An isolate has 128 MB
(Cloudflare's Workers limits, 2026-12-22), and such a pipe keeps a hundred
bytes and more for each 4 KB it has passed until it ends
(cloudflare/workerd#8901; about 30 MiB a GB in the runtime run here).
`DigestStream` gives its state to nobody, so the Worker has a SHA-256 of its
own. **A deploy is not known to reach a copy under way**: Cloudflare's
documents do not say (2026-12-28), and each instance names the version it began
with; a mended Worker needs a copy begun after it. A copy that fails removes
what it brought and leaves the version offered as it was; the next week's takes
the newest. It copies nothing it holds already.

### A dump's automatic update runs at night

**A dump's automatic update runs at night** (since 2026-11-30,
DUMP-NIGHT-1; before it, once at the backend's start): one window for both
families (`dumps.window_start`/`_hours`/`_zone`, four hours from the
quiet hours' end in their zone where the node keeps them, else 03:00 —
since 2026-12-07, QUIET-PI-1; a start the person set stands, in the IANA
zone their browser named then —, the jobs waiting the quiet hours out and
the window's row saying when it lies wholly inside them), one thread (`dump_job.NightlyCheck`) that sleeps to
its start — the time the person chose is the event — asks each family's
mirror once and queues what is newer to begin only inside the window; a
load running at its end goes on. A backend started inside the window
checks at once, one started outside it waits for the night.

**A MusicBrainz load the machine's end cuts is finished at the next start**
where its archives are whole on the disk (since 2026-12-24, BACKGROUND-1;
`DumpJob.finish_cut`), at any hour and with
the automatic update off: it is the job the owner asked for. The load leaves
three things for it: a record of its version and its archives' checksums
(`musicbrainz.load_under_way`, written before the first COPY, deleted in the
completion marker's transaction), the archives, removed only after that
marker, and the definitions of the indexes it dropped. The start first drops
the tables the load had begun to fill (since 2026-12-25) and builds the lost
indexes, before the disk is asked and before any wait
(`mb_dump_load.mend`) — a table without them is read whole at each
lookup —, then the job loads the version again from the archives on the disk,
checked against their checksums, no network asked. **A start downloads
nothing of itself** (since 2026-12-25, DUMP-ROOM-2): where an archive is gone, or the
load left tables to put right and no record, the start's job ends with the
mending, the row says the cut load, and a person's Update or the night's check
takes the mirror's newest, the version the marker names included. One asked
for while that job mends takes it over, decided under the job's lock
(`DumpJob._leaves`), so it is neither lost nor made twice. Until then a start
fetched up to 25 GB nobody had asked for that day, again at each start where it
failed. A download a person asked for, in the setup or at the button, is another
road (since 2026-12-26, DUMP-ROOM-3): the job may wait for the music, the quiet
hours or the network for hours, and the wish was over once it was queued. The
node keeps it (`<family>.dump_wished`, `DumpJob._wished`) until the job begins
to download or to load, ends, or is refused, or until a Cancel, Delete or a restore; the
next start queues it again, asks the disk first, and says a refusal in the row
once. A load cut under 0.3.19 or before kept no record: where
indexes are missing and the completion marker stands, the mending writes one of
no version, for the catalogue may hold two. A load of added tables alone cannot
be told from it and is taken for one. While the record stands the catalogue holds two versions:
the node serves no slice from it (`local_dump_available`) and asks no peer
(`dump_held`), and the row says it. Between a table's COPY and its last index
the load gives way to nothing: until then the quiet hours beginning there
left a table without its indexes for the night, when machines are switched
off. It waits there for a backup under way alone (since 2026-12-25), before
the new table takes the old one's place: the old one is whole and in use
until then. Nobody waits for a key to be built (since 2026-12-25, DUMP-ROOM-2):
its unique index is made first and then attached, and the page asks a working
table nothing. An update asks the disk for the room its largest table takes twice
(`desktop/dump_sizes.py`): its old rows stand until the new ones commit.

**A ListenBrainz load is finished the same way** (since 2026-12-25,
DUMP-ROOM-1): its record is `listenbrainz.load_under_way`, and what a cut one
left, then an archive of 25 GB and up to 6 GB of working tables, was said by
nothing and taken by no Delete until then. Its tables change place both at
once, so the older statistics stand whole and are served to peers all the while;
since 2026-12-28 their version changes in the same transaction.
Of a cut update whose archive is gone the row said nothing until 2026-12-26; it
says that the older ones are still in use, and Update or the night's check
finishes it. A
download of either
database that was cut is said by the row too, where the database is not held:
its partial archive counts as fetched, Download goes on from it, and Delete
removes it. No start goes on with a download by itself: until its load begins
there is no record of it.

**The statistics' newest version is the one the tree names** (since 2026-12-27,
LB-READY-1; `desktop/lb_tables.json`, RELEASING § The listening statistics): the
night's check asks nobody for it, and a newer one comes with a newer Sautium. A
node that holds an older dump's tables is behind until then: Update takes the
package, the night's check too where Automatic update is on. One that holds the
same dump's, or a later one it took from MetaBrainz's server itself, has
nothing to do. A load of the 25 GB archive that a Sautium of before was cut in
is not finished: the next start drops its staging tables, the row says that it
was cut, and Update, Download or the night's check removes the archive and
takes the package.

**A person's Cancel cuts a job as the machine's end does, and puts it right at
once** (since 2026-12-26, DUMP-CANCEL-1; `DumpJob.cancel`; until then nothing
stopped a download of 25 GB but the node's own end). There is no second way to
stop: what the loads already leave for a cut — the record, the archives, the
saved definitions of the indexes — is what a Cancel leaves, and the same
`mend` drops the working tables and builds the lost indexes, there and then
and not at a next start that may be weeks away. The word reaches the job where
it stands (`dump_common.Hold`): in the line, in a wait for the music or for the
mirror, at the next chunk of a download, block of a checksum or batch of rows;
a transfer that stalls is hung up, and a statement in the server, or a wait
there for a backup or for the load's lock, ends with its session, as a node's
end ends the waiting ones (`ended_by`, `db_pool.end_session`). Such a
statement works on tables nobody reads yet. The plain indexes of a table that
is in use already are built to the last, minutes for the largest: the last
asking stands inside the transaction that puts it in use
(`Hold.before_commit`), for a Cancel taken behind that COMMIT left an added
table without them and a whole catalogue on record as cut. From the
last table's change of place on, or the statistics' swap, a Cancel is not taken
and the row offers none (`Hold.finishing`): what is left is built whatever is
asked, and that load is done. It belongs to one job (`dump_job._Load`): pressed as
that job ends it is refused, and it never reaches the next.

What it leaves is said as it is. No table is half made: MusicBrainz's change
place one by one, so its catalogue may hold two versions, each table whole and
with its indexes, under the record as after any cut; where none had changed
place yet the record goes, for a person may leave it at that for weeks, and
the version held is whole and served on; `NOTIFY sautium_mb_dump` tells who
read meanwhile that there was none to offer. ListenBrainz's change
place both at once, so the older ones answer. **It is the person's word**
(`<family>.dump_stopped`, written before anything ends): no start and no
night's check takes the download or the load up again, and the check does not
ask the mirror, until Download or Update is pressed; one that was asking it as
they pressed queues nothing. It outlasts Delete, for
the one who stopped a download and deleted it wants it no more than before; a
restore drops it with the wish. What a stopped or a cut download keeps beside
a database that is loaded is said with its size and deleted without the
database (`DumpJob.delete_kept`); an update of 8 or 25 GB lay there unsaid.
So is what a first load of the statistics keeps, its record with it: their
tables hold what other nodes sent, and no row of its own.

**A load asks for its room where its bytes go** (since 2026-12-25, DUMP-ROOM-1;
`dump_common.disk_budget`): the archive's on the disk of the nearest folder
above its own that is there, the tables' where PostgreSQL keeps its data, asked
as a restore asks it (`node_backup.free_where_kept`). Where both read the same
free bytes it is one disk and the sum is asked of it; else each is asked its
part, and a refusal names the disk that is short. In every compose file the
archive is in the checkout and the database in a volume, and Docker Desktop
keeps its volumes on a virtual disk: what that says is free is its own, not the
drive's under it. A disk that does not say what it has is not read as a full
one: nothing is asked of it. Before DUMP-ROOM-1 the archive's disk was asked
for all of it, an installed launcher, whose folder for the archives nobody had
made, read 0 GB free and could load neither database, and a cut load was
refused the disk it was let onto.

What a load has written already is taken off what it asks, byte for byte: its
archive, what it parked beside it, its working tables, and what its tables grew
by since it began (the record says what it found). So a load that was let in
once is let in again on the same disk, wherever the machine went off in it, and
`tests/test_dump_cut_room_db.py` cuts it at every step to hold that. A first
load of MusicBrainz that was cut empties each table of what it had brought
before the rows come again: twice at once, the largest would not fit. That
table is empty until its own load is in, a wait for a backup included, and what
peers' slices had put there is gone with it, so their ledger
(`mb_slice_fetches`) goes in the same transaction and they are asked again if
the load never ends (since 2026-12-25, DUMP-ROOM-2). Of two
loads asked for together the second counts what the first has still to write as
taken, and what it gives back, its archive, as free
(`dump_job.DumpJob.disk_budget`), as either counts the AI models being
installed, and a refusal says whose the taken room is. A database that gives no
connection is an error, not a disk that does not say.

**An archive that cannot be loaded is removed the second time** (since
2026-12-25, DUMP-ROOM-2; the second time since 2026-12-26, DUMP-ROOM-3;
`dump_common.refusing`): it lacks a table, is no archive, breaks off, or holds
rows the database refuses. Kept for good, it was tried by each later load before
a newer one was asked for, and nothing but Delete ended that. Removed at once,
25 GB went for a machine short of memory, which the libraries that unpack it
call a broken archive: its bytes had matched the mirror's checksum a moment
before. So the first failure keeps it, and the next start, Update or night
tries it once more with nothing to fetch, the night's check not twice in a
night. One that fails its checksum is removed at once. After the second
MusicBrainz's record stays, for its tables may hold two versions; ListenBrainz's
goes, its tables in use were never touched. The version, when it failed and
whether its archive is kept are held (`<family>.dump_refused`; `.refused` alone
is the ListenBrainz account's) until a load ends well, Delete or a restore, and
the night's check does not fetch a removed one again, nor the mirror's older one
in its place; a person's Update does. The statistics' package is held by its sum
beside its version (2026-12-27): the next release may name the same dump's
package mended, and what a Sautium of before refused was the dump's archive. One
that fails its checksum is no refusal there (2026-12-28): it is 0.2 GB, stands
for a whole release, and is asked for again another night. An archive no record
speaks of, beside a whole and current database, goes at the night's check. A
full disk, the database's
too, or a database that went away is no fault of the archive, and it stays. An
unpacker that ended before its end (`lbzip2` takes gigabytes of memory on many
cores) is none either: the archive is read once more in the same load, by
Python's own bz2 (`mb_dump_load._load_archive`). A file whose download had begun before may have been
spoiled on this disk: one checksum that does not match does not refuse the
version, one of a file fetched whole does (MusicBrainz's fetched whole in the
same run since 2026-12-27, the last word its own server's). A table
whose rows have another number of columns than ours is no bad archive either:
MusicBrainz changed its schema, and the versions after it have them so
(`dump_common.NewerFormat`). Nothing is removed and nothing fetched, by the
night's check, a start or an Update, until another Sautium runs: that one finds
the archive on the disk. The row says "The newest one needs a newer Sautium".
It is seen before the first table changes place (since 2026-12-26,
DUMP-CANCEL-1, B-669; `mb_dump_load._look`): seen as the table it is in was
copied, the ones before it were of the new version already, and the node
served no slice of its catalogue until that other Sautium came. An archive
names its schema at its start (`SCHEMA_SEQUENCE`): under the number our columns
were taken from the load begins at once, under another or none the archive is
read through first, its rows measured against the tables, a second unpacking
that one load pays. A table missing from it is found there too.
Of a partial another process began
the last 64 MB are fetched again (since 2026-12-26, DUMP-ROOM-3;
`config_manager.cut_tail`): a power cut leaves a file its length and not its last
bytes, and gone on with it cost the whole archive a second time.

**A mirror that does not answer is waited for** (since 2026-12-26,
DUMP-ROOM-3; `dump_common.silent`, `DumpJob._offline`): a line that is gone, a
5xx or (since 2026-12-27) a 429 ends no job, where 45 s of the one and a single answer of the other did, and
nothing went on with it. The job waits as "queued", so the scan and the canon go
on, for 3 s and then twice as long each time, 5 minutes at most, and asks at
once when the node hears that the internet is there
(`seed_import.internet_answers`). It waits as long as the node runs, one the
night's check queued to the end of its window. The room is asked again after
each wait. Any other 4xx, a full disk and a certificate that is not the mirror's fail at
once, with their reason.

**One load of a family at a time, across processes too**: the load's lock is
taken before its first COPY, and whoever waited for it asks again what stands;
the version loaded meanwhile is up to date. What a load parks in the archives'
folder says in its name whose database it is of, for a launcher and a Docker
node of one checkout have that folder in common (since 2026-12-25,
DUMP-ROOM-2). The archives themselves and the saved definitions of the dropped
indexes are still the folder's.
