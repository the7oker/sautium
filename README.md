# Sautium

Sautium is a self-hosted music companion for the collection you own: a
library interface over your own files, search by sound, mood or lyrics, an
assistant that knows what you have, and HQPlayer driven from your phone with
its filters measured on your machine, and every other output in the house —
DLNA renderers, the browser, and in the desktop app the computer's own sound
card. It runs on your machine, trades signed audio analysis with a network of
collectors (what else leaves the machine is listed below), and is
source-available under the PolyForm Noncommercial 1.0.0 licence — free for
personal use.

<p>
  <img src="docs/screenshots/home.png" width="190" alt="Home: favourite artists, recommendations and new albums">
  <img src="docs/screenshots/now-playing.png" width="190" alt="Now Playing: a lossless track with its key, tempo, energy and similar tracks">
  <img src="docs/screenshots/hqplayer.png" width="190" alt="The HQPlayer screen: the output's mode and rate, and the filter playing">
  <img src="docs/screenshots/discovery.png" width="190" alt="Discovery: a search by sound for melancholic piano at night">
</p>

<sub>Home, Now Playing, HQPlayer and a search by sound, on a demo library of
Creative Commons albums (credits in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md#screenshots)).</sub>

**Public beta since 2026-09-21** — installers for Windows and macOS, a console
setup for Linux and the Raspberry Pi, Docker for the rest. One maintainer;
every release is signed.

Website and guides: https://sautium.net · Downloads: https://sautium.net/download

## Features

- **Audio content analysis** — 512-d CLAP audio embeddings (`laion/clap-htsat-unfused`)
  on GPU — a mean over 10 s segments, the segments kept for ranking — plus
  librosa DSP features (tempo, key and mode, energy, brightness, dynamic
  range) and an AST + PaSST ensemble for multi-label instrument tagging.
- **Hybrid semantic search** — one engine composes heterogeneous signals per
  query: CLAP text→audio, 1024-d multilingual text embeddings (BGE-M3) over
  bios and lyrics, trigram identity matching across scripts, and binary gates
  (vocalist, gender, energy, instruments, genre…). Each source is normalized
  against calibrated bounds rather than rank-fused, so magnitude survives, and
  owned files and phantom rows are corpus layers of the same query.
- **AI assistant** — natural-language music discovery through an agent CLI
  (Claude Code or OpenAI Codex, selectable) driving two MCP servers: Sautium's
  own (48 tools — search, playback, queue, HQPlayer DSP and its filters and
  modulators, gear, dump control)
  and a read-only PostgreSQL one, instead of a custom RAG pipeline. Pluggable
  LLM providers for the non-agent paths (Claude API, OpenAI,
  OpenAI-compatible endpoints).
- **Metadata enrichment** — Last.fm bios, tags, similar artists and genre
  descriptions in normalized tables (node-local: Last.fm's terms don't allow
  redistributing its answers); ListenBrainz listening statistics made from the
  public CC0 dump, whole on a dump node or as signed per-artist slices over
  P2P; an optional local MusicBrainz dump as the canonicalization spine;
  bio-derived classifiers (gender, vocalist). Idempotent and incremental.
- **Artist photos, yours first** — a photo you set, a picture in your own
  folders named after the artist (or `artist.jpg`), else one from Wikimedia
  Commons with its author and licence credited, else the sleeve of the
  artist's best-known album.
- **Your Last.fm history, imported** — connecting Last.fm reads the
  account's newest 5,000 scrobbles into the node (ListenBrainz can bring the
  older ones) and places each on a canonical track,
  so Favourite artists, Listening history and Recommendations start from
  the listener's own years rather than from nothing. Other nodes never get
  it as a history; the assistant can read it, as any listen.
