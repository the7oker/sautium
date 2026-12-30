# Sautium — Documentation

Every document in the repository, by who reads it, then a map of the key
modules to the document that describes each. The rules an agent (or a
contributor) follows are `CLAUDE.md`; the dated records live in the
documents below.

## For people who run Sautium

- **[../README.md](../README.md)** — what Sautium is, installing it,
  requirements, what leaves your machine, security in short.
- **[DOCKER.md](DOCKER.md)** — running a node in Docker by hand: `.env`,
  Compose per host, the CPU image's arguments, the host agent, the first
  visit's setup code, troubleshooting.
- **[../HQPLAYER_QUICKSTART.md](../HQPLAYER_QUICKSTART.md)** — setting
  HQPlayer up as Sautium's output: Desktop on this computer, on a Linux node,
  an Embedded box; the firewall; when it is not found.
- **[HQPLAYER_KNOWLEDGE_BASE.md](HQPLAYER_KNOWLEDGE_BASE.md)** — HQPlayer's
  modes, filters, modulators and rates, the advice that has a source, and
  where Signalyst's manuals are (linked, never redistributed here).
- **[design/CAPABILITIES.md](design/CAPABILITIES.md)** — what Sautium does,
  does not do by design, and plans, derived from the code at a stated commit.

## Security, releases, licences

- **[../SECURITY.md](../SECURITY.md)** — the security model: surfaces,
  threat model, accepted limits, how to report.
- **[AUDIT.md](AUDIT.md)** — "Audit it yourself": the ready-to-paste agent
  prompt that checks the tree at one commit against `SECURITY.md`.
- **[RELEASING.md](RELEASING.md)** — signed tags and the release chain, the
  node's images, the seed bundle, the installers' checksums.
- **[../THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)** — every
  dependency, model and binary, with its licence.

## Design and architecture

- **[../CLAUDE.md](../CLAUDE.md)** — the rules and the pointers (loaded by
  every agent session).
- **[../PROGRESS.md](../PROGRESS.md)** — the design log: decisions, rejected
  alternatives, gotchas.
- **[DATABASE_ARCHITECTURE.md](DATABASE_ARCHITECTURE.md)** — the data model:
  the conventions and their records, the external services' pace, the
  enrichment pipeline's gates, the Last.fm layer, the fetch ledger.
- **[design/NODE-RUNTIME.md](design/NODE-RUNTIME.md)** — the stack, and the
  Docker node's runtime: mounts, the read-only code, the host agent, library
  roots and folders, identity documents, the agent CLIs.
- **[../P2P_NETWORK.md](../P2P_NETWORK.md)** — the peer network: identity
  and accounts, the DHT, sync, carry, relays, slices, chat, support
  diagnostics, the P2P-facing settings.
- **[design/P2P-SYNC-INTEGRITY.md](design/P2P-SYNC-INTEGRITY.md)** —
  provenance, seals and the recompute detector on the peer network.
- **[design/HARDWARE-TIERS.md](design/HARDWARE-TIERS.md)** — the measured
  resource map, the `full/standard/lite` profiles, the owner's model
  switches, background work while music plays, the night dumps.
- **[design/BACKUP.md](design/BACKUP.md)** — node backup, share
  export/import, own life-data merge.
- **[design/PHANTOM-DISCOVERY.md](design/PHANTOM-DISCOVERY.md)** — music
  beyond the local catalog; streaming and the demo channel.
- **[design/DISCOVERY-SEARCH-ENGINE.md](design/DISCOVERY-SEARCH-ENGINE.md)** —
  the search engine: tools, sources, bridges, corpus layers.
- **[HQPLAYER_INTEGRATION.md](HQPLAYER_INTEGRATION.md)** — how Sautium drives
  HQPlayer: the client, playback, where files come from, the HQPlayer's own
  library, diagnostics, the benchmark, Compare by ear.
- **[design/GEAR-ADVISOR.md](design/GEAR-ADVISOR.md)** — system analysis and
  upgrade strategy for the audio chain.
