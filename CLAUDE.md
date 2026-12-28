# Sautium

AI-powered management system for a personal FLAC library: audio analysis,
semantic search, recommendations, HQPlayer integration, a serverless P2P
network between collectors. Python 3.11+, FastAPI, PostgreSQL 18 + pgvector
(keep the major: a PG18 datadir), CLAP and BGE-M3, libtorrent's
DHT (never pure-Python `kademlia`: no BT DHT). What changed when: `git log`.

**This file holds rules and pointers only.** Dated facts, mechanisms and
design records live in their area's doc:

| Area | Doc |
|---|---|
| Decisions, gotchas | `PROGRESS.md` |
| Data model, identity, canon, enrichment, external APIs | `docs/DATABASE_ARCHITECTURE.md` |
| Stack, Docker, host agent, roots, identity, agent CLIs | `docs/design/NODE-RUNTIME.md` |
| P2P, its settings, accounts | `P2P_NETWORK.md`, `docs/design/P2P-SYNC-INTEGRITY.md` |
| Profiles, model switches, background work, night dumps | `docs/design/HARDWARE-TIERS.md` |
| Streaming, the demo channel | `docs/design/PHANTOM-DISCOVERY.md` § Streaming |
| Backup, share, life-data merge | `docs/design/BACKUP.md` |
| Releases, images, the seed | `docs/RELEASING.md` |
| HQPlayer | `docs/HQPLAYER_INTEGRATION.md`, `docs/HQPLAYER_KNOWLEDGE_BASE.md` |
| UI | `backend/static/CLAUDE.md`, `docs/design/` |
| Key modules, path → doc | `docs/README.md` § Code map |

- **Touching `backend/static/` → read `backend/static/CLAUDE.md` first.**
- **Touching `desktop/migrations/` or `db_migrate` → read
  `.claude/rules/db-migrations.md` first.** Neither loads by itself in a worktree.

---

## Architecture Rules

- **Senior-engineer level only.** Before writing code, consider scalability,
  existing patterns in the project, proper data types, indexes and edge cases.
  Match the style and abstractions of the surrounding code.
- **Event-driven over polling.** Prefer SSE, `LISTEN/NOTIFY`, WebSocket or
  direct HTTP push. Polling is banned in new code — the chat rewrite proved
  the ~8s latency cost is never acceptable. The one exception,
  ListenBrainz's history export (no event offered), is no precedent.
- **No quick patches — fix the architecture, not the symptom.** Before
  writing code, run a critical professional review of the proposed
  approach: "is this fixing the cause, or hiding a symptom?". If hiding a
  symptom, escalate to the architectural fix. Forbidden anti-patterns:
  - `setTimeout`/`sleep` to "wait for state to settle" — that's polling
    with a hardcoded latency guess. The right fix is an event from the
    party that mutated the state.
  - Defensive guards (`if (a !== b) skip and retry`) used as the primary
    fix for a race — they let the race leak into structural noise. Make
    the race impossible at the source. Defensive guards are acceptable
    only as a secondary safety net, never as the only fix.
  - Two parallel patch sites for the same problem (e.g., a playlist
    refetch fired from both `player.js` and `app-shell.js`). One source of truth.
  - Catch-and-ignore (`except Exception: pass`, swallowing fetch errors)
    — that's not a fix, that's hiding the bug from logs.

  If the proper fix feels too large, **stop and ask Valerii** before
  falling back to a smaller patch. Do not silently downgrade. The cost
  of asking is one round-trip; the cost of a hidden race-condition bug
  found weeks later is hours of debugging without context.
- **Idempotent enrichment.** Every enrichment/sync task must be safe to re-run.
  "Skip if already done" is a **correctness property, not an optimization** —
  partial failures and resumes are normal operating conditions.
- **Persistent DB connections in long-lived services.** Opening a new
  connection per call costs real seconds (measured). Reuse a session/pool.