- **Audio outputs** — one canonical queue behind an output picker:
  **HQPlayer** (XML control over TCP 4321 — on this machine, or a Desktop or
  HQPlayer Embedded on another machine on the LAN; found by the network
  scan, fed by path here and streamed from the node anywhere else; transport,
  DSP filter/shaper selection, matrix profiles; convolution and parametric-EQ
  preset generation through the assistant), **DLNA** renderers, the
  **browser** itself, and the host's local sound device (the Windows and macOS installs; a node in Docker has none). An album's copy in the library of an HQPlayer on
  another machine joins the catalogue as one more variant of that album, and
  plays natively when that HQPlayer is the output. Play tracking
  (`listening_history` + Last.fm scrobbling) lives in the backend and is
  keyed on the track UUID, so a streamed track counts like an owned file.
- **Music beyond the library** — artists, albums and tracklists the node does
  not own are minted as phantom rows and play through the demo channel: one
  full listen per track, then it does not stream again. A bring-your-own
  lossless provider plugs into the same registry.
- **Radio and similar tracks** — the Radio toggle on Now Playing starts a
  station from the track that is playing, and the station drifts: each
  refill is seeded from what plays at that moment, is the owner's own files —
  mixed with a few streamed tracks, each played whole, while the switch
  "Radio and Play similar" in Beyond your library is on (off by default since
  2026-11-22) — and never repeats a track. One scorer ranks every
  "similar" — radio, the Now Playing shelf, Discovery's "Similar to now
  playing" and the assistant's `play_similar`: CLAP segment matching (for
  each 10 s window of the seed, the candidate's best window) plus the
  overlap of the two artists' Last.fm tags, over candidates recalled from
  the nearest tracks and from the seed artist's kin. See `PROGRESS.md`
  § "Radio and track similarity".
- **Web UI** — phone-first vanilla HTML/CSS/JS (no build step, no framework)
  served by FastAPI, with a tokens-based design system and SSE-driven player.
- **Serverless P2P network** — share sealed audio analysis (CLAP segments,
  audio features) and the canon layer over a libtorrent DHT — never what
  Last.fm answered; deterministic identity (Argon2id → Ed25519); E2E
  encrypted chat (NaCl Box); relays for nodes behind hostile NAT, carry
  (push-seeding analysis nobody asked for yet), and signed MusicBrainz /
  ListenBrainz slices instead of every node holding a 26 GB dump. See
  `P2P_NETWORK.md`.
- **Desktop launcher** — CustomTkinter app that manages the backend, P2P
  layer and account; ships as a Windows installer and a macOS bundle, both
  carriers for a git clone that updates itself from signed releases.
- **Gear advisor** — the audio chain as data: researched specs and community
  sentiment per component, a deterministic pair engine (impedance, SPL
  headroom, damping, gain staging) and an upgrade advisor that diagnoses
  where the chain has measurably plateaued. Verdicts carry provenance; nothing
  is averaged into a score. See `docs/design/GEAR-ADVISOR.md`.
- **Node backup and restore** — one encrypted `.sbk` file per node (the
  database without the MusicBrainz and ListenBrainz layers, plus the
  identity documents),
  keyed on the node's own identity seed (HKDF) and streamed through chunked
  XChaCha20-Poly1305: a node that holds the identity opens it, with no
  password. The identity itself travels as its identity file (the key, its
  certificate and proof, an optional passphrase). The launcher writes and
  restores it (Settings & Tools › Backup & Restore; the setup wizard restores too); a
  Docker node uses `python -m backup create|restore`. The same place exports
  the node's sealed records for another collector (`python -m backup export`)
  and merges theirs through the P2P sync gate (`import`, adding their albums
  or enriching only what you have). Two machines, one account: "Merge from
  backup…" (`python -m backup merge`) unions your listening history,
  friends, chats and gear out of the other machine's backup, keyed so a
  second merge changes nothing. See `docs/design/BACKUP.md`.

## Install