- **[design/POSITIONING.md](design/POSITIONING.md)** — product positioning,
  audience, tone, design principles and the palette (source of truth).
- **[design/INFORMATION-ARCHITECTURE.md](design/INFORMATION-ARCHITECTURE.md)**
  — navigation model, screen inventory, state flows, layout modes.
- **[design/reference/](design/reference/)** — visual references: the Claude
  Design handoff bundle (`claude-design-bundle/`), the wide layout, the
  HQPlayer meter.
- **[../backend/static/CLAUDE.md](../backend/static/CLAUDE.md)** — the Web
  UI's conventions; **[../.claude/rules/db-migrations.md](../.claude/rules/db-migrations.md)**
  — the migration runner and its steps.

## For contributors

The shape of the code, the stack and the everyday commands (moved here
from the README on 2026-12-06). The rules a contribution follows are
[../CLAUDE.md](../CLAUDE.md).

### Architecture

```
Sautium node
├── Docker backend         FastAPI + PostgreSQL 18/pgvector + GPU (CLAP, BGE-M3)
│   ├── routers/           home, discovery, artists, albums, genres, player,
│   │                      hqplayer, eq, covers, chat, p2p, sync, profile, settings
│   ├── playback/          output backends (HQPlayer, DLNA, browser, local),
│   │                      the canonical queue and play tracking
│   ├── streaming/         provider registry, demo policy, media proxy
│   ├── canon/             identity, normalization and MusicBrainz-anchored canon
│   ├── static/            Web UI (index.html + app-shell.js + player.js + tokens.css)
│   └── p2p_app.py         the peer surface (own TLS, pinned to the node key)
├── MCP servers            assistant (48 tools) + a read-only postgres one,
│                          spawned by the agent CLI beside the backend
├── Desktop launcher       CustomTkinter; owns UPnP + DHT for P2P
│   └── p2p/               sync server, DHT, chat, NAT traversal, account identity,
│                          the shared sync walk both surfaces import
└── Cloudflare Workers     email-verification CA, signed invites, notary timestamps;
                           the network's one road to Last.fm (its key, its budget);
                           the mirror of the MusicBrainz dump
```

