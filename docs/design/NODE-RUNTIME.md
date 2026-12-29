# The node's runtime

This doc is the record of what a node runs on and how it is laid out:
- the stack, with the reasons and the switches of each piece;
- the Docker node's runtime layout: what each compose file mounts and
  publishes, the read-only code, the agent sign-ins, host networking, the host
  agent, the library's roots and folders, the identity documents, HQPlayer's
  data folder, the build identity;
- the key modules.

These records moved here from CLAUDE.md on 2026-12-05; their rules stay there
(§ Docker & Runtime Layout, § Security Posture). The node's images — what a
release names and how a box gets one — are `docs/RELEASING.md` § The node's
images. The launcher's own layout is `docs/RELEASING.md` and
`desktop/installer/`.

---

## The stack

- **Python 3.11+** (best ML library support)
- **PostgreSQL 18 + pgvector** (vector similarity + relational data; the Docker node's image `pgvector/pgvector` named by its digest, the Debian bookworm build of 0.8.7 on PostgreSQL 18.7 since 2026-12-19 — the data volume is a PG18 datadir, keep the major; how the pin moves: `docs/RELEASING.md` § The database's image; the launcher's own EDB build of 18.7 in `pgsql/` on both OSes, with a pinned pgvector 0.8 build on Windows and, since 2026-12-20 (MAC-PG-1), pgvector 1.0.0 in the release asset `macos-pg-<N>` on macOS — `docs/RELEASING.md` § The macOS PostgreSQL asset)
- **`max_connections = 250` on every runtime** (since 2026-12-24, B-606; `desktop/db_init.MAX_CONNECTIONS`, the four compose files): the node's pools at their ceilings, its listeners and its programs come to 212 on a Docker node and 239 on a launcher's (since 2026-12-25; 190 and 217 the day before), past PostgreSQL's own 100. `tests/test_db_connections.py` adds them up over the code, keeps eight free, and refuses a place that connects until it says who holds it and how many at once. A server the node meets with fewer — one started by hand, for a rehearsal or a seed — is said in the log at the start: give it `-c max_connections=250`. The slots above 100 take 12 MB of shared memory at most; an installed node takes the number at PostgreSQL's next start — Docker's `up` makes the database's container again, a launcher adds the line to `postgresql.conf`, where a higher number set by hand stays
- **Nothing on the backend's event loop reads the database** (since 2026-12-25, LOOP-DB-1; B-606, B-609, B-610): the Web UI, the peer surface and their streams are one loop, so a read made on it held every page for as long as it took — with the list of chats waiting for a lock, `/health` and the player's status waited with it. A route with nothing to await is a plain `def` (FastAPI's threads run it), one that awaits hands its piece of work to a thread whole (`asyncio.to_thread`, a lane of `db_pool`), never one hand-over per query. `tests/test_loop_db.py` reads the code for it, names what runs on another loop (the launcher's peer surface, the output scan's) or before the ports open, and asks the running app while a table is locked. The DLNA output's own loop is under the same rule since 2026-12-25 (B-642): a load's read of the chosen quality held the renderer's pause and volume with it
- **A database connection is waited for, never refused** (since 2026-12-25, POOL-QUEUE-1; `db_pool.WaitedPool`): until then the shared pool refused at once past its twenty, so twenty requests behind one locked table made every other page a 500 and `/health` a "degraded" node. Now a page's request waits in line for one of 16 turns and is given the next connection that comes back; a hundred may wait, the next is refused at once, and a wait ends after 30 s — with a 500, as any refusal did. Out of that line: the player's routes, a request that holds a connection already (of either pool: others may wait for what it holds), one that holds a lock others than the pages take (`db_pool.AheadLock`: what plays; under the sign-out's lock its holder waits at the ceiling neither, so "All other devices" waits for nobody's connection), and the node's own threads — outputs, queue, passes, listeners. The pool has 40: whatever the pages hold, their second connections too, eight are the node's own, and as one comes back its threads are served first, then a request that holds one, then the line. FastAPI's threads and asyncio's are 156 each (`db_pool.WEB_THREADS`: a turn's or a place in line's, and forty beside them), made as they are asked for: FastAPI's end after ten idle seconds, asyncio's stay (107 threads became 154 after a storm, 20 MB more). What those forty used to bound by the way has its own bound: uploaded pictures are made on the covers' lane, a search's encodes run two to four at once, by the cores, and the looks at `node --version` forty, as before. `/health` asks on a connection of its own, so its "degraded" means the database does not answer. No pool gives out a connection the server ended while it rested (`LivePool`: a look at its socket, four microseconds where a ping is a hundred and forty; SQLAlchemy's pool pings), and with one found dead all that rest go: after a database's restart the next read answers, where the first eight failed. A statement that finds its connection gone under way is not repeated: it may have been done. A stop lets everyone in line go, in SQLAlchemy's own queue too (`database.end_waits`). Peers stand on lanes and pools of their own (P2P_NETWORK § the peer surface), what the admission and the identity gate read too since that day. `tests/test_pool_line.py` holds it, and reads the code for the locks, for a third connection inside two (the canon's alone, one thread at a time) and for what a peer's request runs on
- **An NVIDIA GPU (CUDA)** for GPU work (CLAP embeddings, BGE-M3 text encoding); a node without one computes on the CPU (`docs/design/HARDWARE-TIERS.md`)
- **librosa** + CLAP zero-shot for audio feature extraction (no essentia)
- **CLAP** (`laion/clap-htsat-unfused`) — 512-d audio embeddings
- **BGE-M3** — 1024-d multilingual text embeddings (replaced all-MiniLM-L6-v2; loaded through `sentence-transformers`, `backend/text_embedder.py`)
- **MADLAD-400-3B-MT** (`google/madlad400-3b-mt`, **Apache 2.0**) — local
  any-language→English query translation for the English-only CLAP text
  encoder (`backend/translation.py`), running on **CTranslate2 int8, CPU**
  (~3 GB RAM, 0 VRAM; a fresh node downloads the prebuilt int8 conversion,
  `Nextcloud-AI/madlad400-3b-mt-ct2-int8` at a PINNED revision, next to the
  HF cache — converting the ~12 GB HF source locally is the fallback if
  that repository disappears). No source-language detection: the model
  infers the input language, only the `<2en>` target prefix is set — that
  property is load-bearing, LID alternatives are rejected. **ASCII queries
  bypass MT entirely** (measured: int8 beam is not identity-safe for
  English; the diacritic-less fr/de residual is the accepted sound-scope
  trade). Profile policy: full pre-warms, standard lazy-loads on the first
  non-ASCII Sound query, lite never loads (UI shows `limited`, not
  warming) — the pre-warm only while the models are kept (`docs/design/HARDWARE-TIERS.md` § 7).
  Replaced NLLB-600M 2026-07-18 — its CC-BY-NC license blocked
  monetization and its Cyrillic-only trigger silently skipped
  French/German/CJK queries; torch bf16 GPU serving (5.5 GB VRAM) replaced
  by ct2 int8 2026-07-21
- **anthropic SDK** for Claude API; Claude Code + MCP tools for the AI assistant (chat); **OpenAI Codex CLI** as the second selectable chat agent (`backend/codex_runner.py` — same MCP servers, `codex exec --json`, assistant prompt as `model_instructions_file` replacing codex's built-in prompt and re-read on every spawn, MCP tools forced DIRECT via `features.code_mode.direct_only_tool_namespaces` (never the code-mode `exec` deferral) and offered from the first request (`mcp_optional_startup_grace_ms=0`: the first request waits for our servers' own startup, not codex's 1 s; codex ≥ 0.151, since 2026-11-27), a read-only sandbox with every approval refused and only our MCP servers pre-approved (`default_tools_approval_mode`, since 2026-11-02), in Docker no instructions of the node's own folders: the skills' listing, codex's own bundled skills and the project AGENTS.md files off (`skills.include_instructions=false`, `skills.bundled.enabled=false`, `project_doc_max_bytes=0`) and the home's `AGENTS.md`, `AGENTS.override.md` and `skills/` — which no switch drops — removed before every spawn, following no link, an `error` line naming them (since 2026-12-02, AGENT-PIN-1), auth via `codex login` / minted from `OPENAI_API_KEY`; carried by both images — the CPU one's
  (`Dockerfile.mac`) since 2026-12-01, CODEX-PI-1: a stage and a linked layer of its own behind the agents' one
  variant `ASSISTANT_CLI` with Claude Code, ~170 MB compressed, its LICENSE and NOTICE laid in from its release tag
  by digest (`CODEX_RELEASE_TAG`, since 2026-12-02); its compose line `CODEX_CLI_ENABLED` is off unless
  `.env` says so, the image's CLI found by itself). **Claude Code is never in a published image** (since 2026-12-02,
  AGENT-PIN-1): `Dockerfile.mac`'s `CLAUDE_CODE=0`, which `release.py images build` passes to every variant, leaves
  it out; an image says what it holds in `SAUTIUM_CLAUDE_CODE` and the label `org.sautium.claude-code` — `baked`,
  `on-demand` (the assistant without it) or `none` — and both images keep its updaters shut (`DISABLE_AUTOUPDATER`,
  `DISABLE_UPDATES`)
- **libtorrent** for DHT (NOT pure-python `kademlia` — incompatible with BT DHT)
- **Inno Setup** for the Windows installer (`desktop/installer/sautium.iss`)

### A launcher's packages: one lock, two partitions (FIRST-RUN-1)

Since 2026-12-19 no launcher resolves a requirement: a release carries one
lock per platform (`backend/locks/<variant>.json` — `win-amd64-cpu`,
`win-amd64-cu126`, `macos-arm64`, `macos-x86_64`; `desktop/locks.py` reads
them, `desktop/lock_split.py` makes them, RELEASING § "The package locks"),
each wheel by its URL, SHA-256 and size, in two partitions: the **core**
(every package the backend starts with, and every one carrying a `.pth`)
and the **model stack** (torch and what only it needs; none on an Intel
Mac). No package and no top-level name is in both
(`tests/test_locks.py`).
- **Stage 1, the launcher** (`service_manager._ensure_backend_deps`): what
  the runtime lacks of the core is fetched (`downloads.fetch_wheels`: four
  at a time, each checked as it arrives, a break resumed from its `.part`
  by Range), checked again and laid in by `pip install --no-index
  --no-deps`; only a copy in site-packages counts as installed (the
  stack's folder takes its own with it); the record
  (`.sautium-backend-deps` in site-packages) is the core partition's hash,
  this release's stacks' names and where the stack runs from. It is written
  once the packages are on the disk (since 2026-12-29, POWER-CUT-1); from
  before pip to that flush `.sautium-laying` beside it names the packages pip
  is at, and a start that finds it lays each of them again, what was left of
  them removed first. The wheels go after it. pip imports nothing from the
  site-packages it installs into but itself (`python_env.PIP_ALONE`): its
  vendored rich takes `attr` where it finds it, and one of zeros ended every
  start. A backend that ends at its start, not by the launcher's own stop,
  has the core held against the digests its wheels laid with it
  (`python_env.holed`), and the next start lays again what is damaged. A
  Mac's launcher packages are installed under the core
  lock's versions as constraints (`macos/bootstrap.install_deps`), so the
  shared runtime holds one version of each.
- **Stage 2, the backend** (`backend/ml_stack.py`): the stack into
  `<app>/ml/<partition hash[:12]>/`, wheel by wheel (`pip --target` into
  `ml/tmp`, put on the disk, merged; `ml/state.json` names the laid ones),
  then a check in a fresh process (torch's device op). A check that fails has
  the laid wheels held against their own digests, once, at a pause in the
  music, and not where the GPU was another program's: those a power cut
  left as zeros are laid again. Only a passed check writes the pointer
  `sautium-ml.pth` in the runtime's site-packages — by a file's replace —
  and `ml/state.json`'s `ready`; the next start's stage 1 writes the
  pointer again from `ready`, or removes it when its folder is gone. A
  start clears the folders no pointer names, never one on the path, and
  stage 1's wheels. The backend keeps `ml/state.json` in memory and writes
  it alone (Windows refuses to replace a file another thread holds open).
- **A stack runs only on the core it was resolved with** (since 2026-12-19,
  FIRST-RUN-1 P5, main's rule): stage 1 keeps the pointer only where the
  ready folder's name is one of this release's stacks
  (`locks.stack_partitions`: on Windows the CUDA build's and the
  processor's); an update whose lock moved the stack starts Nano, and stage
  2 lays in the new folder and attaches it live. The disk is then asked for
  the pre-warm models the Hugging Face cache lacks, not those it holds.
- **A runtime from before the split** has the stack in its site-packages:
  stage 1 keeps that copy only where it is, whole, one of this release's
  stacks (each version the lock's) — stage 2 then builds the folder beside
  it without attaching, and the next start uninstalls the old copy —;
  otherwise it uninstalls it at once and the node starts Nano until stage 2
  attaches this release's. pip removes package by package: a file another
  program holds that stops it leaves part of the old copy, logged, and the
  node starts all the same; the backend runs no stack the leftovers would
  shadow (`ml_stack.foreign`: the stack's packages on the path make one of
  this release's stacks whole, or none runs) — Nano, the stack built and
  not attached, "On from the next start of Sautium" — and the next start
  removes the rest and takes it.

---

## The Docker node's runtime layout

### Play tracking is the backend's

`sautium-backend` owns **play tracking** (`listening_history` + `local_play_stats` + Last.fm scrobbling) inside its status poller — keyed source-agnostically on `track_id`, so streamed phantom plays track like owned files. There is **no separate tracker daemon** (consolidated 2026-06-30; the old `sautium-playback-tracker` was retired).

### The code is read-only to the node

**The code is read-only to the node** (since 2026-11-15, PI-NODE-2A; the
design session's answer of 2026-11-03): every compose file mounts
`./backend` → `/app:ro` and `./mcp` → `/app/mcp:ro` — a node that could
write its tree could pin, outlive or undo an update and decide the next
image built from it. What the node writes has a bind of its own:
`./backend/data` → `/app/data` (its own source, so Docker makes it; the
`./data/*` folders under it as before); the registry
at `/var/lib/sautium/`, the checkout's `.git` at `/checkout` — a NEW
mount never goes inside a folder the node writes (a node could leave a
link where its point will be); the code's own mount points ship in the
tree (`backend/desktop/`, `backend/mcp/`) — Docker cannot make one in a
read-only folder. What the node writes is untrusted to RUN: a process
runs the yt-dlp build only from a folder it unpacked itself after
checking the kept release (signed sums, signature, archive) against the
pinned key again (`ytdlp_release._checked_unpack`); on an image that
fetches Claude Code (`SAUTIUM_CLAUDE_CODE=on-demand`, a published image —
since 2026-12-02, AGENT-PIN-1) a process runs it only while it checks
against the release's lockfile in `/app` (`agent_install.checked`: the
kept tarball's sha512 and the binary byte-equal to its member once a
process, its stat before every run); and in Docker the Claude CLI's turns read no
settings, hooks or auto memory (its sign-in look takes no apiKeyHelper there) from the node's own `~/.claude`
(`--setting-sources project`, `disableAllHooks`, `autoMemoryEnabled`
false and `CLAUDE_CODE_DISABLE_AUTO_MEMORY`) and works in a folder the image made root's,
under folders that are root's too (`claude_code_runner.DOCKER_CWD`, its
`.claude/settings.json` `{}`: the CLI reads the CLAUDE.md, rules and
settings of its working directory and of every folder above it), Codex
takes no instructions from the node's own `~/.codex` or its working
directory (the home's `AGENTS.md`, `AGENTS.override.md` and `skills/`
removed before every spawn, the skills' listing and the project documents
off — both since 2026-12-02, AGENT-PIN-1), and no CLI updates itself (`DISABLE_UPDATES`).
On a launcher the Claude CLI's sessions take the person's settings but not the
skills and plugins of the claude.ai account (`agent_login.ACCOUNT_SYNC_OFF`,
since 2026-12-24, AGENT-BUMP-2). No keep-file in a folder a
container writes: each is ignored WHOLE (`folder/`, never `folder/*`), so
nothing written there is a change to the checkout. The node reads no
bytecode it cannot write (`PYTHONPYCACHEPREFIX`, root's, compiled at the
build). The node user's uid is `/app`'s owner (`node_user.HOST_OWNED`).
The LAN-only ports are published on IPv4 alone (`0.0.0.0:8800:8000`,
8830, 8831): an address-less publish answers on `[::]` too — except in
`docker-compose.yml`, the Windows host's (since 2026-11-16): there the
LAN reaches them through the host's own forward (netsh portproxy on
`0.0.0.0`) and its firewall, and a publish on `0.0.0.0` takes the
forward's address and the backend does not start.

### The node's agent sign-ins are its own

**The node's agent sign-ins are its own** (since 2026-11-16, B-94): every
compose file mounts `./data/claude` → `/home/agent/.claude` and
`./data/codex` → `/home/agent/.codex` (the CPU image's files since
2026-12-01, CODEX-PI-1; the bridge files keep
`./data/claude_sessions` over `projects/`, the chat history's old place),
never a host user's `~/.claude`/`~/.codex`: a node that could write those
could leave a hook or an MCP command that runs on the host at the
person's next use of the CLI. The node signs in from the Web UI
(`desktop/agent_login.py`); the person's own CLI keeps its own sign-in.

### The Linux file runs the backend on the host's network

**The Linux file runs the backend on the host's network** (since
2026-11-15, `docker-compose.pi.yml`): `network_mode: host`, PostgreSQL on
its bridge published on loopback; `cap_drop: [ALL]` with only the
entrypoint's hand-over and drop added back (never `NET_RAW`: in the host's
namespace it would let the container sniff and spoof on the LAN); the
node binds 8800 (`UVICORN_PORT`), 8830 and 8831 on IPv4 itself, as a
launcher node does, and sees its own addresses (no `SAUTIUM_HOST_IPS`
literal to rot). Behind a trusted front the peer surface binds loopback
(`SAUTIUM_HOST_NETWORK`).

**A bridge-networked node's peer port is mapped from its host.** On the
Docker Desktop files, SSDP does not cross the bridge, so the node maps
nothing itself. `python -m desktop.portmap map 8801 --keep`, run on the
host, holds the mapping. Since 2026-12-21 (NET-ADDR-2, B-475) it runs the
node's own keeper in the foreground: the node's 10-minute lease, never a
mapping for good, renewed, and followed as the host's LAN address moves.
**The mapping lives only while that command runs**, and lapses within 10
minutes of its end. Without `--keep`, it lapses 10 minutes after it is
made (P2P_NETWORK § the mapping follows the LAN address).

### The host agent

**The host agent** (Linux, since 2026-11-15; `scripts/host_agent.py`,
`backend/host_channel.py`): what a container cannot do for itself —
`check`, `update` (a release the installed tree's own chain walk verifies,
in a container with no network; the image the release names by digest,
pulled — or built from a tree git made, where it names none for the
install or no registry serves it (`docs/RELEASING.md` § The node's images);
a copy of the database beside it, in its own container, and the way back
— after any failure past the node's stop, and at the next start for an
update a run did not finish; since 2026-12-23 a checkout that was cut is laid
out again whole, git's left lock removed once no git runs there and the
files only the new release has taken away, and where that cannot be done the
node stays down with the reason, never started on files of two releases; a
release that did not start is not tried again for a day; since 2026-12-25 a
start whose one-time step outlasts Docker's wait (about half an hour) is no
failed start: the steps run in a session named for them
(`db_migrate.STEPS_APP`), and while it is there and the database was asked
something in the last ten minutes — or a step was recorded done in them — the
agent and the console setup follow the container by Docker's events, an hour
and a half more at the longest (since 2026-12-26 the setup says so, and the
launcher asks its own node the same past its two minutes, says it in the
window and waits on: `backend_serve.steps_at_work`); a container that died and started again is not followed;
since 2026-11-29 what needs no build is asked before the
survey and the build — the database up (started by the update where the
node was stopped and stopped again where nothing moved; a running one is
never made again there) and room for its copy, asked once more after the
build, where what earlier updates left beside the database is dropped: a
refusal before the build costs none, drops nothing and is not the day's
try; since 2026-11-22 the outgoing backend container's log is
kept first — its tail, `0600` under `./host/logs/`, the three newest —
and PostgreSQL's `PG_*` lines of `.env` follow the machine's memory by
the setup's own table, `machine_tier.pg_settings`: set, or removed where
the compose file's defaults fit — since 2026-11-29 the database
container's shared memory among them, `PG_SHM_SIZE` (every compose file's
`shm_size`): sized to hold the index builds a restore asks of its OWN
session, `machine_tier.restore_build` as `PGOPTIONS` on `pg_restore`,
where a build of that size starts on the server — asked first on an empty
table — never the server's every hour),
`diagnostics` (its report JSON by section since 2026-11-21: the machine's
facts apart from the containers' logs by name, so a support bundle takes
the facts without a tick and the logs only with one — the newest kept
log among them, the kept logs' names among the facts), and since
2026-12-01 HQPlayer Desktop on the machine (HQP-SERVICE-1, B-228:
`hqplayer` a look, `hqplayer-start|stop|restart` on the ONE unit the host
recorded in `./host/hqplayer.json` — written by `./sautium hqplayer`, the
person's own unit adopted by its name and never written, or
`sautium-hqplayer.service` made —, and `hqplayer-set.<key>.<value>[.<key>.<value>…]`
— one name a batch since 2026-12-08 (HQP-HERE-2 O1): made in one open, so a
run of the agent takes a batch whole or, asked while it drains, at its next
run, never a part; at most 240 bytes, every pair checked, and the batches one
run takes refused together on any pair the allowlist refuses —, the
settings its control does not reach written to `settings.xml` and its Qt
`.conf` from the agent's allowlist with HQPlayer stopped, a copy kept,
read back, put back on a failed start; no volume key; since 2026-12-07
(HQP-HERE-2) the allowlist is one list with the screen's rows
(`host_channel.HQP_ROWS`, a test holds the two), the `start-*` keys write
`<defaults>` (HQPlayer's start settings, values of its lists in bounded
forms), and no write makes a combination HQPlayer 6.3 stops to ask about
on its own screen; the node hears its
DAC leave and return by the kernel's uevents and restarts a wedged
HQPlayer at the return, `backend/hqp_here.py`), and since 2026-12-08
(MORE-BUILD-1) `power`: the supply's negotiated current a Raspberry Pi 5's
firmware writes to `/proc/device-tree/chosen/power` (4-byte big-endian
cells; Docker masks the device tree in every container), asked once a
start with no floor, its answer said on This machine's Power supply row
(until it comes, the last start's kept read, said as such) and never sent
again if the node missed it (a read is of its moment); since 2026-12-12
(PI-POWER-1, B-361) `reboot` and `poweroff`: More › This machine's Restart
machine and Turn off machine, and `stop`, its Stop Sautium — the same stop
of the node with the machine left on, for a person to turn it off at its
button or unplug it. The node refuses them while a backup is made
or an update asked in its run is unanswered; else it holds the backups'
making lock from then on (a backup the weekly task or a console starts
later is refused at its start, never cut by the stop; the agent's refusal
lets it go), leaves the request and says the act as a report
(`change.machine`, nothing undoes it). The agent's `done` is taken only
once the node has stopped what sounds by its own Stop and heard the
output's word that it fell silent (`tracker.silent`, at most 8 s — a stop
let go while HQPlayer still sounded would stay open and be dropped by the
HQPlayer that starts with the machine), so a refusal of the agent's stops
nothing. The agent then stops the backend within its grace, then
PostgreSQL by its fast shutdown (SIGINT: the compose files' SIGTERM is the
smart one, which waits for every client and ends in a kill at the grace's
end — the crash recovery this avoids) within its own, reads its exit (not
0: the machine is left up, the node started again, the failure said), and
asks logind (`systemctl --no-ask-password poweroff|reboot`; Stop Sautium
asks nothing more); any failure
past the node's stop starts the node again and is said. The right is a
polkit rule the person installs as root (`./sautium power` and the setup's
root steps print it; `./host/power/50-sautium-power.rules`): the user may
`power-off`, `reboot` and their `-multiple-sessions` forms — never an
`-ignore-inhibit` one, so another user's block on the shutdown (a system
upgrade) holds, and is said. A rule, not a sudoers line: the agent's units
run with `NoNewPrivileges=yes`, which no setuid helper passes. The rule
names the user, whose uid the backend's container runs as: it is safe
while no compose file mounts the system bus (`/run/dbus`). The `power`
read carries `machine` — logind's `CanPowerOff`/`CanReboot`, the user's
lingering, the block inhibitors of other users — read where the agent runs
(the setup reads it the same way, `systemd-run --user … host_agent.py
power-check`); the page offers Restart and Turn off only where both say `yes` and
the user lingers, and Stop Sautium (in the Sautium group, beside Restart
Sautium) wherever the user lingers — it needs no right of logind's, so it
shows with or without the rule. The stack the agent stopped (`parked`, with the boot's
id) it starts at the machine's next boot by the boot unit — `restart:
unless-stopped` keeps a container Compose stopped down across a boot — and
the boot unit runs only for a lingering user: without it the act is
refused; after Stop Sautium the node stays stopped in the same boot
(`./sautium` on the machine starts it sooner). Restart and Turn off are
not made within 10 min of the machine's start (`/proc/uptime`). The floor
is no security bound — a node taken over can stop itself, which denies no
less — but the net under a boot loop: the request is spent once (the
requests folder emptied by the run that reads it, the parked stop keyed by
the boot's id, the answer never said again), and should that fail, a
request that restarted the machine at each start would leave a headless Pi
nobody can reach; ten minutes is the owner's time to sign in and stop it.
Stop Sautium has no floor (stopped, the node asks nothing more, so it
cannot loop) and is the way around it when the machine must go down at
once. Within the floor the page shows Restart and Turn off disabled, the
time left counted down under them: `GET /api/host`'s `machine.floor_left`
is the seconds left at the answer's moment, by the same kernel's uptime the
agent reads (a container shares its host's `/proc/uptime`), and the page
counts it down by its own monotonic clock, reading nothing more — a press
that races the end is the agent's to refuse. Whatever else disables one of
the three is said the same way, under the disabled buttons in each group
they stand in (the owner's word, 2026-12-12): an act asked or under way
(`machine.going`), an update asked in this run and not yet answered, a
backup being made by any maker (`machine.busy`), another user's program
holding the shutdown (`machine.held`, with Check again) — each with how
long so far, `since_s` at the answer's moment counted on by the same clock
(no estimate: none measured on a real machine yet). A backup's maker says
its taking and letting go of the making's lock on `sautium_backup_making`
(`backup.PlaybackHold`; the Web UI's job also at its child's end), the
pages' word `backup`, which reads the answer again. No answer of the three is ever said again at a later run: a `done` said
after the boot would read as a stop still to come. The three are absent on a launcher's node and on one set
up by hand; the Linux file's node without the agent is told the agent
brings them. A start's asks —
`check`, `power`, `hqplayer` — wait for the Web UI's server to listen
(`main._ask_the_host`): the agent answers within a second over it, and an
answer refused while the lifespan still ran lost its report; the background
pass's daily check asks nothing before then either. Each is asked by the NAME
of an empty file in `./run/requests`,
the one folder of the agent's a container writes. **The host's side never
opens a path a container can write**: the folder is emptied by handles
(links unlinked, FIFOs never opened), its own files live in `./host/`
(bound into no container), the answer goes back through the node's API
on loopback signed with the channel's key (`./host/agent.env`; the
middleware admits it on `/api/host/answer` alone), never `.api_secret`.
Since 2026-12-08 (SAUTIUM-WHERE-1, B-303) every answer says the checkout
the agent runs from (`root`, kept per verb in `host_requests`): the newest
is the folder the Web UI says a console command in, `cd <folder> &&
./sautium pair`, never to a log line, the peer surface or a support
bundle — one helper a side, `desktop/console_command.py` and auth.js
`consoleCommand`. Since 2026-12-09 (SETUP-WORDS-1, B-318) the steps are
said by what the node is (`routers/host.console_place`, told to a paired
page with the folder as the Library's word `console`, `{kind, folder}`;
before pairing no kind is told): the agent's node as above ("in the folder
Sautium was installed in" before its first answer); the Linux file's node
without the agent the same words, and its update is the agent `./sautium`
installs; a Docker node set up by hand elsewhere (Windows, macOS, the
Linux GPU file) has no `./sautium` — it pairs by `docker exec
sautium-backend python -m pairing` and updates to a signed release as
`docs/DOCKER.md` › Updating a node set up by hand says, never by a pull of
main; a launcher's node by its own Check for Updates; a packaged copy
(`updater.installed_build`, what a first start that could not reach GitHub
leaves) becomes a clone at the first check that reaches it (since 2026-12-26,
`updater._adopt_copy`; until then by a newer installer alone).
User units (a path unit, a one-shot service, the probe and the restore
units); a starter in `./host/bin/` that runs the checkout's body, updated
by the body only under PI5-PLAN's four conditions with `OnFailure=` as the
floor. Lingering is the owner's one root line.

**An update says its stages and its length** (since 2026-12-12,
UPDATE-STAGES-1, B-412: an update of the master read as a hang for want
of either). While the node runs, the agent tells each stage as it enters
it — `verify` (the release's signature), `download` (with the image's
size at most) or `build`, `stop` (said before the node stops) — on the
answer's path, signed with the channel's key, kept on the update's row
(`stage`, `stage_at`, `stage_bytes`; a new ask clears them, one again
while the update waits keeps them), told once and
never replayed nor the update's failure. With every update answer it says
what the last update measured here (`state["update_times"]`: the
database's copy, its bytes and seconds, and the rest of the node's time
away, its stop and start), which the node keeps until one measures it
again. The expected time away is this database's size at that rate plus
that rest (`routers/host.update_plan`; before a measurement 50 MB/s and
150 s, so a first estimate errs long — the master's Pi 5 copied ~32 GB in
3 min 05 s, UPDATE-TIMES-1); every measure errs long, never short (the copy's
fixed cost rides in its rate, the last release's delta in the start). The question before an update says it; the
notice `update.running` (domain `node`), from the first stage told,
carries the stage and it to every page, `finishing` in the run the update's own start began until the
answer. While the node is away no word can come: the page keeps the last
one and its own monotonic clock, and the link's strip names the update and
its length instead of a lost connection (`updateWatch`, `app-shell.js`), one
timer at most — where the length runs out — none while hidden, no read; the
stream's own reconnect ends it and its snapshot says the outcome
(`update.result`). The update that brings the stages runs on the agent
before them, which tells none: its pages keep the words they had.

### The launcher tree, mounted read-only

Launcher tree mounted read-only: `./desktop` → `/app/desktop:ro`, so the peer
surface imports `desktop.sync_client.import_pushed`,
`desktop.p2p.sync_queries` and the whole pull side,
`desktop.p2p.sync_walk` (the Docker node walks the network like a launcher
since 2026-09-08 — before that it only served and accepted carry) and the
MB slice cycle, `desktop.p2p.mb_slice_cycle` (since 2026-09-24 — before
that only the launcher asked for MB slices), the client half of chat,
`desktop.p2p.chat_client` (since 2026-11-17 — before that a Docker node
seeded no Support contact, made no handshake, delivered nothing and took
itself for reachable), the support diagnostics worker,
`desktop.p2p.diag_worker` (since 2026-11-21 — before that a Docker node
answered no warrant and sent no report), the capability directory's
volunteer side, `desktop.p2p.node_hints.Volunteer` (since 2026-12-14 —
before that a Docker node read the directory and never listed itself), the
rule of what a node offers strangers, `node_hints.capabilities`, which the
listing and the DHT's capability keys both read (since 2026-12-14,
P2P-OFFER-1 — before that the DHT held a dump whatever the sharing
switches said), and the DHT, `desktop.p2p.dht_service`, instead of
mirroring them.
Anything the two surfaces must agree on *exactly* — the
seal-verification gate, the carry SQL, the DHT announce query, the walk —
lives there and is imported, not copied.

### Identity documents

Identity documents: `./data/node_identity` → `/app/data/node_identity`
(under `docker-compose.wsl.yml` the folder is `./backend/data/node_identity`,
inside the node's own data bind: a mount added over it would hide an
existing node's identity) — the identity itself (`node_ed25519.key`, `node_info.json`, `account.json`)
with its `birth_certificate.json` + `identity_proof.json`, the same file
names as the launcher's. An identity is the identity folder's alone, on
every node (since 2026-11-26, SEC-S5 §18): made by the account's creation,
brought by an identity file, or a random key — no environment variable
names one, the master's included. The key, the documents and the keys it
retired move together as the identity file (`desktop/identity_file.py`: an
optional passphrase at the key's cost; Settings › Export/Import identity…,
`./sautium identity export|import`, never the Web UI). Neither document
is written over with another key's (since 2026-11-22, B-113):
`node_identity.write_identity_document` is their one writer on both
runtimes — the worker, the email road, an identity file's import, a
restore — and moves a document of another key whole to `replaced-<when>/`
with an `error` naming both keys. The files are written whole, beside and
renamed over, and flushed to the disk (since 2026-12-23, OWNER-DATA-1):
`node_info.json` used to be written in place, and a full disk or a power cut
left an empty one, a node with no name, invite code or friends. One that is
missing or damaged beside its key is made again at the start from the key,
the account file and the retired identities' archives
(`node_identity.mend_info`), the damaged one kept beside it; one that
refuses to be read is left as it is, and a mend the disk refuses is the
log's: the start goes on. `setup_code.txt` stands beside them while the
account has no key (until 2026-12-27, while there was no account): one a
start, written to the node's log as well, gone when the key is laid. What the
host agent copies of that log is scrubbed of it (`host_agent.SETUP_CODE`); a
launcher's backend writes none for an account, whose key its launcher makes. A change of the identity takes its place by one
rename (P2P_NETWORK.md § Key rotation).

### The launcher's settings file

`config.json` in the launcher's config folder holds the one copy of its
cluster's password, so a file that is there and does not read is never
replaced and never taken for a first run (since 2026-12-23, OWNER-DATA-1:
until then it was overwritten with the defaults at that start, a new
password among them, and the database refused its own launcher).
`config_manager._read_config`, in order:

- **It reads**: the settings, over the defaults.
- **The system refuses it** (another program holds it, no permission): the
  start stops with words, and nothing is written.
- **Damaged, or lost beside a cluster that was made** (`global/pg_control` in
  its data folder, `db_init.cluster_made`): the settings come back from the last
  start's `backend.env`, which is written only once PostgreSQL took that
  password; what the backend's own lines do not say rides its
  `SAUTIUM_LAUNCHER_SETTINGS` line, with no secret in it. The damaged file is
  kept beside the new one, dated, and the window says what came back.
- **Neither of them left**: the start stops and says what to put back.

A password the cluster refuses is held against the last start's the same way
(`db_init.settle_password`). The file is saved whole and flushed, readable by
its user alone; a save the disk refuses is said in the window that asked for
it. Notes of a start wait in the file (`_start_notes`) until a window showed
them.

**Its ports** (since 2026-12-25). A node being made takes ports its machine
has free: PostgreSQL's, the Web UI's, the media pair's, each its default or
the next that can be bound, kept in the file (`db_init.settle_ports`, by the
set-up and by a start that makes the cluster) — a second account of one
computer runs its own Sautium beside the first. On a node that stands a port
is its owner's to change, in Settings & Tools; a taken one is said with that
advice. PostgreSQL runs at the port of the file or not at all:
`start_postgres` moves a server that runs at another
(`postmaster.pid`'s own line), and Save starts the services whole where it is
not there (`ServiceManager.restart`). P2P's port draws its own spare
(P2P_NETWORK.md).

### HQPlayer Desktop's data folder

HQPlayer Desktop's data folder: `${HQPLAYER_DATA_DIR}` → `/hqplayer:ro` in
every compose file (since 2026-10-02; four since 2026-11-09, with the Linux
arm64 `docker-compose.pi.yml`) — the playback diagnostics read
HQPlayer's own log there, and the DSP measurements its CUDA offload
(`settings.xml` + `HQPlayer*Desktop.log`, nothing else); unset, an empty
folder and the diagnostics say where the log is.

### A node the console setup made reads its music under roots; the library folders

**A node the console setup made reads its music under roots** (since
2026-11-19; `./sautium` → `scripts/setup.py`, `backend/library_root.py`):
the setup's compose override `./host/compose.roots.yml` (named in `.env`'s
`COMPOSE_FILE`; `./host/` is bound into no container) binds each root —
a folder named with `--music`, the automount's `/media/sautium` — read-only
at its own host path, `rslave`, and lists them in `SAUTIUM_LIBRARY_ROOTS`;
the owner adds the library's folders under them in the Web UI, and
`MUSIC_LIBRARY_PATH` then names an empty folder. **The library is every
folder the person has given it, several at once** (since 2026-11-26,
LIBRARY-FOLDERS-1; before it one chosen folder, and a second disk's albums
read "away" while it was in): a row of `library_folders` a folder, its
`path` as `media_files.file_path` spells it and its identity (under the
disks' folder it carries the filesystem's UUID); added under the roots
here, in the launcher's window there (the OS's dialog: the route takes a
host-signed call alone), named in `.env` on a Docker node made by hand
(made sure of at every start); no folder inside another (the inner
refused, the outer takes them in). Each folder answers or not by its own
look (`scanner.folder_unreachable`); a scan walks the folders that answer
and names the others, and its judges — the Rescan's plan, "Scan for new"'s
set-aside, the yes's check — judge only what was walked: **away** is a file
a scan did not find where its folder answers, and a folder that does not
answer is **not connected** (its albums play as a phantom does, a warning
toast at its onset, its dimmed row in Settings › Library). One the system
refuses to let the node read (a permission, a share's password) is judged
the same and said apart, with the system's own reason, on the page and in the
log (since 2026-12-23, `scanner.folder_refused`; since 2026-12-25 on its
albums' own pages too, B-615: `away.refused`, and since 2026-12-26 on a tile,
in a row and at a refused tap, B-633: why `refused`, `sql_queries.NOT_HERE`). A folder leaves
only by the owner's confirmed "Forget this disk and its albums", connected
or not — what only its files held goes, as every removal takes; listens and
a heard or analysed track stay. A disk plugged in that the library never had
is counted once a mount and offered for one tap (a toast's "Add to library",
the list's Add), never joined by itself; nothing of one passed over is
kept. The one folder of before became the first rows once
(`db_migrate`'s `library_folders_v1`; its leftovers under no folder are
"Elsewhere", forgotten by the owner). A path a page names — a folder
added, a scan's scope — is resolved and must stay under a root; under
roots the scanner follows no link out of them. An install whose `.env`
names `MUSIC_LIBRARY_PATH` itself (made by hand) keeps that line and gets
no roots: its files keep their paths. A disk plugged in later is seen by a
`poll()` on the mount table (`backend/mount_watch.py`), never a timer. The
setup never runs `sudo`: it prints root steps (lingering; the automount,
not beside a desktop that mounts disks itself; the `/etc/fstab` line for a
`--music` folder on a removable disk such a desktop — or a person by hand —
mounts). Since 2026-12-09 (SETUP-WORDS-1, B-298) `setup` and `status` also
say a Pi 5 whose `config.txt` runs its PCIe link at Gen 3
(`dtparam=pciex1_gen=3`, the last value that applies to the board; the step
puts `pciex1_gen=2` in its place), and a journal journald keeps in memory
(its effective `Storage=`, read by journald.conf(5)'s rules — on Raspberry
Pi OS Trixie the vendor's `40-rpi-volatile-storage.conf`, whatever
`/var/log/journal` is) on a disk known to be no card or stick: the step is
the drop-in `/etc/systemd/journald.conf.d/50-persistent.conf`, offered only
where it would decide and is not there yet. Since 2026-12-16 (NET-ADDR-1,
B-473) `setup` also offers `/etc/sysctl.d/90-sautium-arp.conf`
(`net.ipv4.conf.all.arp_ignore = 1`, `arp_announce = 2`) where two links
of the machine (a container runtime's bridges left out) hold addresses on
one home network and one of them still answers ARP for the other's address
(the greater of the link's value and `all`'s, as the kernel reads them).
The kernel's defaults had the master's cable answer for its Wi-Fi's
address. Once the cable was out, the network answered the Wi-Fi's conflict
probe with the cable's MAC, and NetworkManager dropped the Wi-Fi's address.
Since 2026-12-27 (LINUX-WORDS-1, B-703) a step a person left out at the
terminal is kept in `host/setup.state` (`declined`: the step and the form
it was offered in) and named in one line at a later run instead of printed
and waited for again; `./sautium --steps` prints them all. What the music
needs — its disk's line, a folder closed to the node — is printed at every
run while it is so, and a `--music` folder that cannot be a root is refused
before any step.
`SAUTIUM_BIRTH_PRESET`
(`nano`) is read once per database (`db_migrate`, `birth_preset_v1`).
Since 2026-11-22 (PI-NODE-2C): a root's bind makes its own folder
(`create_host_path`), so a root that is gone never stops the node's start —
its library is away, and `./sautium roots --forget <folder>` takes it out
of the override; the automount mounts NTFS by `ntfs-3g` where it is
installed and writes a volume it did not mount to
`/media/sautium/.unread/<kernel name>` (root's file, four lines: the boot's
id, blkid's type, the label, the driver tried — the node reads it as a
stranger's text and the unit's stop removes it); an installed automount is
compared by its bytes and offered again as an update; the fstab line
carries `x-systemd.wanted-by=<the disk's device unit>`, so its mount starts
at every plug (the automount stands aside for a disk fstab names); a root
that is a mount point has its label in `SAUTIUM_LIBRARY_ROOT_LABELS`; the
preset reads the MEDIUM under Docker's data (`machine_tier.storage_medium`:
a microSD card or a USB stick is born Nano, an SSD in a USB case is not),
and a swap file on a card is said with its root step.
Since 2026-11-24 (PI-NODE-2D): **a root is never a mount point the setup
makes** — the fstab line mounts its disk at `/media/sautium/<UUID>`, the
automount's own point for that disk (its label in `.names/<UUID>`, written
by the block), under the one root the node has for disks; bound into a
container made while the disk was in, a mount point was the disk's
filesystem itself, and the node saw neither its pull nor its return. A disk
keeps its path whoever mounts it, and a disk added later changes no
override. An install whose line mounts at `/mnt/sautium-<UUID>` (that point
its root) is named by `status` and `roots` and offered the move as one
block, and since 2026-11-25 (PI-NODE-2E) the node re-points its files at
its next start (`library_root.apply`: the stored paths, copies, covers and
the chosen folder under the old point move to the new one by the UUID both
carry, a queued slot's path with them — nothing read again; a copy whose
new place a scan filled already stays as it was, away); a `--music` folder that is someone's own mount point is taken as
named and said — never its parent, which the person did not name; the
setup's own line is offered only for a disk a person pulls (USB storage, a
card in the slot, by `machine_tier.storage_medium`) that nobody set up a
mount for (a line of fstab, a `.mount`/`.automount` unit, autofs). The
automount says a volume blkid names no filesystem on, too: the type line of
its `.unread` file is then `ambivalent` (`wipefs` lists the marks of more
than one filesystem, a quick format over an older one — by its list since
2026-11-25: `blkid -p`'s exit is 2 for both on util-linux 2.41) or
`unknown` (it lists none) — the latter only of a disk's only volume, or
beside other partitions of one whose partition type (the table's, by
`partx`, since 2026-11-25) is for data (a
Windows-partitioned disk's reserved partition, a boot or recovery one, an
eMMC's own areas, a reader's empty slot and anything under 1 MiB are
silent). The unit ends with the medium, not the reader: a USB card reader
that stays when its card is pulled keeps its device at size 0, and the rule
says that device is not there (`SYSTEMD_READY=0`), so what was mounted or
said of the card goes with it and the next card starts the unit afresh.

### Build identity

Build identity: `./.git` → `/checkout/.git:ro` in every compose file
(since 2026-09-21; at `/app/.git` until 2026-11-15, `SAUTIUM_CHECKOUT`
names it). `config.build_identity()` is the one reader — `/config`,
the backup manifest and the share export report the running commit through
it; HEAD is read from `.git` by hand (`desktop/updater.head_commit`), never
by spawning git. Since 2026-11-24 it also names the release the checkout
is ON (`head_release`: the tag of the version the tree states, naming
HEAD's commit, read by hand the same way) — what the start line,
`/config`'s `app_version` and the API's version say; off a release a node
says its commit alone, and no constant says a version.

### Never bake models into the image

**Never bake models into the image.** Cache lives on the host, survives container deletes.

### A model's file is the one its pin names

Since 2026-12-29 (POWER-CUT-1) every model file is held against a SHA-256 in
the tree beside its commit (`model_cache.HUB_FILES`,
`translation.CT2_FILES` and `SOURCE_FILES`; PaSST's checkpoint had one
before, `ensemble_instruments.PASST_CHECKPOINT_SHA256`). The Hub's client
asks of a file no more than its size, and goes on from a partial by its
length: a power cut in the first download left zeros in the weights for good.
`model_cache.make_whole` is the one road, a launcher's and a Docker node's:
- A partial another process left loses its last 64 MB first
  (`config_manager.cut_tail`), under the client's own lock: one another
  program is at is left to it.
- What is not the pinned file is removed from the snapshot and from `blobs/`
  (on a Windows account that may make no links the client moves or copies
  the blob into the snapshot) and brought anew, once; still another, it is an
  error that names the file.
- A file is read through once, before its first load and outside the models'
  lock, and noted by its size and time in `models_checked.json` in the node's
  own folder — never in the cache, which is every program's on the machine.
  Where the disk refuses to flush it (a volume mounted read only, on a Mac)
  the model loads all the same, and the next start reads the file again.
  The first load of a model after an update from an older release reads what
  the cache holds through once.
- A pin moves with its commit: the digests are the Hub's own (`lfs.oid` of
  `/api/models/<name>/tree/<commit>?recursive=true`), and for a file outside
  LFS the SHA-256 of its bytes once their git blob id is the tree's `oid`.

### Restart the backend after model/prompt changes

**Restart backend after model/prompt changes**: `docker restart sautium-backend` then check logs for "Application startup complete".

---

## Key modules

- `scripts/setup.py` (`./sautium`) + `desktop/machine_tier.py` — The console setup of a Linux Docker node (checks, the release — never one older than the version HEAD's tree states, and none at all once the host agent is installed: then the release is the agent's, since 2026-11-25 —, the birth preset read off the machine by the one tier rule the backend and the launcher share, `.env`, the music folder asked for at a first run at a terminal (since 2026-12-27), the roots override, the build, the host agent, the start, the last screen with the setup code and its QR; since 2026-12-27 (B-705) a start that would remake the running backend — its lines or its image moved — waits first for the account's key it is making, on the node's stream (the identity event, or the key's file seen at any line of it) or the person's word `now` (`let_the_key_finish`); `status`, `roots` (since 2026-11-22), `pair`, `identity export|import` (since 2026-11-26), `hqplayer` (since 2026-12-01), `update`, `remove` — every QR drawn by `backend/pairing.present`, its value as text under it; the automount's rule, unit and script, and the `/etc/fstab` line that mounts one music disk at the automount's own point for it, since 2026-11-24): standard library, never root, root steps printed and never run
- `backend/library_root.py` + `backend/mount_watch.py` — The library's folders (`library_folders`, several at once since 2026-11-26: given, added — the inner refused, the outer merged —, named; the roots, the boundary every named path is resolved against; the picker's listing — a disk is a point a whole filesystem is mounted at, "safe to pull" the superblock's read-only word —; a disk the library never had, counted once a mount and offered for one tap), the mount table's wake for a disk plugged in later and, since 2026-11-22, the automount's word of a volume nothing mounted (`<the automount's folder>/.unread/<kernel name>`: the boot, the type — or, since 2026-11-24, `ambivalent` / `unknown` for a volume no one filesystem is found on —, the label, read bounded and never through a link; its folder watched by inotify; the notice `disk.unread.<name>` and the folder sheet's row)
- `backend/library_watch.py` + `backend/file_stat.py` + `backend/scanner.py` — New music appears by itself (since 2026-11-17): the folder watcher over the OS's calls (inotify, ReadDirectoryChangesW, FSEvents) where the mount delivers events, feeding the one scan queue (`main.request_scan`); a file read again when its stat moves (`file_stat`: the change time no tag editor sets back, the birth time that is a file's arrival), in place; the folder rule of album identity
- `scripts/host_agent.py` + `backend/host_channel.py` + `backend/routers/host.py` — The host agent of a Linux Docker node (check, update, diagnostics by names alone; the requests folder drained by handles; the verifier the installed tree's own `updater.survey_fetched` in a container with no network; the starter and its update; the user units) and the node's side (the request writer, the answer under the channel's key, `host_requests`; an update's stages and expected length since 2026-12-12)
- `desktop/agent_login.py` — Headless CLI sign-in driver (`claude auth login`, `codex login [--device-auth]` over pipes) shared by the wizard and the backend's `/api/settings/ai/<agent>/signin` — no console, completion is an event; every CLI spawn's updates shut (`UPDATES_SHUT`), Claude Code's own usage metrics and error reports off in every one (`REPORTS_SHUT`, since 2026-12-23), the environment each of them starts with (`agent_env`: since 2026-12-23 a list — the system's own names, a proxy, certificates, the CLIs' own settings — and nothing else of the node's, so neither its secrets nor a provider plugin's credential; a Bedrock or Vertex sign-in by environment variables is not on it), and the launcher's install of a CLI at the release's pin (`install_pinned`: `npm ci` of the tree's lockfile, again at a start whose tree moved the pin; since 2026-12-02). Since 2026-12-15 (AGENT-CLI-1, B-462) the install names the platform (`--os`/`--cpu` of `npm_platform`, the machine's processor even under Rosetta), runs no vendor script (`--ignore-scripts`, `--include=optional`) and keeps the CLI only once its platform package's program answers `--version`; the launcher and the backend run that program (`native_binary`), never Claude Code's `bin/claude.exe` — a placeholder with no `#!` until the vendor's postinstall replaces it, which a person's `ignore-scripts`, `omit=optional` or an x64 Node under Rosetta left in place with `npm ci` exiting 0 (on a Mac launcher: "Exec format error"); a start reinstalls a prefix without that program, and a program that will not start, or that the system ends at its start (SIGILL, SIGBUS, SIGSEGV, SIGSYS), is the AI screen's `cannot_run`. A sign-in's kill (Cancel, the deadline, a sign-out) ends the run's process group on POSIX (a session of its own), and on Windows a `.cmd`/`.bat` shim's Job object (created suspended, assigned, resumed) or the CLI's own binary alone — a browser the CLI started cold is in its job, so the job is only where the CLI is a grandchild; a killed run's end reads the store (`stored`), and a sign-in the CLI stored before the kill ends `completed` (since 2026-12-15, B-455); since 2026-12-21 (B-456) an assistant's chat turn is spawned and killed by the same helpers (`spawn_whole`, `end_whole`; on Windows every turn in a job, a turn opening no browser) when the token that started it is signed out
- `backend/agent_install.py` — Claude Code on an image that does not carry it (since 2026-12-02, AGENT-PIN-1): the lockfile's platform package fetched from npm at the person's pick into `~/.cache/sautium/claude-code/`, run only after its check against the lockfile (`checked`), its install's state and progress as events; the vendor's refusal of a carried version is `AgentAuth.version_refused` in `claude_code.py`
- `backend/assistant_queries.py` — Catalog queries + result formatting SHARED by both assistant tool surfaces (MCP + `backend/tools/definitions.py`) — one copy, so neither drifts owned-only