**Windows and macOS.** Download the installer from https://sautium.net/download (or
[GitHub Releases](https://github.com/the7oker/sautium/releases)). The macOS disk images, for Apple Silicon and
Intel, are signed and notarised. The Windows installer is not signed, so SmartScreen warns at its first start:
choose **More info → Run anyway** ([why](https://sautium.net/guides/unsigned-installers/)). The first start
fetches the newest signed release; the setup wizard then creates your account and the database, and the
launcher's **Add Music Folder** and **Open Web UI** take it from there.

**Linux** (x86-64, or a 64-bit Arm board such as a Raspberry Pi 5). With Docker Engine 25 and Compose 2.24 or
later:

```bash
git clone https://github.com/the7oker/sautium.git && cd sautium && ./sautium
```

The console setup checks the machine, writes `.env`, downloads the node's image the release names (or builds
it), installs the host agent that
moves the node to signed releases, starts it, and prints its address with the setup code and a QR. It asks for
the folder your music is in; name it later, or another, with `./sautium --music /path/to/your/music`. Then add the
folder in the Web UI: **More → Library → Add a folder**. A machine with
little memory, whose Docker data lies on a memory card or a USB stick, or with under 25 GB free for it, becomes a
**Nano** node, which analyses
nothing itself and takes sound features from other nodes. It
never runs `sudo`: a step that needs root is printed for you to paste. Its other commands: `./sautium status`,
`pair`, `roots`, `identity export|import`, `hqplayer`, `update`, `remove` — each run in the folder the clone
made (`cd ~/sautium` first where you cloned in your home folder: from the home folder itself `./sautium` names
that folder, and the shell answers "Is a directory"). The Web UI says each with its folder where the host agent
runs.

**Docker by hand** (Windows with WSL and an NVIDIA card, a Linux GPU box, a Mac):
[docs/DOCKER.md](docs/DOCKER.md).

**Updates.** An installed app, and a Linux node with its host agent, move only to a signed release that
verifies against the keys they already trust; a push to `main` reaches none of them. A node set up by hand is
moved by you, to a signed release too:
[docs/DOCKER.md › Updating a node set up by hand](docs/DOCKER.md#updating-a-node-set-up-by-hand).

**Checking a download.** Each release publishes `SHA256SUMS.txt` and its
signature by the release key, `SHA256SUMS.txt.sig`. Save this line as
`release_signers` (it is also `desktop/release_signers` in the repository,
and on the site's download page):

    release namespaces="git,sautium-file" sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAINFPSGUPTG3nUxaoM63ZGdZq/mwg4XMbkS8AEaXhD1wiAAAAE3NzaDpzYXV0aXVtLXJlbGVhc2U=

Then, beside the downloaded files (on Windows in `cmd`):

    ssh-keygen -Y verify -f release_signers -I release -n sautium-file -s SHA256SUMS.txt.sig < SHA256SUMS.txt

It answers `Good "sautium-file" signature for release`, and
`sha256sum -c SHA256SUMS.txt --ignore-missing` then checks the installer
itself (`docs/RELEASING.md` § The installers' checksums).

## Requirements

The app detects the tier itself at every start (`docs/design/HARDWARE-TIERS.md`)
— there is nothing to choose. Nano is chosen by the console setup of a Linux
node from the machine it is born on (`./sautium setup --preset full` changes
it, with the last step in More › This machine › AI models › Turn on). A tier
decides what the node computes locally, never what it stores or plays.

| Tier | Machine | What you get |
|---|---|---|
| **Nano** | A small board or a machine with under 8 GB of memory, or one whose Docker data sits on a microSD card or a USB stick, or that has under 25 GB free for it — Linux with Docker | Library, player, HQPlayer, DLNA and the browser, search by names and titles, the assistant, the network. Nothing is analysed here and no AI model runs: sound features come from other Sautium nodes, for radio and similar tracks; search by sound is off. |

| | Lite | Standard | Curator |
|---|---|---|---|
| CPU | x86-64 with AVX2, 4 cores, any Apple Silicon, or a 64-bit Arm board such as a Raspberry Pi 5 (Docker) | 6+ cores | 8+ cores |
| RAM | 8 GB | 16 GB | 32 GB (Mac: 24 GB unified) |
| Disk | 25 GB free, SSD | 40 GB free, SSD | 100 GB+ free, NVMe |
| GPU | none | NVIDIA ≥ 6 GB (Turing or newer) or Apple Silicon with 16 GB | NVIDIA ≥ 8 GB (Ampere or newer) or an M-Pro-class Mac |
| What you get | Library, every output, enrichment, the peer network and chat, text and sound search (the first sound query warms the encoder for 1–3 min), similarity and radio over your own files' sound analysis (about a day per 5 000 tracks on a Raspberry Pi 5). Instrument recognition is off by default — it arrives from the network — and is yours to switch on, with this machine's estimate beside the switch. | Everything; analysing a large library is an overnight job; instrument recognition on by default, yours to switch off. | Everything, in hours to a day; serves analysis and catalogue slices to peers. |

The tier is detected automatically. On Windows and macOS the app opens after
its core (under 1 GB, a few minutes); the AI models and the stack that runs them, ~3–9 GB by
machine, then install in the background (none on a Nano node); the optional MusicBrainz catalogue adds ~26 GB (not
offered under 8 GB of memory, or with the database on a memory card or a USB stick). On Windows and macOS a computer
with under 8 GB of memory is set up with the AI models off; you can turn them on later in More › This machine.
Audio analysis and sound search stay off on an Intel Mac. Library, player, streaming and text search work.
Not supported: a hard disk instead of an SSD for the full node, 32-bit systems.

On a hard disk the models' cold loads take minutes even on a fast one; the
database grows by about 3 GB per 10,000 analysed tracks.

## What leaves your machine

Your audio files stay on the node. So do their paths, your listening history and your friends' chats, except as a
line below says. What leaves, and where:

- **Your AI provider** — with an assistant set up, the most of all. Your questions go there, and what the assistant
  looks up to answer them. It can read the catalogue, the paths of your files and folders, your listening history,
  the lyrics your node fetched, what Last.fm answered, your gear and your notes on it, HQPlayer's settings and
  measurements, and which tracks you auditioned. It cannot read a key, a password, a friend, a message or another
  conversation. Nothing goes until you set up a provider: a sign-in, a key, or a service of your own.
  **AI canonization** sends what the matcher could not settle: an artist's name with some of his album and track
  titles, genres and one folder path below the library folder; an album's title, artist, year, folder paths below
  the library folder, and its tracks' titles and lengths. It is on by default with a Claude Code sign-in, off with
  an API key until you switch it on, in **More → AI assistant**; with Codex chosen it goes through Claude Code or an
  Anthropic key, and only while Claude Code is signed in.
  **A mix's name**: when a queue that is not one album, track or radio ends or is replaced, the artists and titles of up
  to 30 of its tracks go there, for the name in Listening history. It has no switch.
  **Gear research** sends Anthropic (through Claude Code or an Anthropic key, whichever provider you chose, or none) the
  brand, model and kind of a device in **More → My gear** that the catalogue does not know, and the web is searched for
  it; a headphone or an in-ear you add as wanted goes together with each amplifier and player you own. It has no switch
  either.
- **The public BitTorrent DHT** — nodes find each other through it. Whatever **P2P sharing** says, a node's address is
  announced there, until it finds that it cannot be reached, under the network's key and one derived from its invite
  code, so friends and peers find it, and anyone can look it up; under the key of each dump it holds only while it
  passes on, and under the relay key only while **Relay for others** (**More → Network**) is on. The Web UI has no
  switch for it.
- **Other collectors' nodes** — the signed audio analysis your node holds, its own and what it took from others. With
  each record go the track's id (made from its artist and title), its MusicBrainz recording id, its length, its
  acoustic fingerprint, whether the file was lossless, and the notary's stamp with a coded form of the address it was
  sent from; no title, album, year, genre or file format. Then the MusicBrainz and ListenBrainz slices it passes on;
  once you accept the network's terms, the signed lyric vectors of its tracks too — numbers a search compares, never
  the words, which every node fetches for itself. What your node asks for and passes on tells peers which artists it
  holds, plays and looks up. Switch: **P2P sharing**, in **More → Network**.
- **The maintainer's node** — event reports, on by default on every node: the node started (build, OS,
  hardware tier, GPU, the AI provider and model and whether they are signed in, the CLI versions, among other
  facts about the machine and the node); a service, the assistant's sign-in or its answer, a sync, an update or a
  database step failed or changed, or another node was caught passing on wrong data, with the error's text; and, once
  each, when the node got its first music folder, finished its first scan (and whether it found any music files) and
  played its first track — nothing about your music, files or listening beyond those three moments. On a signed
  request it answers facts about the node (system, settings, network, jobs, events); your assistant
  conversations, logs and playback traces go only if you tick them on that request. Switch: **Share
  diagnostics with support**, in **More → Support**.
- **The maintainer's Cloudflare Workers** — your node's public key for its birth certificate, timestamps for the
  hash roots it signs, and, if your node is reachable, a directory entry with its address so newcomers find a first
  peer. Of each certificate and stamp the Worker keeps the key, the time, the network, for a certificate the country,
  and codes made from the address, for 90 days; the certificate and the stamp themselves, and how much of its
  allowance of stamps a key has left, for good. When you add a friend by a plain invite code, both codes
  and your node's key, for 30 days, so that they can add you back. Your email and email invitations only if you
  verify an address; the mails go out through Resend, a mail service, which sees their addresses and text and tells
  the Worker when one came back or was marked as spam. So that such mail stops, the Worker keeps for each, for seven
  days, codes made from your key, your network's address and the address it went to, and those of a key and a network
  whose mail came back until they can send again, a week at most. Messages
  for the Support contact while it is offline.
  And every request to Last.fm: your node's address and key, the artist or tag asked, and, once you
  connect Last.fm, your account's session key, each play you scrobble, the now-playing if you turn it on, and
  your newest listens as your node imports them. It keeps no record of which node asked for what — only counts
  per key over 32 days, the network's per lane and day, per address over seconds and, for a day, how many nodes
  connected Last.fm from one address (under a keyed hash, not the address itself), for each node's share and its
  limits — and Last.fm's answers for up to 30 days, tied to no node, with the day each was last asked;
  session keys, plays and listens pass through and are never kept or logged. What it tells a node of the others
  is in that node's share — the level their counts leave it and, once the node has spent its share, the first
  day one of their 32 days ends that would give it more — and in an answer it kept: that the artist or tag was
  asked before, and on which day; never whose.
  And the offline MusicBrainz catalogue, if you download it or leave its automatic update on (**More → Offline
  databases**): the project's copy of it lies there, so that it takes minutes, not hours. The request carries nothing
  of your node but the address it comes from, which is counted for a minute against misuse and kept nowhere; who
  downloaded is not recorded. Where the copy cannot be had, your node asks MetaBrainz's own server, which sees your
  address as any website does.
  Cloudflare processes it all as the maintainer's processor, also outside the EEA, under its
  data-processing addendum (the EU's standard contractual clauses and the Data Privacy Framework). Why: to
  serve Last.fm's data within Last.fm's limits under one key, and your plays because you connected your account.
  Switches: **Background enrichment**, in **More → This machine**, for what is asked ahead, **Scrobbling**
  (Profile) for your plays; anything else about it, ask the maintainer (Getting help, below).
- **Metadata services**, by name (artist, album or track title) or by id — Last.fm, through the Worker above
  (biographies, tags, similar artists, seen by Last.fm with the Worker's address, not yours; your plays under
  your account only once you connect it and keep **Scrobbling** on — sent in batches, at once when 50 wait and
  otherwise within hours of a pause or stop (13 at most while this node's share of the network's scrobbles lasts;
  a play Last.fm refuses waits longer, set aside so the plays after it go, and one it refuses on its own is
  dropped), and a play left unsent for two weeks — Scrobbling off, the account to connect again, the road closed,
  the share spent — dropped, as Last.fm takes none older; switch it off in **Profile**, which sends nothing from
  then on and what waits once it is on again, and take the access back at last.fm/settings/applications),
  ListenBrainz (your plays only once you connect it and switch **Submit listens** on), MusicBrainz, Cover Art
  Archive (covers your files lack, covers of albums you do not own, and one in place of a missing artist photo),
  Wikimedia Commons (artist photos: the node fetches the picture of an artist you look at, once; which
  artist has one it knows from a list it downloads whole, from this project's GitHub) and LRCLIB (the lyrics of
  each track you play, by its title, artist, album and length — of every track in your library once you switch
  **Lyrics for the whole library** on, in **More → Library**). The MusicBrainz dump and the ListenBrainz listening
  statistics, ready tables from this project's GitHub, are offered by the desktop app's setup wizard,
  ticked when the disk has room (untick them to skip), and on any node in **More → Offline databases**.
- **Beyond your library** — music you do not own plays through the demo channel, YouTube, a Google service: one full
  listen a track, then it does not stream again. Opening the page of an album you do not own already searches YouTube
  for its tracks by artist and title, before you press play; radio asks it too, while **Radio and Play similar** is on.
  On by default (off on a Nano node); its switch, **Discover new**, in **More → Beyond your library**, stops all of it.
- **Where the software comes from** — GitHub (signed releases, asked for at each start of the desktop app; the first
  start's seed bundle; the audio tools; yt-dlp), Hugging Face (the models, downloaded once), PyPI, and on Windows
  python.org, enterprisedb.com, visualstudio.microsoft.com and pytorch.org; npm for Claude Code and Codex, and
  nodejs.org for the Node.js they run on; on a Docker node, Docker Hub; spinorama.org for the loudspeaker registry
  at **Check for Updates**.

Every destination with its switch: https://sautium.net/privacy/

## Security

- Sautium is a home appliance on your LAN. The Web UI (port 18000 in the desktop app, 8800 on a Docker node)
  answers on your network and is never
  forwarded to the internet; every request is signed with the device's token, earned once with your password or
  a pairing code.
- The Web UI is plain HTTP: the sign-in and every secret you type travel in a sealed box to a key your node's
  identity signs, and the browser pins that identity at its first sign-in.
- The peer port is the only one meant for the internet: TLS pinned to the node's key, and signed requests.
- Releases are signed tags; an installed node moves only to one that verifies against the keys it already
  trusts.
- The model, its surfaces and its accepted limits: [SECURITY.md](SECURITY.md). Check the tree yourself:
  [docs/AUDIT.md](docs/AUDIT.md). Report a vulnerability privately (Security → Report a vulnerability), never in
  a public issue.

## Getting help

- **In the app:** the contact **Sautium** in **Friends** is the maintainer's node; the chat is end-to-end
  encrypted.
- **Bugs and requests:** [GitHub issues](https://github.com/the7oker/sautium/issues).
- **Security:** private vulnerability reporting ([SECURITY.md](SECURITY.md)), never a public issue.
- **Contributions:** Pull requests are not taken for now: one maintainer, and the licence would need a contributor agreement.
  Issues are welcome.

## Documentation

Every document, by reader: [docs/README.md](docs/README.md).

## License

[PolyForm Noncommercial License 1.0.0](LICENSE) — free for noncommercial use.
The HQPlayer atlas's data in `backend/hqp_atlas.json` is CC BY 4.0, its
quotations under their sources' terms
([HQPlayer integration § The atlas](docs/HQPLAYER_INTEGRATION.md)).

## Acknowledgments

- **LAION** for the CLAP model
- **BAAI** for BGE-M3
- **Google** for MADLAD-400, the translation model behind non-English queries
- **Anthropic** for Claude and Claude Code
- **MetaBrainz** for MusicBrainz, ListenBrainz and the Cover Art Archive
- **pgvector** for efficient vector search in PostgreSQL
- **libtorrent** for the DHT layer

Full attribution, including every service and its terms, is in
`THIRD_PARTY_NOTICES.md`.