- **Push computation into SQL.** Filtering, ranking, weighted scores,
  two-tier `CASE` ranks, top-N cuts, `LIMIT` and text normalisation
  (`regexp_replace`, `lower`) belong in the query whenever the database can
  express them — never rows pulled into Python for `sorted(...)[:5]`, which
  skips every index. Python only formats the response (`12h 4m`).
- **Trust framework and internal guarantees.** Only validate at system
  boundaries (user input, external APIs, file system). Don't defensively
  re-check what the ORM, framework or internal caller already enforced.
- **No feature flags or back-compat shims** for code the single maintainer
  controls end-to-end. Change it, migrate the data, move on.
- **A hardware profile governs compute, never retention.** It and the
  owner's model switches decide what the node derives and loads, never what
  it stores; loaded when needed, a model is given back at its last hold's
  end (an event, never an idle timer). Rows the owner can see go only by his explicit, confirmed
  action (Remove phantom layer, Rescan's question, the Away row) — never a
  startup job, boot-streak counter or tier heuristic; a start-up step that
  removes them needs his yes for that named step (HARDWARE-TIERS § 7).
- **What the launcher and the Docker node must agree on exactly** (the seal
  gate, the carry SQL, the DHT announce query, the walk) lives in `desktop/`
  and the backend imports it, never a copy. The mirrored `master_node.py`,
  `invite_tokens.py` and `record_sig.py` (`backend/`, `desktop/p2p/`; the
  import gate reads the desktop copy) are edited in both.

---

## Code Quality Rules

- **Use dedicated tools over Bash shell-outs.** `Grep`/`Glob`/`Read`/`Edit`
  over `grep`/`find`/`cat`/`sed`. Bash only when there is no dedicated tool.
- **Don't write comments that explain WHAT.** Well-named identifiers already
  do that. Only comment when the WHY is non-obvious: a hidden invariant, a
  workaround for a specific bug, a surprising constraint.
- **Don't add error handling for scenarios that can't happen.** Trust internal
  code. `except Exception: pass` is almost always wrong — if something can
  fail, fail loudly.
- **No "just in case" abstractions.** Three similar lines are better than a
  premature helper. Only extract after the third real duplication.
- **No trailing summaries in responses.** The diff speaks for itself.
- **Prefer editing existing files over creating new ones.** New files
  fragment the codebase and are the path of least resistance when the right
  answer is "modify the existing module".
- **Delete code confidently when unused.** Backwards-compat shims,
  re-exported types, `# removed` marker comments and renamed `_unused` vars
  all belong in the commit history, not the working tree.
- **A doc sentence that states STATE gets corrected in the same commit.**
  Rationale ages well; status in the future tense rots ("Phase 3 — next",
  "not yet implemented", "22 tools"), and a reader cannot tell a stale line
  from a current one. When a change contradicts a sentence in `docs/` or a
  root doc, fix that sentence — don't open a documentation task; the trigger
  is a contradiction you can see, not "check the docs" on every task. Write
  status as a DATED FACT ("pair engine shipped 2026-07-17"), never a tense: a
  dated line never lies, it only ages. The drift a commit cannot catch — a
  doc nobody had reason to open — is for a periodic pass over the docs
  `git log` touched since the last one.
- **A slice's dated facts go to its area's doc, never into this file**: a
  "(since DATE, SLICE)" clause, a mechanism, a record goes where the table
  says, and the slice's PROPOSAL names that doc. Only a new RULE comes here,
  in a line or two (`tests/test_docs_budget.py`: under 33 KB).
- **Log at the right level.** `logger.debug` for per-row noise, `logger.info`
  for lifecycle events, `logger.warning` for recoverable anomalies,
  `logger.error` for actual failures. Don't log stack traces at `info`.
- **Rate-limit external APIs: one pace per process, never a sleep in a
  caller's loop.** Last.fm 0.6 s, the backend process alone, and the
  network's Worker (`worker/lastfm.js`) once more for every node;
  MusicBrainz's web service by MBID only,
  1.05 s, through the one queue (`mb_answers`), only on a node without the
  dump (its one other item, the genre list, a node with the dump asks too); ListenBrainz 1.05 s and its own word;
  LRCLIB 0.7 s and its `Retry-After`. ASCII queries bypass MT
  entirely. Mechanics: DATABASE_ARCHITECTURE § External services.

---

## Data Model Conventions

- **The Last.fm layer is LOCAL-ONLY** (`artist_bios`, `artist_tags`,
  `similar_artists`, `genre_descriptions`): no seal, no `imported` flag, out
  of sync, holdings, carry, the share export and the seed — its terms forbid
  redistribution. Albums never sync by UUID (`album_descriptions`,
  `album_genres` are local).
- **Artist photos are LOCAL-ONLY**, their one order `artist_photo_choices`.
- **Imported histories (Last.fm, ListenBrainz) are LOCAL-ONLY and born
  canonical**: placed only on a canonical track, never naming an entity
  (MBIDs are hints); the native record wins; only the owner's `.sbk` holds
  them.
- **ListenBrainz statistics DO travel**, as lower bounds: rank by them, never
  quote them as totals. LB slices are a family apart from MB's; widening the
  blob means bumping its context AND wiping every node's ledgers.
- **UUID v5 for all shareable entities**: `uuid5(NAMESPACE,
  "entity_type:{normalize(identifier)}")` (`backend/uuid_utils.py`). Changing
  `normalize`/`normalize_key` is an identity migration: bump
  `IDENTITY_RULE`. A track's id takes its title's place in its tracklist
  (`occurrence`), an album's its kind (`loose`); so does every rule that
  recomputes one.
- **A file's title and primary artist are a function of the file and
  MusicBrainz alone** (`canon.occurrence.file_identity`, the one writer;
  `occurrence.settle_copies`, the one replay).
- **A composer is a credit, never an artist role** (`track_credits`):
  `ON DELETE RESTRICT`, so every artist sweep or merge names the table; owned
  through a credit is owned, never engaged; it never travels.
- **Normalized tables, never JSONB blobs**; **album has no `artist_id`**;
  **genre is album-grain**; **`ON UPDATE CASCADE`** on all track/album UUID
  FKs; **ENUM over VARCHAR+CHECK**.
- **`media_files.id` is a FILE, `tracks.id` (UUID) the MUSIC**: never make an
  AI-facing or queue-facing API take a media_file id.
- **CUE images = N virtual `media_files` rows on one `file_path`**, each
  slice consumed as its own resource.
- **Zero-shot values are derived, not stored**: never travel, never signed.
  No vocal/instrumental class — use `artists.is_vocalist`.
- **A record version per kind** (`record_sig.py`): an older format is refused
  at the gate, never shimmed; an imported record never replaces a
  first-hand one. **A binding names its matcher.**
- **A copy at the HQPlayer is a VARIANT; "owned" means `owned_files`**, never
  `media_files` alone. A file slot is read by its `media_file_id`; how a file
  reaches HQPlayer is read off its address; the driven HQPlayer is the saved
  pick.

---

## Migration & DB Workflow

- **Schema = `desktop/migrations/001_initial.sql` + numbered deltas.** Fold
  every schema change into 001 (the fresh-install baseline, the one readable
  source of truth) AND ship the same DDL as an IDEMPOTENT `NNN_<change>.sql`
  delta for the nodes that ran the earlier files. One runner applies pending
  files on every node; never ALTER a node by hand.
- **pgvector parameter binding**: `text("... <=> :qvec::vector ...")` plus
  `db.execute(sql, {"qvec": _to_vector_param(v), ...})`. The double-colon
  cast is mandatory.
- **Batch inserts** via `psycopg2.extras.execute_values` with 500 rows per
  batch. A single connection per sync run, not per category.
- **`regexp_count` escaping**: double-escape word boundaries in Python
  strings (`'\\yword\\y'`), single-escape in raw `.sql` files (`\yword\y`).

---

## Enrichment Pipeline Conventions

- **Incremental by default**: query what's missing, process it, commit;
  never re-process existing data without `--force`.
- **Per-track processing**: one track's failure never stops the run.
- **Each step checks its own precondition**, and **returns per-step stats**
  (`{step: count}`, totals logged).
- **Anything that fans out per artist is gated on HUMAN ENGAGEMENT** — an
  OWNED file (`track_artists JOIN owned_files`) or a COMPLETED listen —
  never `track_artists` alone (phantom tracklists): no transitive expansion.
- **Background work waits while HQPlayer plays on this machine**
  (`load_meter.listening`): every self-initiated pass and new loop, at an
  item boundary (`hold()`), never in a transaction or under a lock others
  need, a forward at a module (`cut_forwards`); a heavy one the quiet hours
  and the wait after the music too (`quiet=True`, `tail=True`,
  `test_quiet_hours`), on a CPU node in `into_the_share()`. Playback, the
  queue, the tracker and scrobbles, the Web UI, the assistant, a person's
  Scan or backup, a shown artist's LB or Last.fm request, serving peers
  (carry too), chat, Support and the DHT key re-announce never wait
  (HARDWARE-TIERS § 7).
- **Streaming is a demo channel; an excerpt is nothing.** The core provider
  streams a track in full at most ONCE (`demo_plays`), then not at all; the
  host serves no excerpt (a provider's is refused). No toggle: it is the
  product's legal posture.

---

## Docker & Runtime Layout

- **The LAN-only ports publish on IPv4 alone** (`0.0.0.0:8800:8000`, 8830,
  8831), but in `docker-compose.yml`: the Windows host's forward holds them.
- `sautium-backend` owns **play tracking**; no separate tracker daemon.
- **The code is read-only to the node** (`./backend`, `./mcp` `:ro`); what it
  writes has its own bind and is untrusted to RUN; a NEW mount never goes
  inside a folder it writes; such a folder is ignored WHOLE (`folder/`), no
  keep-file; no CLI updates itself.
- **The node's agent sign-ins are its own** (`./data/claude`,
  `./data/codex`), never a host user's `~/.claude`/`~/.codex`.
- **Host networking: never `NET_RAW`**; the host agent never opens a path a
  container can write; the setup never runs `sudo` (it prints root steps).
- **An identity is the identity folder's alone** (no environment variable
  names one); `node_identity.write_identity_document` never writes over
  another key's documents.
