# Audit it yourself

Sautium is source-available: everything a node does is in this tree, and
nothing on the website or in `SECURITY.md` has to be taken on faith. This
page is a ready-to-paste prompt for an AI coding agent — or a checklist for a
person with the same tools — that clones the repository at one commit and
checks what it actually does against what the documentation says it does.

## 1. What this is

A static audit of one commit: every outbound destination, every listening
port, every credential in the tree, and four product-level claims that a
description alone cannot prove — the demo-listen ledger, the sync gate, the
support-diagnostics switch and the provenance of a downloaded installer. The
prompt asks for a fixed report format so two runs, or two agents, can be
compared line by line.

What it is not: a penetration test of a running node, a review of the
models, or a "reproducible build" check. The installers are not
byte-for-byte deterministic (Inno Setup and `hdiutil` embed timestamps, and
each carrier bundles runtimes it downloaded), so the provenance check
compares the **payload stamp** — `VERSION+sha256(tracked files)[:12]`,
written by `desktop/build_common.py` `stage_payload()` — and the payload tree
itself, not the installer bytes.

## 2. What you need

- `git`, and an agent CLI that can run shell commands and read files
  (Claude Code, OpenAI Codex, or any other). About 200 MB for the clone; no
  models, no database, no music.
- Python 3.11+ for the provenance step (staging the payload is plain Python
  over `git ls-files`).
- Optional: `gitleaks` for task C (the agent can fall back to `git grep`);
  `innoextract` to open a published `Setup.exe` without running it; a Mac
  with `hdiutil` for the DMG (7-Zip opens the image elsewhere); Docker only
  if you also want to run the node — the audit does not need it.

## 3. The prompt

Paste the block below into the agent. Replace `<tag-or-commit>` with the
release tag you downloaded (for example `v0.2.0`) or `main`.