The backend serves plain HTTP on `0.0.0.0:8800` (LAN access from phones is
the primary workflow; `PROGRESS.md` § "HTTP on the LAN" is why there is no
TLS on it). PostgreSQL (`5432`) binds to loopback. The P2P DHT listens on
`19001` (UDP, and libtorrent's TCP on the same port), and the Docker peer
surface on `8801` is the one port meant to face the internet. Two LAN-only plain-HTTP helpers carry audio bytes to
devices that cannot sign a request: the media proxy (`8830`, launcher
`8832`) and the DLNA event listener (`8831`, launcher `8833`).

### Tech Stack

- **Python 3.11+**, **FastAPI** (async)
- **PostgreSQL 18 + pgvector** — vector similarity + relational data
- **SQLAlchemy** ORM + `psycopg2` for raw SQL / batch operations
- **Docker + Docker Compose** (WSL2 on Windows, native on macOS and on Linux)
- **CUDA or Apple MPS** for GPU work (CLAP embeddings, BGE-M3 text
  encoding); a CPU-only node analyses its own files' sound too, and takes the
  instruments from peers unless its owner switches them on
- **CLAP** (audio, 512-d) + **BGE-M3** (text, 1024-d) + **librosa** + AST/PaSST
- **MADLAD-400** on CTranslate2 int8 (CPU) — any-language → English query
  translation for the English-only CLAP text encoder
- **anthropic SDK**; Claude Code or OpenAI Codex CLI + MCP for the assistant
- **libtorrent** for the DHT
- **aiohttp + PyNaCl + miniupnpc** for the P2P layer
- **CustomTkinter** for the launcher; **Inno Setup** wraps it on Windows, a DMG on macOS

### Project Structure

```
sautium/
├── docker-compose.yml              # default (WSL2/Windows + NVIDIA GPU)
├── docker-compose.wsl.yml          # Windows, compose run from WSL
├── docker-compose.mac.yml          # Apple Silicon (CPU-only)
├── docker-compose.pi.yml           # Linux without an NVIDIA card: a Raspberry Pi 5, x86-64 (CPU-only)
├── .env.example                    # environment template
├── CLAUDE.md                       # project spec, conventions, security posture
├── PROGRESS.md                     # design decisions and lessons learned
├── P2P_NETWORK.md                  # P2P architecture and security model
├── backend/
│   ├── main.py                     # FastAPI entry point
│   ├── entrypoint.py               # Docker startup (waits for the database, model cache, uvicorn)
│   ├── p2p_app.py                  # the peer surface (TLS pinned to the node key)
│   ├── models.py                   # SQLAlchemy ORM models
│   ├── uuid_utils.py               # UUID v5 generators + normalization
│   ├── compare_key.py              # the key two spellings of a title or a genre are compared by (its SQL twin's source)
│   ├── discovery_engine.py         # the search engine (tools, sources, bridges)
│   ├── track_similarity.py         # the one "similar tracks" scorer (radio, Now Playing, Discovery)
│   ├── artist_kin.py               # our own similar artists, computed on the node (artist_kin)
│   ├── reread.py                   # the re-read of old tracks, at the owner's switch
│   ├── readings.py                 # python -m readings: key and tempo from another of the owner's nodes
│   ├── lastfm.py / covers.py       # enrichment (through the Last.fm Worker) + artist/album artwork
│   ├── lastfm_history.py           # the owner's Last.fm scrobble history import
│   ├── lastfm_scrobbles.py         # the listens' outbox to Last.fm, sent in batches at its lane's pace
│   ├── lb_dump_load.py             # ListenBrainz statistics loader
│   ├── audio_analysis.py           # librosa features + the instruments record
│   ├── ensemble_instruments.py     # AST + PaSST instrument tagger
│   ├── zero_shot.py                # moods, vocal score, danceability: derived in SQL from the segments
│   ├── notary.py / sign_audio.py   # sealing: author signature + Merkle timestamp
│   ├── hqplayer_client.py          # HQPlayer XML control client
│   ├── hqp_library.py              # an HQPlayer's own library as album variants
│   ├── auth_hmac.py / device_auth.py  # request signing, device tokens, boxed credential exchange
│   ├── assistant_prompt.py         # AI assistant system prompt + schema description
│   ├── backup.py / share.py        # node backup, share export/import, life merge
│   ├── gear_pairs.py / gear_advisor.py  # deterministic pair engine + upgrade advisor
│   ├── playback/                   # output backends + canonical queue + tracker
│   ├── streaming/                  # provider registry, demo policy, media proxy
│   ├── canon/                      # identity + MusicBrainz-anchored canonicalization
│   ├── providers/                  # pluggable LLM providers
│   ├── routers/                    # FastAPI route modules
│   └── static/                     # Web UI (vanilla HTML/CSS/JS, no build)
├── desktop/
│   ├── launcher.py                 # desktop launcher (CustomTkinter)
│   ├── home_network.py             # this machine's own addresses, the one the home network reaches, its watch
│   ├── windows_firewall.py         # the node's rules in Windows' firewall: read, made in one administrator's step
│   ├── node_identity.py            # Ed25519 identity + account (Argon2id, NFKC)
│   ├── sync_client.py              # import from remote + post-import classifiers
│   ├── node_backup.py              # the `.sbk` format (seed-keyed HKDF + XChaCha20-Poly1305)
│   ├── migrations/001_initial.sql  # canonical schema + numbered deltas
│   ├── installer/                  # Inno Setup script (build_windows.py compiles it)
│   ├── windows/, macos/            # first-run bootstraps of the two packages
│   └── p2p/                        # sync server, DHT, chat, NAT traversal
├── mcp/
│   ├── assistant_server.py         # MCP server (48 tools for the agent CLI)
│   ├── support_server.py           # support desk, reading tools (node text marked as data)
│   ├── support_act_server.py       # support desk, acting tools — a server of their own
│   └── support_desk.py             # what the two share: signed HTTP, node_text
├── worker/
│   ├── verify.js                   # Cloudflare Worker (email CA, invites, notary)
│   ├── lastfm.js                   # Cloudflare Worker: the network's Last.fm proxy
│   └── mirror.js                   # Cloudflare Worker: the MusicBrainz dump's mirror (R2)
├── docs/
│   ├── design/                     # POSITIONING, INFORMATION-ARCHITECTURE, BACKUP,
│   │                               # P2P-SYNC-INTEGRITY, HARDWARE-TIERS, GEAR-ADVISOR…
│   └── HQPLAYER_*.md               # HQPlayer integration + knowledge base
└── data/                           # bind mounts: model cache, node identity, dumps, backups, exports
                                    # (the database is the postgres-data volume)
```

### Development

```bash
# Logs
docker compose logs -f backend
docker compose logs -f postgres

# Restart backend after code / prompt / model changes (auto-reload is off in Docker)
docker restart sautium-backend

# Rebuild after dependency changes
docker compose up -d --build backend

# Stop everything (add -v to also drop the database volume — destructive)
docker compose down
```

### Tests

The suite is `tests/` and `backend/test_*.py`. What touches SQL runs on a
real PostgreSQL that `tests/conftest.py` fills from the migrations, never on
the node's.

Since 2026-12-26 GitHub's free runners run all of it at every push to `main`
or `suite/<name>` (`.github/workflows/suite.yml`), in the node's published
image: five jobs, about 8 minutes by the first run's figures; no pull
request, no secret. A fork whose Actions are on runs it on its own account.
A private repository pays for it: about 77 of its minutes a run.

```bash
# Which job runs what
python3 scripts/ci/suite.py plan --of 5

# Start a run of HEAD, and read what it came to: no sign-in, no token
python3 scripts/ci/remote.py push <remote> <name>
python3 scripts/ci/remote.py verdict <remote>
```

`scripts/ci/seconds.json`, how long each file takes, is what cuts the suite
in even parts: every run's `verdict` artifact holds a new one. Where a test
passes at home and fails there, look first for the machine it took for
granted: its kernel's name, a graphics card, a process or a folder's watch
that is slower to come or to go.

## Code map

The key modules, each with the document that holds its record (that doc's
§ Key modules says more).

| Module | What | Record |
|---|---|---|
| `desktop/macos_tools.py` + `scripts/macos-tools/` | a Mac's own ffmpeg, ffprobe and git: their build, their release, their install before the first clone | RELEASING |
| `desktop/vc_runtime.py` | Microsoft's C++ runtime beside PostgreSQL's programs and both interpreters on Windows: fetched from Microsoft by each node, unpacked, never run | PROGRESS |
| `desktop/proxies.py` | which addresses go by the system's proxy: none of this machine's or its network's | PROGRESS |
| `desktop/pg_path.py` | on Windows, the ASCII name of a folder for PostgreSQL's programs: the short one, or a junction | PROGRESS |
| `scripts/setup.py` (`./sautium`) + `desktop/machine_tier.py` | the console setup of a Linux Docker node; the one tier rule | NODE-RUNTIME |
| `backend/library_root.py` + `backend/mount_watch.py` | the library's folders and roots; disks plugged in | NODE-RUNTIME |
| `backend/library_watch.py` + `backend/file_stat.py` + `backend/scanner.py` | new music appears by itself; the folder rule of album identity | NODE-RUNTIME |
| `backend/left_out.py` + `backend/system_folders.py` + `backend/wavpack.py` | the files a scan met and did not add, and why; the folders a disk keeps for itself, never a scan's; the WavPack header mutagen refuses | DATABASE_ARCHITECTURE |
| `backend/not_analysed.py` | the files that get no analysis, and why; the reader's own number | DATABASE_ARCHITECTURE |
| `backend/library_counts.py` | the Library and Beyond your library screens' figures as state, counted at the library's word | INFORMATION-ARCHITECTURE |
| `scripts/host_agent.py` + `backend/host_channel.py` + `backend/routers/host.py` | the host agent of a Linux node, and the node's side | NODE-RUNTIME |
| `desktop/console_command.py` + `backend/static/auth.js` | every `./sautium …` a sentence says, by what the node is (routers/host.console_place) and with its folder or where to run it (auth.js: consoleCommand); what a node with no password is told beside its backups | NODE-RUNTIME |
| `desktop/node_stop.py` | the backend's stop ceiling every stop path shares (compose grace, console, host agent, launcher) and the words said while it waits for a pass's seam | PROGRESS |
| `desktop/agent_login.py` | headless sign-in of the agent CLIs; their pinned install | NODE-RUNTIME |
| `desktop/locks.py` + `desktop/lock_split.py` + `backend/ml_stack.py` | a launcher's packages from the release's lock: the core at its start, the model stack in the background and attached live | NODE-RUNTIME § A launcher's packages |
| `backend/model_cache.py` + `backend/translation.py` | the models: their pinned files, their loads, how long each stays | HARDWARE-TIERS § 7; NODE-RUNTIME § A model's file |
| `backend/agent_install.py` | Claude Code fetched on demand, checked against the lockfile | NODE-RUNTIME |
| `backend/assistant_queries.py` | catalog queries shared by both assistant tool surfaces | NODE-RUNTIME |
| `backend/musicbrainz.py` + `backend/mb_answers.py` + `backend/canon/confirm.py` | MusicBrainz by MBID, its kept answers, the canon's premises | DATABASE_ARCHITECTURE |
| `backend/mb_dump_load.py` + `backend/metabrainz_key.py` + `worker/mirror.js` | the MusicBrainz dump: its loader, MetaBrainz's signature of it, and the project's mirror | HARDWARE-TIERS § 7 |
| `backend/lb_dump_load.py` + `backend/dump_common.py` + `backend/dump_job.py` | the ListenBrainz statistics loader; the dumps' shared mechanics and job | DATABASE_ARCHITECTURE |
| `scripts/lb-tables.py` + `desktop/lb_tables.json` | ListenBrainz's dump made into the ready tables, and the package a release names | RELEASING § The listening statistics |
| `backend/play_stats.py` | `local_play_stats` derived from listens; "the same listen" | DATABASE_ARCHITECTURE |
| `backend/lastfm_history.py` + `backend/canon/scrobbles.py` | the Last.fm history import and the canon that places it | DATABASE_ARCHITECTURE |
| `backend/lastfm.py` + `backend/lastfm_scrobbles.py` + `worker/lastfm.js` | the node's one road to Last.fm, its outbox, and the network's Worker that holds the key | DATABASE_ARCHITECTURE § External services |
| `backend/artist_photo.py` + `backend/folder_pictures.py` + `backend/commons.py` | what an artist wears: the one order, the pictures in the owner's folders, Wikimedia Commons' list, pictures and credits | DATABASE_ARCHITECTURE § External services |
| `backend/track_similarity.py` | the one "similar tracks" scorer | DATABASE_ARCHITECTURE; PROGRESS § Radio and track similarity |
| `backend/artist_kin.py` | our own similar artists: the formula, the round, the readers' fragment | DATABASE_ARCHITECTURE § Our own similar artists |
| `backend/reread.py` | the features an older method made, read again at the owner's switch | HARDWARE-TIERS § 7 |
| `backend/readings.py` | `python -m readings`: the key and tempo another of the owner's nodes read from the same files | DATABASE_ARCHITECTURE |
| `backend/hqp_library.py` + `backend/playback/substitute.py` | an HQPlayer's own library as variants; a queue slot's way in | DATABASE_ARCHITECTURE |
| `backend/zero_shot.py` + `backend/zero_shot_labels/labels.json` | the zero-shot values as readers see them | DATABASE_ARCHITECTURE |
| `backend/streaming/demo.py` | the demo policy: one full listen, then none | PHANTOM-DISCOVERY § Streaming |
| `backend/device_auth.py` | device tokens, the account, the boxed credential channel | P2P_NETWORK |
| `desktop/password_strength.py` + `desktop/password_lists/` | the one password estimate | P2P_NETWORK |
| `desktop/node_identity.py` + `desktop/identity_birth.py` + `desktop/identity_file.py` | the identity: derivation, the key's making, the identity file | P2P_NETWORK |
| `backend/master_node.py` + `desktop/p2p/master_node.py` | the master's pins; the role each start decides | P2P_NETWORK |
| `backend/invite_tokens.py` | invite tokens and signed grants (mirrored in `desktop/p2p/`) | P2P_NETWORK |
| `desktop/mb_slice_client.py` | the MB slice requester's verification and import | P2P_NETWORK |
| `desktop/p2p/slice_trust.py` + `slice_checks.py` + `slice_rebuild.py` | slices from any author: trust, checks, rebuild | P2P_NETWORK |
| `desktop/p2p/mb_slice_cycle.py` + `desktop/p2p/slice_sources.py` | the MB slice cycle; the sources both slice families share | P2P_NETWORK |
| `desktop/p2p/lb_slice_queries.py` + `desktop/p2p/lb_slice_cycle.py` | the LB slice protocol and its cycle | P2P_NETWORK |
| `backend/notary.py` + `backend/sign_audio.py` | the sealing owner: sign at once, stamp in batches | P2P_NETWORK |
| `desktop/p2p/terms.py` + `desktop/p2p/TERMS.md` | the network's data terms: the text, its hash, the statement a lyric pull carries | P2P_NETWORK |
| `backend/withhold.py` | `python -m withhold`: the records this node does not serve | P2P_NETWORK |
| `desktop/p2p/wire.py` + `desktop/p2p/intake.py` | what a node takes of a peer's word: the rules for a time, a text, a body; how much a run takes | P2P_NETWORK |
| `desktop/p2p/upnp_service.py` + `desktop/p2p/lan_address.py` | the router's mapping of the peer port, and the LAN address it follows | P2P_NETWORK |
| `desktop/portmap.py` | a bridge-networked node's peer port mapped from its host (`map --keep`: the same keeper) | P2P_NETWORK, NODE-RUNTIME |
| `desktop/p2p/chat_client.py` | the client half of chat, on both runtimes | P2P_NETWORK |
| `desktop/p2p/node_hints.py` | the capability directory: what a node reads, when it lists itself | P2P_NETWORK |
| `desktop/p2p/diag_worker.py` + `backend/diag_node.py` | support diagnostics on a node | P2P_NETWORK |
| `backend/backup_job.py` + `backend/routers/backup.py` | the Web UI's "Back up now" | BACKUP |
| `desktop/node_backup.py` | the `.sbk` format; the `pg_dump`/`pg_restore` drivers | BACKUP |
| `backend/backup.py` | `python -m backup`: create, inspect, restore, export, import, merge | BACKUP |
| `backend/share.py` | share export and import | BACKUP |
| `backend/life_merge.py` | the merge of one's own life data | BACKUP |
| `desktop/release_images.py` + `desktop/release_images.json` | the node image a release names | RELEASING |
| `desktop/one_launcher.py` | one launcher a data folder: the lock, the window brought forward | PROGRESS § One launcher |
| `scripts/ci/` + `.github/workflows/suite.yml` | the whole test suite on GitHub's runners: its cut, its verdict, the helper that starts and reads a run | this file, § Tests |
| `desktop/release_verify.py` + `desktop/updater.py` + `scripts/release.py` | signed releases and the release chain | RELEASING |