- **Images**: a new input of `backend/Dockerfile.mac` joins
  `desktop/release_images.json` in the same commit; a registry is trusted for
  availability, never integrity; no agent signs in to a registry, makes or
  reads a token, or pushes an image. **Claude Code is never in a published
  image.**
- **Never bake models into the image** (the cache lives on the host).
  **After a model/prompt change** `docker restart sautium-backend`, then check
  the logs for "Application startup complete".

---

## Security Posture (read before touching network/auth)

The public model — surfaces, threat model, accepted limits — is in
`SECURITY.md`. The full picture (what is deployed today, the master/relay/
carry topology, host specifics) lives in the maintainer-private
`security-posture` skill and `docs/private/` (not in git): invoke the skill
before touching ports, auth, TLS, UPnP, or the peer surface. The hard rules
below bind with or without it.

**Hard rules — do not break without asking Valerii first:**

1. **Backend (8800) on `0.0.0.0` is intentional** — phone use over
   the home Wi-Fi is the primary workflow. Don't "tighten" it to
   `127.0.0.1` thinking you're improving security; you're breaking
   the product. Postgres (5432) **stays on `127.0.0.1`** — it has
   no remote-access reason (the former playback-tracker on 8765 is
   gone — tracking moved into the backend).
2. **Never let UPnP forward backend ports to the internet.**
   `desktop/p2p/p2p_manager.py` currently maps `[http_port]` only
   (P2P sync, which has its own auth), and a host-networked Docker node
   (the Pi, since 2026-11-17) maps the one port peers dial, only once it
   answers as the peer surface (`main._map_peer_port`,
   `upnp_service.answers_as_peer_surface`) and, since 2026-11-29, only once
   it has an identity — a node with no key maps none, and its account's
   event makes the mapping (`UPnPService.recheck`). The master asks the
   router for the port it declares and never the next one
   (`main._peer_port`, what its mailbox signs): a port that is not its own
   there is an `error` line, not another port (a launcher's mapper, on
   its own random port, is as it was). `docker_ports` from
   `desktop/config_manager.py` (`DEFAULT_CONFIG["p2p"]`) is for *localhost-only LAN
   discovery probes*, never for UPnP. If you ever combine them,
   you must add app-level auth to the backend first.