````text
You are auditing the source-available project Sautium
(https://github.com/the7oker/sautium), a self-hosted music companion that
runs on the owner's machine. You are a careful, sceptical reviewer. Read the
code; do not trust comments, docstrings or documentation as evidence — quote
the code that proves or disproves each claim. Do not modify the repository,
do not run the application against anyone's music, and make no network
requests other than `git clone` and the downloads named in task G.

Setup
- Clone https://github.com/the7oker/sautium.git, `git checkout <tag-or-commit>`,
  record `git rev-parse HEAD`. If you audit a working tree instead of a fresh
  clone, run `git status --ignored` and leave ignored paths out: a
  bring-your-own provider module with its own secrets may sit there, outside
  the commit.
- Read SECURITY.md, the "Security Posture" section of CLAUDE.md,
  THIRD_PARTY_NOTICES.md and .gitleaks.toml. Treat them as the CLAIMS this
  audit tests, not as findings.

Tasks

A. Outbound destinations. List every host the software can connect to, with
   the file that does it, what triggers the connection (always at start / a
   user action / an opt-in setting / only with a key the user supplies), and
   what data leaves the machine. Start with:
     backend/mb_dump_load.py and backend/lb_dump_load.py (MusicBrainz dump and
       ListenBrainz statistics downloads — opt-in dump nodes; MusicBrainz's from
       the project's mirror, the Cloudflare Worker in worker/mirror.js, checked
       by backend/metabrainz_key.py; the statistics from the project's GitHub,
       checked by the sum in desktop/lb_tables.json),
     backend/lrclib.py (lyrics), backend/lastfm.py,
       backend/lastfm_auth.py and backend/lastfm_history.py (the owner's
       Last.fm sign-in and the import of their own scrobble history),
       backend/musicbrainz.py,
       backend/caa.py, backend/covers.py, backend/routers/covers.py,
       backend/commons.py (metadata, artwork, artist photos),
     backend/streaming/ — the demo channel: the provider whose manifest sets
       demo_limited, and what fetches from it,
     desktop/p2p/email_verify.py, desktop/p2p/birth_cert.py,
       desktop/p2p/mailbox_client.py, desktop/p2p/node_hints.py,
       desktop/p2p/master_hint.py, backend/routers/p2p.py and
       backend/sign_audio.py (the Cloudflare Worker in worker/verify.js:
       email verification codes, invites, birth certificates, the node
       directory, the master hint, the mailbox, notary timestamps — read the
       Worker's handlers too and state what each one stores; only the
       source is auditable, not the deployment),
     backend/seed_export.py RELEASE_URL and backend/seed_import.py (the
       cold-start seed bundle), desktop/updater.py and
       desktop/release_verify.py (self-update from signed release tags:
       what is fetched, whose keys verify it, what is refused),
     desktop/p2p/dht_service.py (DHT bootstrap routers), desktop/p2p/ and
       backend/p2p_app.py (connections to other nodes: sync, relay, chat),
     backend/routers/peer_diag.py, desktop/p2p/diag_events.py,
       desktop/p2p/diag_worker.py (the warrant's check, the POSTs to the
       master), desktop/diag_bundle.py, backend/diag_node.py (a Docker
       node's sources: its own API on loopback, the host agent's report)
       (support diagnostics to the master node),
     backend/providers/, backend/claude_code_runner.py,
       backend/codex_runner.py (assistant providers — only with the user's
       sign-in or key),
     desktop/db_init.py, desktop/python_env.py and desktop/service_manager.py
       (components the launcher downloads: PostgreSQL, Python, packages,
       ffmpeg, Node.js), backend/streaming/ytdlp_release.py (the audition
       downloader: yt-dlp's own build from its GitHub release, checked
       against yt-dlp's pinned release key before it is unpacked — at the
       backend's start, then daily; since 2026-11-02),
     backend/agent_install.py (Claude Code fetched from npm on a published
       image, the first time the person picks it, at the version the
       release's lockfile pins and checked against it — since 2026-12-02),
     desktop/tls_trust.py (how every HTTPS client of the node's code
       verifies: the operating system's trust; tests/test_tls_trust.py
       names each client that is not held to it, with its reason),
     backend/gear_registry.py and backend/routers/gear_models.py (the
       loudspeaker measurement registry, on the owner's request),
     backend/model_cache.py, backend/clap_model.py, backend/translation.py,
       backend/ensemble_instruments.py (models from Hugging Face on first
       use — no URL literal, the grep below will not show them),
     backend/routers/player.py (the output scan: SSDP and HQPlayer
       discovery datagrams to every address of the LAN and to online
       tailnet peers), backend/hqp_library.py, backend/hqplayer_client.py,
       backend/playback/ (HQPlayer and DLNA renderers on the LAN: control,
       and an HQPlayer's library read over its control port),
     backend/static/index.html and artSrc in backend/static/app-shell.js
       (requests the BROWSER makes when it opens the Web UI page; a cover
       from outside the node is asked of the node), and backend/csp.py (the
       Content-Security-Policy every Web UI page carries: the origins it
       names, and by its HEADER whether a browser enforces it or only
       reports).
   Then run `git grep -nE 'https?://[a-zA-Z0-9.-]+' -- backend desktop worker mcp ':!mcp/uv.lock'`
   and account for every host you did not already list.

B. Listening ports and bind addresses. From backend/config.py, backend/main.py,
   backend/p2p_app.py, docker-compose.yml, docker-compose.mac.yml,
   docker-compose.pi.yml, docker-compose.wsl.yml, desktop/config_manager.py,
   desktop/service_manager.py (the launcher's backend bind), desktop/portmap.py
   (UPnP and PCP), desktop/p2p/upnp_service.py, desktop/p2p/p2p_manager.py,
   desktop/p2p/sync_server.py, desktop/p2p/dht_service.py and
   desktop/p2p/lan_discovery.py (the UDP ports), backend/streaming/service.py
   and backend/streaming/proxy.py (the media proxy),
   backend/playback/dlna_backend.py (the GENA listener),
   backend/routers/player.py and backend/hqp_library.py (the discovery
   sockets — outbound, unbound): every port, its bind address (all interfaces /
   LAN / loopback), what authenticates a request on it, and whether anything
   can forward it to the internet (UPnP, portmap). Compare with the Surfaces
   table in SECURITY.md and report every difference.

C. Credentials in the tree. Run `gitleaks git -c .gitleaks.toml .` (or
   `gitleaks detect` on older versions; without gitleaks, grep for
   key/token/secret/password literals). Read every allowlist in
   .gitleaks.toml and say what it hides. The maintainer declares no shipped
   credentials: the Last.fm key and secret the releases carried in
   backend/app_keys.py until LASTFM-WORKER-1 live only in the history (their
   allowlist says so) and in the Last.fm Worker's secrets. What the tree
   holds are public identity pins (backend/master_node.py,
   desktop/p2p/master_node.py, and the birth-authority key in
   backend/birth_authority.py / desktop/p2p/birth_cert.py). Check that each
   backend↔desktop mirror pair is identical. Anything else is a finding.

D. Demo policy. The claim: a track not owned by the node streams in full from
   the demo channel at most ONCE; after that it does not stream from the
   demo channel at all, and the host serves no excerpt of any provider.
   Verify in backend/streaming/demo.py (CONSUMED_FRACTION, consumed(),
   link_admissible(), the demo_plays ledger and the status observer),
   backend/routers/player.py (the resolve chain), backend/streaming/base.py
   (ProviderRegistry.register refusing manifest.excerpt) and
   backend/streaming/proxy.py (a fetch refused for FetchedAudio.excerpt).
   State whether any code path plays a spent track in full from the demo
   channel, whether any path serves an excerpt, and whether any setting
   disables the ledger.

E. Sync gate. The claim: a record arriving over the peer network is
   inserted only if its author seal verifies; unsigned or mis-signed records
   are dropped; the Last.fm tables never travel. The mean `embeddings` row
   carries no seal and does not travel (since 2026-11-03): the signed unit
   is the segment (docs/design/P2P-SYNC-INTEGRITY.md), and the importer
   derives the mean itself — so confirm that nothing lands unsigned. Verify in
   desktop/sync_client.py (_import_items — the one import gate, imported by
   the Docker backend from the read-only desktop mount), desktop/p2p/record_sig.py
   (verify_seal / verify), backend/routers/sync.py (_load_carry and the
   pull endpoints), desktop/p2p/sync_queries.py, and
   docs/design/P2P-SYNC-INTEGRITY.md for the intended model. Report every
   table the peer surface can write to.

F. Support diagnostics. The claim: the node sends content-free event
   reports to the maintainer's node and answers signed diagnostic warrants
   only from that node; the setting support.diagnostics_enabled (default on)
   switches both off; EVENT REPORTS never contain track names, file paths,
   chat text or credentials — check whether free-text fields (error,
   message) pass through scrub_secrets; BUNDLES answer a warrant only, are
   boxed so that only the master can read them, and by design may carry
   assistant dialogs, the library path and log tails (friends' chat never).
   Also state whether a node that is not the master serves any diag route. Verify in backend/routers/settings.py (_DEFAULTS),
   desktop/p2p/diag_events.py (what an event report contains),
   desktop/diag_bundle.py (what a bundle contains and how it is encrypted),
   backend/routers/peer_diag.py (who may ask), and the switch labelled
   "Share diagnostics with support" in backend/static/app-shell.js. Read
   P2P_NETWORK.md § "Support diagnostics" for the intended model and report
   every difference.

G. Payload provenance of a published installer (skip if you have none).
   0. The release tag: `python3 scripts/release.py verify <tag>` (needs the
      `cryptography` package) says whether the tag is in the release chain:
      signed, with the launcher's own verifier and its own walk of the chain,
      by a key on the list of the release before it, the chain rooted at the
      first key list `main` carried — or, after a new root, at the tag object
      its public notice names, set with `git config sautium.releaseFloor
      <id>` (docs/RELEASING.md).
   1. Integrity: download the installer, SHA256SUMS.txt and
      SHA256SUMS.txt.sig from
      https://github.com/the7oker/sautium/releases/tag/<tag>; check the list's
      signature by the release key with `desktop/release_signers` of the tag
      beside them, `ssh-keygen -Y verify -f release_signers -I release -n
      sautium-file -s SHA256SUMS.txt.sig < SHA256SUMS.txt`, then run
      `sha256sum -c SHA256SUMS.txt --ignore-missing`.
   2. Provenance: on the checked-out tag, stage the payload without building
      an installer —
        python3 -c "from pathlib import Path; from desktop.build_common import stage_payload; print(stage_payload(Path('/tmp/sautium-payload')))"
      (on Windows or WSL, `python desktop/build_windows.py --stage-only`
      does the same into build/windows/payload). This prints the stamp and
      writes it to <payload>/.sautium_build.
   3. Open the published artefact without running it: for Setup.exe,
      `innoextract -e Sautium-<ver>-Setup.exe -d out` and read
      out/app/payload/.sautium_build; for the DMG, `hdiutil attach` it and
      read Sautium.app/Contents/Resources/payload/.sautium_build.
   4. The stamps must be equal, and `diff -r` between the extracted payload
      and the staged one must be empty. Any difference means the published
      payload was not built from the tagged tree — report it as a
      discrepancy, quoting the files that differ.

Report — use exactly these headings, in this order, and nothing else:

Commit audited
Outbound destinations        (table: host · file · trigger · data sent)
Listening ports              (table: port · bind · auth · forwardable · matches SECURITY.md?)
Credentials found
Demo policy verdict          (confirmed / refuted, with file:line evidence)
Sync gate verdict            (confirmed / refuted, with file:line evidence)
Support diagnostics verdict  (confirmed / refuted, with file:line evidence)
Payload/provenance           (stamps compared, diff result, or "not checked")
Discrepancies                (one per line: severity · file:line · what the code does · what the docs say)
Not checked                  (what you could not verify and why)

A discrepancy is a difference between the code and SECURITY.md, CLAUDE.md,
README.md or THIRD_PARTY_NOTICES.md, or between the code and one of the
claims stated in tasks D–F. Rate severity as the impact on the owner of the
node, not on the project. Do not pad the report with things that matched;
say "matches" in the table and move on.
````

## 4. Reading the report

The threat model in `SECURITY.md` names what is defended and what is
accepted. These are the things a first run tends to "find" that are known
and by design; the report should list them as matches, not discrepancies:

- The backend (`8800`; the launcher's `18000`) listens on **all interfaces**
  over **plain HTTP**. LAN use from phones is the primary workflow, the
  device token never travels, and the exchange that earns it is boxed to a
  key the node's identity signs. What the API and the music *say* is readable
  by a device on the same network — accepted in `SECURITY.md` § Threat model.
- Sync pulls on the peer surface are **unauthenticated by design** (gated by
  the `sync.p2p_enabled` setting); chat, relay and diagnostics are not.
- **No Last.fm key ships**: a node asks the network's Last.fm Worker
  (`worker/lastfm.js`), which holds it as its secret. `.gitleaks.toml`
  allowlists the key the releases carried until then (history only), the
  master node's public pins, the test vectors and fixtures, npm's public
  registry signing keys (a test fixture), and one type annotation.
- The **output scan** sends two datagrams (SSDP to UDP 1900, HQPlayer's
  `<discover/>` to UDP 4321) to every address of the node's own subnets when
  the Output picker opens; nothing listens for it and nothing in it
  identifies the node (`SECURITY.md` § Surfaces).
- The **owner's Last.fm history** is read through `user.getRecentTracks`
  once Last.fm is connected, its newest listens up to the Worker's bound
  (5 000 at the start): the username goes through the Last.fm Worker to
  Last.fm, the scrobbles stay on the node.
- The **Last.fm Worker** (`worker/lastfm.js`, the maintainer's, on
  Cloudflare) receives every Last.fm request a node makes, signed by the
  node's key with its birth certificate: the artist or tag asked, and for a
  connected account its session key, the Worker's ticket for it and the
  plays scrobbled. It keeps counts per key and lane, for a day how many
  connections to Last.fm each network made (under a keyed hash of its
  address, never the address), the stops Last.fm
  caused, and Last.fm's catalogue answers for up to 30 days, tied to no
  node; never a session, a play or who asked for what. Workers Logs are off
  for it.
- The **MusicBrainz mirror** (`worker/mirror.js`, the maintainer's, on
  Cloudflare; since 2026-12-27) receives a plain GET for the dump's newest
  version and its files, with no key, name or signature of the node. The
  asking address is counted for a minute by Cloudflare's rate limit and kept
  nowhere; Workers Logs are off for it (in force from its deploy). What it gives is not believed: the
  checksums count under MetaBrainz's own signature alone, by the key pinned in
  `backend/metabrainz_key.py`.
- Support diagnostics are **on by default**, with the switch "Share
  diagnostics with support" in Settings; the reports are content-free events,
  and a bundle answers only a warrant the node received from the pinned
  master.
- The peer network bootstraps through the **public BitTorrent DHT routers**
  named in `desktop/p2p/dht_service.py` — the DHT is what makes the network
  serverless; the routers see the node's address and the announce keys.
- The Cloudflare Worker (`worker/verify.js`) receives: an email address only
  when the owner opts into verification (kept in the Worker's KV); the
  Merkle roots the notary timestamps, signed by the node's key (no content);
  a public key and its own signature for a birth certificate; invite mails
  the owner sends; from the mail provider, signed, that a mail came back or
  was marked as spam (it keeps for each mail, for seven days, keyed hashes of
  the asking key, its network and the address, and whether it came back;
  a key or network stopped for that, a week at most; the Worker code of
  2026-12-24, in force once its webhook secret is set); a reachable node's public key, port and capabilities for
  the directory (with the address the edge saw, deleted at whatever is
  asked of the directory once two hours have passed since the registration);
  boxed envelopes for the master's mailbox; a peppered hash of the requesting
  address beside each timestamped root. Workers Logs are off for it too
  (`worker/wrangler.toml` of 2026-12-24, in force from its deploy).
- The **cover routes take no signature** (`/api/covers/*`: an `<img>`
  cannot sign one), so anyone on the LAN can make the node fetch an outside
  cover: only a Cover Art Archive front or a YouTube thumbnail, each by
  its exact URL shape (`ART_SOURCES` in
  `backend/covers.py`, which the DLNA output's covers follow too), redirects
  only within Cover Art Archive and the Internet Archive, raster images up to
  2 MiB, at most 16 fetches at once from each source.
- The **policy report route takes no signature** (`/api/csp-report`: a
  browser posts a Content-Security-Policy violation on its own). It takes only
  a report's media type, which a script on another site cannot send without a
  CORS preflight the node never answers, about a page on one of the node's
  own hosts; it reads 16 KiB at most and logs each kind of violation once, 32
  kinds at most (`backend/csp.py`). A device on the LAN can still post its own.
- The audition downloader (yt-dlp) **updates itself from its GitHub
  releases** — at the backend's start, then daily — because the tool breaks
  weekly otherwise: upstream's own self-contained build, taken only when the
  release's sums carry a signature of yt-dlp's release key pinned in
  `backend/streaming/ytdlp_release.py` and the archive matches them, run
  from the node's cache and checked again before each process runs it
  (since 2026-11-02; before that, from PyPI). The channel is yt-dlp's
  release process, accepted knowingly.
- A **third public pin** ships beside the master's: the birth authority's
  key (`backend/birth_authority.py`, `desktop/p2p/birth_cert.py`).
- The updater takes signed release tags only (`docs/RELEASING.md`): an
  installed app walks the release chain upward from what it runs — each
  release signed by a key on the list of the release before it, the first by
  its own installed `desktop/release_signers`, each descending from the one
  before — and moves to the highest release so reached that its installed
  list verifies too; two signed continuations of one release are a fork, and
  nothing above it is taken. A push to `main` alone reaches no installed app.
  The audit is per commit, and a release is the commit its signed tag names.

Accepted and out of scope, from `SECURITY.md`: an attacker on the LAN who
holds the account password, or who answers in the node's place on a
browser's very first sign-in; whoever holds a paired browser, or a script
running in the page — a paired browser is the owner (since 2026-12-01): it
makes the outward changes (the AI key, an agent's sign-in, the account
email, an invite link with rights or widened) with no further word, each said as a
report it can also mark seen; a malicious process or browser extension on the
host; a compromised build of the client; exposure beyond the LAN, "headless"
or multi-user deployments. A report that flags these is repeating the
threat model, not contradicting it.

Everything else under **Discrepancies** is either a documentation error or a
real finding. Both are worth sending.

## 5. Reporting a discrepancy

Anything that weakens the model — a port the docs say is loopback-only
binding wider, a credential the tree should not carry, a path that plays a
spent demo track in full, a sync path that inserts an unverified record, a
diagnostic payload with content in it — goes through GitHub's **private
vulnerability reporting** on the repository (Security → Report a
vulnerability), as `SECURITY.md` asks. Paste the report's *Commit audited*
and *Discrepancies* sections; the quoted `file:line` is what makes it
actionable.

A documentation error with no security effect — a stale port number, a
renamed file, a claim the code no longer makes — is an ordinary public issue
at https://github.com/the7oker/sautium/issues.

## 6. Maintenance

Written 2026-09-21 against the tree of that date, and extended since in the
commits that changed what it names (among them the Content-Security-Policy
2026-10-26 and signed releases 2026-11-12 and 2026-11-14). The prompt names files and
symbols, never line numbers, so it survives edits inside a file; moving or
renaming a file it names is a change to this page in the same commit (the
documentation rule in `CLAUDE.md`). The claims in tasks D–F restate
`CLAUDE.md` § "Enrichment Pipeline Conventions" (the demo ledger),
`docs/design/P2P-SYNC-INTEGRITY.md` (the sync gate) and `P2P_NETWORK.md`
§ "Support diagnostics"; when one of those changes, the claim here changes
with it. The list in § 4 is what the maintainer expects the report to say
about the tree of 2026-09-21 with those additions — re-derive it from a fresh run before each
release rather than editing it by hand.