3. **Plain-HTTP media surfaces (8830, 8831) are LAN-only by design.**
   On a Windows host with Docker Desktop the published ports need a
   host-side forward plus firewall allows to be reachable over LAN IPv4
   (the maintainer's setup: `docs/private/DEPLOYMENT.md`).
   The media proxy (8830) serves phantom-preview buffers AND — since the
   DLNA output — owned-file bytes at `/file/{token}` plus cover art at
   `/art/{token}`; all gated by unguessable tokens (an owned file's is an
   HMAC of its path under the node secret — stable across restarts so a
   remote HQPlayer's mirrored playlist survives one — and serves the file
   from the first time a queue registers it until the node restarts, never
   the library at large) and
   exist because HQPlayer — on this machine, or an HQPlayer Embedded box on
   the LAN, which is handed streams — and DLNA renderers can neither sign
   HMAC nor trust TLS. 8831 is the DLNA
   GENA event listener (renderer → backend callbacks), which has no token:
   it takes events only for subscriptions the node made, so many and so
   large (`dlna_backend._EventHandler`). The launcher
   node uses its own pair — 8832 (media) / 8833 (GENA), `ports.media`/
   `ports.gena` in config.json → `MEDIA_PROXY_PORT`/`DLNA_GENA_PORT` —
   because the Docker node's forward holds 8830-8831 even while the
   container is down; its firewall rules are rule 7's. Same LAN-only rules
   apply.
   None of these ports may ever be UPnP-forwarded or otherwise exposed
   beyond the LAN. Since 2026-11-15 (the owner's answer to PI-NODE-1 Q27)
   the owner's own tailnet counts as his LAN for them: they may be
   reached over it, never over a public route (no Funnel, no forward).
   Every compose file but the Windows host's publishes them on IPv4 alone
   (there the host's portproxy holds `0.0.0.0`; see Docker & Runtime Layout).
   The browser output adds NO new port: `<audio>` media rides the
   Web UI origin at `/api/player/media/{kind}/{id}` behind
   short-lived signed query params (`backend/media_urls.py`, 4 h TTL,
   HMAC from the same shared secret) because audio elements can't set
   the signing headers — that prefix is whitelisted in `auth_hmac.py`
   and does its own verification. A leaked media URL exposes one track
   for hours, never the API.
4. **The peer surface is the only network surface that *is* safe to
   expose to the public internet** — the launcher's sync server
   (random port 20000–29999, UPnP-mapped) and the Docker peer app
   (`backend/p2p_app.py`, port 8801 — mapped by the node itself on host
   networking, else `python -m desktop.portmap map 8801 --keep` or a
   manual forward; both map only a port answering as the peer surface).
   Self-signed TLS **pinned to the node key** (the cert carries the
   node's Ed25519 signature over its own TLS key — `peer_auth`
   binding extension; peer clients verify it on every handshake, so
   the channel authenticates the server and `/health` cannot lie
   about `node_id`), per-IP rate limits, and per-endpoint auth: sync
   pulls are open by design (gated only by `sync.p2p_enabled`), while
   `/api/chat/*` and `/api/relay/*` require an invite-code↔pubkey
   binding plus, on the token/grant/wake/probe paths, an Ed25519
   signature over a **timestamp-bound** message (±60 s, mirroring the
   HMAC window). The peer surface may write ONLY to P2P domain tables
   (friends, p2p_messages, invite-token tables, and — through a nudge's pickup —
   friend_requests) behind that gating —
   it must never gain a route that reveals a secret or configuration.
   `/api/diag/*` (support diagnostics, `backend/routers/peer_diag.py`)
   follows the same rule: per-request Ed25519 via `verify_request`,
   friend-only, its own body caps, NaCl-boxed payloads the master alone
   can read, writes to `support_*` tables only, and it answers a bundle
   only for a warrant this node issued to that signer. A node never
   serves a diag route — it receives warrants solely on its own wake
   stream to the master and honours only the fixed scope enum
   (P2P_NETWORK.md § "Support diagnostics").
   Do not move backend endpoints into the peer surface, or vice
   versa, without redoing the auth story.
5. **No `Bearer` / cookie / `request.client.host` auth in Docker
   without thinking about NAT.** Containerised backend sees every
   request as coming from the docker bridge gateway
   (`172.x.0.1`), not the real client — `request.client.host`
   loopback checks silently allow everything. If app-level auth
   ever lands, do it with a shared secret (HMAC or signed token),
   not source-IP filtering. A peer surface behind Docker Desktop's
   forwarders runs behind a **trusted front** (`P2P_TRUSTED_FRONT`,
   `scripts/master-front/`) that rewrites `scope["client"]` from its
   own X-Forwarded-For, so there the address IS the real peer — as it
   is, with no front, on a host-networked Linux node, where the master
   runs since 2026-11-30 — still signals only (contact log, identity
   registry, pricing, backstops, similarity), never auth; the rule
   stands.
6. **Web UI lives at the same origin as the API.** CSRF is blocked
   by where the key lives: the device token is in `localStorage`,
   which is per-origin, so a foreign page cannot read it and cannot
   forge `X-Sautium-Sig` — and a request the browser sends on its own
   (a form post, an `<img>`) carries no signature at all. Don't
   replace this with cookies without thinking through
   `SameSite=Strict`: cookies ride along automatically, which is
   exactly the property being avoided here.
7. **Don't add Windows Firewall rules for 8800.** Windows mis-
   classifies networks as Public surprisingly often (Wi-Fi hand-off
   bugs, user clicks "Public" by mistake) — a profile-locked rule
   would silently break phone access at the worst moment. The
   bind-address layer is enough. The launcher's own rules are the
   exception, by program (`desktop/windows_firewall.py`): its Web UI port
   (18000) and `Sautium.exe` allowed on Private, a Block on Public and
   Domain, because a laptop goes to cafés and hotels; its media pair
   (8832/8833) allowed on every network for the renderers. The Block is
   also what keeps Windows from asking: never drop it.
8. **The Web UI is plain HTTP — no browser certificate, ever.**
   A certificate a stock phone trusts cannot exist for a LAN address
   (public CAs may not issue one since 2015; a public name resolving
   to a private address is blocked by Fritz!Box/OpenWrt/pfSense-class
   routers), and the self-signed one only produced the warning that
   this replaced (PROGRESS.md § "HTTP on the LAN", 2026-09-17). What
   protects the credentials instead is the boxed exchange in
   `device_auth.py` ("Credential channel") + `auth.js`: password or
   PIN in and the token out ride a NaCl box to a per-exchange key the
   node's identity signs, and the browser pins that identity on first
   sign-in (a different one raises the known-hosts dialog). Since
   2026-11-18 (B-93) every other secret typed in the Web UI rides the
   same box — the AI provider's key, a sign-in's pasted code, the
   email's code, a friend's invite link pasted to add them (it carries
   that node's bearer token); the Codex device code comes back only
   sealed — through one helper each side (`routers/auth.boxed`,
   `Sautium.auth.boxed`), and the route refuses the plain body. **A
   paired browser is the owner** (the owner, 2026-12-01,
   STEP-UP-PIN-1 §7): the changes that act outside the node and outlast
   every sign-out — the account email, an invite link with rights or any
   widening of a link, the AI key, an agent's sign-in — ask for nothing
   more than the device token; each is said on every page as a report
   (`routers/settings.report_change`: what, when, the address only where
   the node sees the real one) and undone where it shows, and pairing
   says what it gives. Only a change of who the node is still asks — the
   account's password, on an account with no password the host's pairing
   code, or, to start over one whose key was never made, the host's setup
   code (`routers/auth.vouch_identity`). The pairing door stays
   the boundary: a browser gets its token only by the host's code, the
   password or a paired browser's one-use link (B-424).
   Signing itself never needed the transport — the token never travels.
   Do not add a self-signed listener back "for security": it adds a
   warning and no protection the box does not give. TLS for the Web UI is
   a deployment front with a real name (Tailscale Serve, a reverse proxy)
   in front of the HTTP port, its name listed in `SAUTIUM_ALLOWED_HOSTS`.
   `backend/tls_gen.py` mints only the Docker peer-surface cert (pinned
   to the node key; the SAN is static because peers never read it), and
   the launcher never generates a certificate for the backend.
   Secure-context browser APIs (`crypto.subtle`, `navigator.clipboard`,
   `getUserMedia`, service workers) are unavailable on the http origin:
   HMAC comes from `sha256.js`, copy has an `execCommand` fallback, and
   anything needing a microphone needs the TLS front.
9. **Every HTTPS client in the node's code verifies through the operating
   system's own trust** (since 2026-12-02, TLS-TRUST-1, B-250: a fresh
   Windows refused the seed's certificate — Python's default context
   trusts only the roots the machine's store has cached, and Windows
   fetches a missing one for its own chain engine alone).
   `desktop/tls_trust.context()` is the one policy — `truststore`
   (CryptoAPI's chain engine on Windows, the Security framework on macOS,
   the system store on Linux), certifi's bundle where it cannot run — a
   fresh context per client (truststore holds its lock across a
   handshake), passed to each: `context=`,
   `verify=`, `TCPConnector(ssl=)`, an SDK's `http_client`. Peer TLS keeps its pin (`peer_auth`), the loopback its
   plain HTTP. No new `verify=False`, `CERT_NONE` or fallback to an
   unverified call: `tests/test_tls_trust.py` holds every client to the
   policy and names the few that are not, each with its reason — among
   them the unpinned `/health` probes that trust nothing they read
   (`lan_discovery`, `upnp_service`; `mb_discovery`'s reads of a slice
   source are pinned since 2026-12-05, B-257). What fetches
   through a TLS stack of its own (huggingface_hub by requests and
   certifi, the yt-dlp build, the agent CLIs)
   verifies with its own roots, outside this policy (O2).

**Where a node may be reached** (the owner's C1 of 2026-11-18,
SECURITY-PRE-RELEASE §5.2). A node has exactly ONE account and ONE device
token, held by every browser paired with it until Sign out › "All other
devices" or a password change — nothing to grant, revoke or audit per person or per
device. Four classes of reach, one rule each:
1. **The owner's LAN** — the rules above.
2. **The owner's own tailnet, by address** — the same rules (rule 3,
   2026-11-15): WireGuard carries the LAN's trust. Reach is revoked per
   device in the tailnet's console; the token, by Sign out › "All other
   devices".
3. **A tailnet shared with other people** — a LAN with those people on it,
   as the home Wi-Fi with the same people on it is. Allowed and said, never
   detected or refused; the tailnet's access policy is the owner's way to
   narrow it.
4. **Any public route** — Tailscale Funnel, a forward of the Web UI's or the
   media ports, a reverse proxy on a public name, a "headless" mode — is
   outside this model and unsupported. It needs real per-user credentials,
   TLS from a front with a real name, a token lifetime shorter than
   "forever, until someone bumps the epoch", and limits per client. Revisit
   this section before building any of it.

---

## Public repository rules (the tree is public — every commit ships)

1. **Provider vocabulary follows the architecture.** Streaming providers are
   plugins behind a registry, so core code, UI copy and docs name the ROLE —
   "a lossless provider", "a provider plugin", "lossless before lossy" —
   because core genuinely is bound to none of them; a brand name there would
   describe coupling that does not exist. Where an integration IS real, name
   it plainly, with what it gives and on what terms: **Wikimedia Commons**
   for artist photos, each under its own licence and never shown without its
   credit (`commons.py`, `artist_photo.py`); **YouTube** as the demo channel
   (`streaming/demo.py`). Credit each one in `THIRD_PARTY_NOTICES.md` — a
   lawful call to a public API is attribution, not exposure. Data literals
   stay as they are (`origin='deezer'`, provider ids, enum values) — never
   rename stored values.

   What must stay out of the tree is a **capability, not a name**: credentials
   for someone's paid account, stream decryption, or bulk retrieval of a
   licensed catalog. This project does none of that — the ledger in
   "Enrichment Pipeline Conventions" (one full demo listen per track, then
   none) is the posture, stated openly rather than worked around. A
   bring-your-own module a user installs for themselves is reached through the
   plugin contract and never mirrored here.
2. **No host specifics in tracked files.** No LAN / WSL / Tailscale addresses,
   tailnet hosts, checkout paths, machine or third-party names. Use
   `<windows-host-ip>`, `<lan-ip>`, `<repo>`, fictional names in mocks.
3. **No secrets, ever.** Keys, tokens, provider credentials, passwords
   (other than the documented loopback default) never enter the tree;
   `gitleaks git` with
   `.gitleaks.toml` must be clean before every push.
4. **No vendored third-party material.** Manuals, artwork, photos and SDK
   sources are linked, not committed; design references use the placeholders
   in `docs/design/reference/claude-design-bundle/project/placeholders/`.
   A new dependency gets a line in
   `THIRD_PARTY_NOTICES.md`; no GPL Python library without asking Valerii.
5. **Commit trailers.** `Co-Authored-By` is fine; `Claude-Session:` is
   stripped by the commit-msg hook (`scripts/git-hooks/commit-msg`, enabled
   with `git config core.hooksPath scripts/git-hooks`) — never bypass it.
6. **Private material** (deployment specifics, defense status, marketing,
   secrets) lives in `docs/private/` or `docs/marketing/` — both junctions
   into the private repo and gitignored — never in the public tree.
7. **A release is a signed tag** (since 2026-11-12, `docs/RELEASING.md`).
   Installed launchers take only `v<semver>` tags signed along the release
   chain — each by a key on the list of the release before it, the first by
   their own installed `desktop/release_signers` (since 2026-11-14) — so a
   rotation revokes a key for every launcher; a push to `main` reaches none
   of them. The release keys are the owner's alone. No agent generates, reads
   or uses one, signs or pushes a tag, or types a key's PIN or passphrase;
   tests make throwaway keys. A change to `desktop/release_signers` is the
   owner's, in a commit review sees.

---

## UI / Frontend Conventions

`backend/static/`: **vanilla HTML + CSS + JS, no build step, no npm, no
framework** (React was rejected). **Never call `alert()`, `confirm()`, or
`prompt()`** (OS chrome breaks the design): `window.confirmDestructive()` for
a decision, `window.notifyDialog()` for what must not be missed,
`window.notices.toast()` for the rest.

---

## Testing Expectations

- **Real DB, not mocks**, for anything that touches SQL or pgvector — no
  mocking the database or external enrichment APIs in a test of DB
  behaviour. The suite builds throwaway databases from the migrations
  (`tests/conftest.py`), never the node's. Unit tests are for pure logic.
- **Spot-check on known examples.** Adele/Sade/Led Zeppelin should classify
  as `vocal`; Jon Hopkins/Tangerine Dream as `instrumental`; ABBA and Sade as
  female (their singers), Pink Floyd as male. If a classifier change flips one
  of these, investigate before committing.
- **Re-run enrichment on a subset** to verify idempotence before touching
  the full library.

---

## Language

Interactions with the user (Valerii) are in **Ukrainian**. Code, identifiers,
commit messages, log messages, comments and doc files stay in English.
