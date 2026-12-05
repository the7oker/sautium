# Sautium

AI-powered management system for a personal FLAC library (~30k tracks): audio
content analysis, semantic search, recommendations, HQPlayer integration,
serverless P2P network for sharing analytics between collectors.

Phases 1–3 (MVP + enrichment + audio analysis + HQPlayer + Web UI + launcher)
and P2P phases P0–P4 (sync, NAT, account system, E2E chat) are **done**, as is
the 2026-08 network run: relay forwarding, carry (push-seeding of sealed audio
analysis), peer-relays, and MB-slice replication. Currently iterating on
quality-of-life fixes and artist metadata enrichment.

See:
- `PROGRESS.md` — design decisions and lessons learned (non-P2P).
- `P2P_NETWORK.md` — P2P architecture, technology choices, security model.
- `git log` — authoritative "what changed and when".

---

## Tech Stack

- **Python 3.11+** (best ML library support)
- **PostgreSQL 18 + pgvector 0.8** (vector similarity + relational data; image `pgvector/pgvector:pg18` — the data volume is a PG18 datadir, keep the major)
- **NVIDIA RTX 4090** for GPU work (CLAP embeddings, BGE-M3 text encoding)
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
  warming) — the pre-warm only while the models are kept (below).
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

---

## Architecture Rules

- **Senior-engineer level only.** Before writing code, consider scalability,
  existing patterns in the project, proper data types, indexes and edge cases.
  Match the style and abstractions of the surrounding code.
- **Event-driven over polling.** Prefer SSE, `LISTEN/NOTIFY`, WebSocket or
  direct HTTP push. Polling is banned in new code — the chat rewrite proved
  the ~8s latency cost is never acceptable.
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
- **Push computation into SQL.** Filtering, ranking, scoring,
  multi-tier ordering and `LIMIT` belong in the query whenever the
  database can express them. Pulling thousands of rows into Python
  just to `sorted(rows, key=...)` and `rows[:5]` wastes bandwidth,
  burns memory and skips every index Postgres would have used.
  Concretely: weighted scores (`a.metric * b.weight`), two-tier
  ranks (`CASE WHEN signal>0 THEN 0 ELSE 1 END`), top-N cuts and
  text normalisation (`regexp_replace`, `lower`, article stripping)
  are all in-SQL operations. Python-side post-processing is only
  for formatting the response (`12h 4m`, `added 3d ago`) — never
  for ordering or trimming the result set.
- **Trust framework and internal guarantees.** Only validate at system
  boundaries (user input, external APIs, file system). Don't defensively
  re-check what the ORM, framework or internal caller already enforced.
- **No feature flags or back-compat shims** for code the single maintainer
  controls end-to-end. Change it, migrate the data, move on.
- **A hardware profile governs compute, never retention.** `full/standard/
  lite` decides what the node derives locally (analysis, pre-warm, thread
  caps); it never decides what the node stores. The model axis is the
  owner's switch since 2026-11-19 (`compute.models`, "AI models on this
  machine": `hardware_profile.models` is `on`, `off` or `absent`, read once
  a process before anything imports torch; lite with no model is "Nano") —
  off, nothing stored is removed. How long a loaded model stays is the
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
- **No mocking the database or external enrichment APIs in tests** that are
  supposed to verify DB behavior. Integration tests that run against a real
  pgvector DB catch migration-and-query mismatches that mocks hide.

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
  Design rationale ages well — why libtorrent, why UUID v5, why HTTP on the
  LAN read as written yesterday. What rots is status in the future tense:
  "Phase 3 — next", "not yet implemented", "fix planned", "22 tools". A
  reader cannot tell a stale line from a current one, so when a change
  contradicts a sentence in `docs/` or a root doc, fix that sentence — don't
  open a documentation task. The trigger is a contradiction you can see, not
  "check the docs" on every task. Write status as a DATED FACT ("pair engine
  shipped 2026-07-17") rather than a tense ("next"): a dated line never lies,
  it only ages. The drift a commit-time fix cannot catch — a doc nobody had
  reason to open while the work happened — is what a periodic pass over the
  docs touched by `git log` since the last one is for.
- **Log at the right level.** `logger.debug` for per-row noise, `logger.info`
  for lifecycle events, `logger.warning` for recoverable anomalies,
  `logger.error` for actual failures. Don't log stack traces at `info`.
- **Rate-limit external APIs.** Last.fm: one pace per process for every
  request (`lastfm.lastfm_network`, 0.34 s ≈ 3 req/s, since 2026-09-24) —
  never a sleep in a caller's loop. MusicBrainz's web service: lookups by
  MBID only, one pace per process (`musicbrainz.MIN_INTERVAL`, 1.05 s),
  through the one queue's consumer (`mb_answers`), and only on a node without
  the dump (since 2026-11-07): a 503 or 429 is a short jittered pause, a
  failed connection or an answer that is not MusicBrainz's arms the persistent
  cooldown, and an error tied to one entity backs that item off alone
  (`mbws_queue.attempts`/`not_before`). The one other request is the genre vocabulary
  (`mb_dump_load.load_genre_list` → `musicbrainz.genre_names`, `ws/2/genre/all`,
  which the dump archives do not carry), an item of the same queue
  (`mb_answers.GENRE_LIST`, since 2026-12-01 — asked again after a pause or a
  failure, and the one item a node with the dump asks): queued at every dump
  load, and on a slice-fed node while it has none. ListenBrainz's API for the
  person's own account (`listenbrainz_api`, since 2026-12-05): one pace per
  process (1.05 s — its "one call a second" per client) and its own word on
  the rest (`X-RateLimit-Reset-In` after a spent window or a 429 pauses every
  call). Its export of a history is **the one stated exception to the ban on
  polling**: ListenBrainz offers a client no event for an export it builds
  (it mails the person) and prescribes the schedule its status is asked on —
  30 s growing to 120 s, jittered (`listenbrainz_history._ask_delay`). The ban
  is about our own state, whose mutating party can send us an event; this is
  no precedent for it. One waiter per pending export, persisted
  (`listenbrainz_import.export_*`: a restart resumes it and never asks for a
  second), ended by completed, failed, expired or Disconnect, holding no model
  and no transaction while it waits. Query translation: ASCII queries bypass
  MT entirely.

---

## Data Model Conventions

- **Normalized schemas, not JSONB blobs.** External metadata (Last.fm,
  MusicBrainz, ListenBrainz) lives in normalized tables (`artist_bios`,
  `artist_tags`, `similar_artists`, `album_descriptions`, `lb_recording`)
  with a `source` column or a `dump_version` for provenance. We migrated away from JSONB — functions on JSONB
  get unreadable fast and can't be indexed cleanly.
- **The Last.fm layer is LOCAL-ONLY.** `artist_bios`, `artist_tags`,
  `similar_artists`, `genre_descriptions` carry no seal columns and no
  `imported` flag, and stay out of the sync protocol, the holdings filter,
  carry, the share export and the seed bundle (since 2026-09-19, migration
  019): Last.fm's API terms do not allow redistributing its answers, so
  every node fetches its own by name — the layer is reproducible from the
  API for two calls per artist. The `listeners` count is still read
  LOCALLY as the rarity proxy (announce tail, carry order).
  `album_descriptions` and `album_genres` are local for a different
  reason: albums never sync by UUID.
- **The owner's imported histories — Last.fm's and ListenBrainz's — are
  LOCAL-ONLY and born canonical** (Last.fm's since 2026-09-24,
  ListenBrainz's since 2026-12-05). Connecting Last.fm — and its Sync
  button — walks `user.getRecentTracks` (`backend/lastfm_history.py`);
  connecting ListenBrainz by the person's user token reads the whole
  history once through its export API, then later listens by `/listens`
  down to the watermark (`backend/listenbrainz_history.py`). Both enter
  one waiting room of raw strings (`pending_scrobbles` /
  `pending_scrobble_artists`, a `source` column, kept only until placed;
  `canon.scrobbles.enter_waiting_room`); the canon
  (`backend/canon/scrobbles.py`) places a scrobble only on a canonical
  track — owned, a minted MB slot, or for a recording no album here
  carries (a single, a compilation or live cut, a bonus track) the
  recording's own track, MB's name and length, never its album — after
  resolving its artist from the heard titles and albums (compared by a
  folded key: accents, typography, a store's annotation), and only then
  writes a `listening_history` row with its source, `'lastfm'` or
  `'listenbrainz'` (the track's length as the seconds listened); a reader
  that means "imported" reads `source <> 'sautium'`. No entity is ever named
  after a service's strings or MBIDs, which are hints: a ListenBrainz
  recording MBID places a listen only on a track here that already carries
  that recording and whose title is the listen's (stage A′), and ranks first
  only inside the resolved artist's catalogue. Sautium's own plays come back
  from both (it scrobbles to Last.fm and, with the person's switch, submits
  to ListenBrainz — `backend/listenbrainz_submit.py`, an outbox sent on
  events): "the same listen" is `play_stats.same_listen` (the start within
  10 s, time only — autocorrect renames), and the native record always
  wins; one listen in both histories is one row, under the source placed
  first. Removing one source's history clears the other's watermark and
  reads it again (its copy of a shared listen was left out). Imported
  listens count as engagement like any completed listen; their
  Listening-history cards are generated (`listening_sessions.source`, the
  first listen's) and rebuilt with them. Nothing of it leaves the node but
  the owner's own `.sbk`; the ListenBrainz token is the account's
  (`user_settings`, restored by a `.sbk`, never merged, served by no route).
- **Listening statistics come from ListenBrainz and DO travel.** Track
  popularity left Last.fm on 2026-09-20 (migration 020 dropped
  `track_stats`): `lb_recording` / `lb_artist` hold per-MBID listen and
  listener counts aggregated from the ListenBrainz statistics dump (CC0).
  They are LOWER BOUNDS — the dump carries each LB user's top-1000 list,
  not every listen — so consumers rank by them and never quote them as
  totals. A dump node (`backend/lb_dump_load.py`, opt-in like the MB
  dump, its own `listenbrainz.db_version` marker) serves per-artist-MBID
  signed slices (`desktop/p2p/lb_slice_queries.py`, context
  `sautium-lb-slice-v1:`); every other node runs the shared cycle
  (`desktop/p2p/lb_slice_cycle.py` — launcher AND Docker) for its owned
  and engaged artists, and for a phantom artist when its page is opened
  (`lb_slice_requests`). The ledger `lb_slice_fetches` is versioned:
  requests carry `min_version`, a source's `/health` says which dump it
  serves, and a row older than the newest reachable version is re-asked —
  a signed zero-match included. A SEPARATE family from the MB slices in
  every artefact (context, ledgers, `/api/lb/slice`, `lbdump`/`lbslices`
  capabilities): a node may hold either dump. Widening the blob means
  bumping the context AND wiping every node's ledgers.
- **UUID v5 for all shareable entities.** Same data on different nodes
  must collapse to the same ID. Namespace
  `adc1ec0b-2c81-5e26-9938-a369c6f7a5e1` (in `backend/uuid_utils.py`).
  Formula: `uuid5(NAMESPACE, "entity_type:{normalize(identifier)}")`.
  Covers: Artist, Album, Track, Genre, Tag, EmbeddingModel. `normalize`
  (v2, 2026-08-25) folds typography: apostrophes dropped, every other
  non-word character → space, collapsed — `Hello Dolly!`/`Hello Dolly`,
  `Don’t`/`Don't`/`Dont` are one id; a name that folds to nothing (`!!!`)
  keeps its key form. Identifier-like keys (model names, spec attribute
  keys, registry sources) use `normalize_key` (NFC/lower/trim only).
  **Changing either is an identity migration** — bump
  `uuid_utils.IDENTITY_RULE` with it: every node's backend re-normalizes at
  its next start (`db_migrate`, marker `identity_rule_v{N}`,
  `canon.migrations.renormalize_identities`); the seals bind the uuids and
  get re-signed. **A title's place in its tracklist is an input of a
  track's id** (since 2026-11-26, CANON-TRACKS-1): the k-th position of a
  title in one copy or one release is `song:{artist}:{title}#k`
  (`track_uuid`'s `occurrence`, stored as `tracks.occurrence`; the first
  keeps the plain key; a copy is a folder or its sibling disc folders, a
  position (disc, track, cue start)), so two movements titled alike are two
  tracks (`canon.occurrence`: the scanner's import and re-read, the mint,
  the slots, a copy held in part completed from its bound release); every
  rule that recomputes an id from a row takes it. **A file's title and
  primary artist are a function of the file and MusicBrainz alone** (since
  2026-12-02, CANON-SYNC-1; `canon.occurrence.file_identity`): its tag's
  title less the remaster notes — the one litter; live, remix, a version,
  feat. are distinctions — spelt as the recording it is bound to is named
  where the name says the same words (since 2026-12-04, CANON-SYNC-1B M4:
  the binding is one recording on a node with the dump and on one fed by
  slices, the release each reads a print from is not), else as its release
  prints it where its binding is confident (its recording the track at its
  position on the release its copy is identified to, its length within
  2 s) and the print says the same words (`bound_title`); and its tag's
  artist read at the artist layer
  (`_ArtistReading`, the owner's three layers, artist → album → track, one
  way: the credit never names it): cleaned, a VA placeholder MB's Various
  Artists, a featuring compound's first part, a name MB registers whole
  kept, a compound every part of which MB knows its first part; then ONE MB
  artist, written as its name — by name (&↔and, MB's punctuation, the
  unaccent fold), by alias where the name is no compound, an inverted
  "Last, First" by sort name. Several candidates: the one whose
  discography holds the copy's album, else whose recording of the file's
  title is of its length (2 s), or two of the copy's titles, while no title
  is another's; a name that is one candidate's own MB name is that artist.
  No fit: the canon's looser candidates (a prefix, a reorder, a re-encoding,
  the trigram search — `artist_loose_candidates`, kept under
  `MB_DATA_MARK_SQL`) only by the album. What is left — no fit, an
  undecided ambiguity, namesakes no channel fits ("Jon") — is the AI
  canon's residue: its verdict on the name (`ai_artist_verdicts`, local,
  never travels — the owner's word) is taken there, else the name as read.
  On a node fed by slices (`confirm.required()`) the slice nominates and
  MusicBrainz decides here too: a candidate counts only as MusicBrainz's
  answer for its MBID bears it out (its name, alias or sort name; never a
  refuted pair), written as MusicBrainz names it, and the album, title and
  print channels read MusicBrainz's answers; an answer not here yet leaves
  the tag's spelling and is asked for the artist the file is on, whose pass
  its arrival wakes. An artist row every file left for one row hands its
  MBIDs to that row.
  **The reading is the one writer of a file's track**: the canon's rename
  (`recanonicalize_artist`) and split (`normalize_compound_artist`) leave an
  artist row a file's identity names where it is (`identity.names_a_file`)
  and write facts only (an MBID, members); the AI canon writes a verdict and
  settles. `occurrence.settle_copies` is the one replay: the scanner's import
  and re-read, the end of a canon pass (after an own cascade binding of an
  older matcher the pass did not state again is dropped), a slice import
  that names a file's artist (it wakes that artist's pass), an AI verdict,
  the end of an identity migration, and `db_migrate`'s `file_identity_v1`.
  The folds that read other copies (the B-134 twins, the featuring-credit
  fold) are retired: two copies whose tags say one title are one track;
  whose tags tell them apart, two.
- **A composer is a credit, never an artist role** (since 2026-11-18,
  CREDITS-1): `track_credits` (`track_credit_role`, `composer` alone so far;
  `source` `tag` | `mb` — what the file says is the floor, MusicBrainz's work
  relations the authority). No reader of `track_artists` sees one, so no
  engagement gate and no per-artist fan-out does. `artist_id` is `ON DELETE
  RESTRICT`: every sweep and merge of artists names the table (the scanner's
  prune, the HQPlayer forget, the phantom discard, the un-split GC, the artist
  merges) or fails. A track merge is not guarded so: `track_id` cascades, so
  `_update_track_uuid`, the one track merge, copies the credits itself. The
  tag rows are DERIVED (since 2026-11-21, step 2b; `backend/credits.py`):
  each file keeps the composers its tags name (`raw_composers` on
  `media_files` and `hqp_library_files` — COMPOSER, TCOM, ©wrt, a cue's
  SONGWRITER, HQPlayer's `composer`; split on `;` and a spaced ` / `,
  `Various`, `Various Composers` and `Unknown` read as none — since
  2026-11-22), and `derive_composers` rewrites a track's rows from its owned
  files, best copy first, at every write of them; the name is the artist's
  by the UUID v5 rule (a composer who performs is one row), "Last, First"
  turned by an MB sort name among the MB rows the node holds — the dump's
  or a slice's —, and a value with `, ` a list of its writers unless the
  node knows it whole (an artist row something besides a credit holds, or
  an MB name or sort name it holds: `Earth, Wind & Fire`; since 2026-11-22)
  — on a node without the dump a two-part value whose first part is one word
  (`Debussy, Claude`) is one name as written — not in an unspaced script
  or beside `Traditional`/`Anonymous` —, and a generational suffix
  (`Ray Parker, Jr.`) is part of the name before it (since 2026-11-23,
  LIBRARY-FIXES-1); inside a comma list the last part's ` & ` / ` and ` is
  the list's (`Hans Zimmer, Klaus Badelt & Lisa Gerrard` is three) unless
  that part is known whole, a value without a comma a team (`Lennon &
  McCartney`; since 2026-11-26, B-136); the comma tracks that would now
  read otherwise are derived again whenever MB rows arrive or go. Owned through a credit is owned
  (`sql_queries.ARTIST_OWNED`), never engaged. Nothing of it travels.
- **Album has no `artist_id`.** Artists derived via `track_artists` —
  compilations, features and collaborations work without nullable FKs.
- **Genre is album-grain** (`album_genres`, since 2026-06-17): the filetag
  counts derive from the files' own genre tags (`media_files.raw_genre`,
  since 2026-11-17), the `mb` rows from MusicBrainz.
- **`ON UPDATE CASCADE` on all track/album UUID FKs.** Artist normalization
  rewrites UUIDs when cleaning names — cascade makes rewrites safe.
- **PostgreSQL ENUM over VARCHAR+CHECK** for constrained string columns
  (e.g. `artist_gender`, `artist_vocalist`). Type-level enforcement,
  smaller on-disk footprint, self-documenting schema.
- **`media_files.id` (SERIAL) identifies a FILE; `tracks.id` (UUID) identifies
  the MUSIC.** An owned file is reached by its media_file id, but everything
  above the file speaks the UUID — the canonical queue (`QueueItem.track_id`),
  play tracking, and the whole AI surface (search tools return it, play/queue
  tools take it, `[SAUTIUM_BLOCKS]` carries it). That is what makes not-owned
  ("phantom") music playable through the same tools: it has a track UUID and no
  file, so the player streams it. Never make an AI-facing or queue-facing API
  take a media_file id — that is the mistake that left the assistant unable to
  play anything the user did not own (fixed 2026-08-25).
- **CUE images = N virtual `media_files` rows on one `file_path`**, bounded
  by `cue_start_seconds`/`cue_end_seconds` (NULL for regular files, end NULL
  = to EOF; `UNIQUE NULLS NOT DISTINCT (file_path, cue_start_seconds)`).
  The cue governs the image (scanner reconciliation supersedes whole-image
  rows + their analysis); a slice is always consumed as its own resource —
  ffmpeg `-ss/-t` locally, a cached FLAC cut (`flac_slice_path_for_file`)
  for HQPlayer/DLNA/browser. The chromaprint is per-slice. See
  `PROGRESS.md` § CUE images.
- **The zero-shot values are derived, not stored** (since 2026-11-10).
  Moods, the vocal score and danceability are `zero_shot_scores` rows the
  DATABASE derives from the segment embeddings a node holds — per segment
  the softmax within each label set, per embedding the mean over its
  segments (`zero_shot_derive`, kept by two statement triggers on
  `embedding_segments`) — against label embeddings that ship with the
  release (`backend/zero_shot_labels/labels.json`, its digest pinned in
  `backend/zero_shot.py`). They never travel and are never signed. Presence
  is a read-time threshold in `zero_shot.py`; gates read `zero_shot_scores`,
  display reads the `track_zero_shot` view. A bundle holding a segment
  that is not a unit vector (norm outside 0.99..1.01) derives none, the
  import gate refuses one, and since 2026-11-11 the node's own passes save
  none (`embeddings._persist_analysis`, by the gate's own `is_unit`: such a
  track's new embedding is not saved — one it held before stays, and its
  features and instruments are saved all the same — with an error in the
  log and in the pass's count). Discovery,
  search, Now Playing, the assistant and the CLI read these; no analysis
  writes them and no record carries them (since 2026-11-10, the records'
  cutover below). The thresholds were set
  2026-11-11 from a measurement on a real library of ~41 000 tracks: one
  per mood (`MOOD_MIN`, a map, 0.048..0.089) and 0.48 for danceable, each
  the threshold at which its gate passes the share of that library's
  tracks the stored value passed, to the rounding of the threshold to three
  decimals (under 0.2 points of share). **There is no vocal/instrumental
  class**: the vocal score does not separate singing artists' tracks from
  instrumental ones (AUC 0.67), so it is shown as a number and nothing
  derives a class from it —
  for vocal/instrumental queries, use `artists.is_vocalist` (classified from
  bio keywords). See `PROGRESS.md` design decisions.
- **A record version per kind** (since 2026-11-10, `record_sig.py`): the
  segments v3, the features v4 (`audio_features`: tempo, key, the amplitude
  block — the nine fields of `FEATURE_ORDER`), the instruments v1, a record
  of their own in `track_instruments` (the AST+PaSST tagger's raw score per
  label, `analysis_version` the tagger's methodology). A kind's format
  changes without touching another's seals; an older format of a kind is
  refused at the import gate, never shimmed. A node's first start on that
  release ran the cutover (`db_migrate`'s `analysis_records_v4`): its own
  features re-sealed in v4 and instruments in v1 with no audio decoded,
  other authors' features and instruments deleted (they come again from
  their authors), the grids a registration had flipped split back onto
  their imported twins; it fails closed while no key of the node resolves.
  An imported record of a newer methodology replaces an imported one of an
  older, never a first-hand one (`sync_queries.KEPT_RECORD`), and only up to
  the methodology this release computes (`record_sig.FEATURES_ANALYSIS_VERSION`,
  `INSTRUMENTS_ANALYSIS_VERSION`): the gate refuses a newer one, so no seal
  over a version no release makes replaces every imported record of its kind.
  Two passes make them, one decode a track each (since 2026-11-11): the
  **sonic pass** (segments + features — `embeddings.AudioEmbeddingGenerator.
  sonic_pass`, every profile with the ML stack, lite included) and, after
  every track's sonic pass, the **instrument pass**
  (`audio_analysis.AudioAnalyzer.instrument_pass`) behind the owner's switch
  `enrichment.instruments`; each registers before it computes and skips what
  the material group holds at a rank no lower (`provenance.held_in_group`).
- **A binding names its matcher** (since 2026-11-19, CANON-CLASSICAL): the
  `track_mbid` record is v3, its payload carrying `matcher_version`
  (`record_sig.MATCHER_VERSION`, 2 — the matcher that reads a classical
  album: the numbers in a title, the timed cascade — a track's length
  beside its recording's, the album's own group before timed over
  lengthless —, the positional pass; 3 since 2026-12-01, CANON-COST-2: a
  candidate's MB track whose recording another credit names is a
  candidate, and a grouped album's own tracks come first — in the
  cascade's re-pick, the one at the file's position first, and in the
  track layer's stamp, now per file and after the pass's album layer — a
  group track with a length only within the layer's tolerance; an album's
  group set or changed wakes the track-only artists of its files
  (`trg_albums_group_wakes_track_layer`); `db_migrate`'s `canon_cost2_v1`
  woke the owned canon).
  The gate refuses a binding without one or above this release's; an
  imported binding of a newer matcher replaces an imported one of an older,
  never this node's own, and the sync asks for no binding of a track that
  holds one (`sync_queries._LACKS`: nothing pulled only to be dropped). A node's first start on that release deleted the imported
  bindings and shed its own seals (`db_migrate`'s `track_mbids_v2`, no key
  needed: `imported` tells them apart) and woke every owned artist's canon
  (`canon_classical_v1`); the canon restates its own rows of an older matcher
  (`content._LOCAL_BINDING_WINS`) and drops the ones no file of the track
  carries. The scanner reads a TITLE of several values as one
  `Work: Movement`, drops a rights society from a publishing credit
  (`Society / status`; `backend/rights_societies/rights_societies.json`,
  MusicBrainz's labels of type Rights Society less those that are none,
  made by `scripts/make_rights_societies.py`) and keeps
  the barcode; a file read by an older reader (`scanner.TAGS_READ_REV`) is
  read again by the next scan that meets it — a node whose mount sends no
  events queues one at its start until a whole walk has read the library
  under that reader —, and a track whose files now name two or more
  identities is split. The **positional pass** (`canon/positional.py`, after
  the cascade, on the copies it left without a group) binds a copy to the
  one release group of its bound artists whose release's — or one medium's
  of a release of several: a box's disc fits the box's group too — every
  position fits the file's length (Digital Media 0.5 s, or [−0.5, 1.5) s where MB
  keeps whole seconds; every other medium 2 s), `mb_match_confidence =
  'positional'`; MusicBrainz's special-purpose artists are never its
  candidates; the album's copies are asked together (one group per album),
  an album still arriving waits as in the cascade, and a copy it abstained
  on is asked again only when what it was asked with changes
  (`album_variants.positional_asked`).
- **A copy at the HQPlayer is a VARIANT, and "owned" means `owned_files`.**
  Since 2026-09-27 an album's copy in the library of the HQPlayer the node
  drives (a disk on an Embedded box, a mounted share, a hi-res subset copied
  there) is an `album_variants` row with `location = 'hqplayer'` +
  `hqp_endpoint_id` → `hqp_endpoints` (the library's identity: a name, what
  HQPlayer reports about itself, the library hash the last sync saw — the
  same library at a new address keeps its row, an address is never an
  identity; an HQPlayer 5, whose protocol has no hash (`hqp_library.speaks_5`,
  by its `<GetInfo version>`, since 2026-12-02), is known by its address and
  synced whole at its first answer to the node (once a link); imported =
  `last_synced_at`; forgotten only
  by the owner's explicit "Forget this library"),
  its files in `hqp_library_files` (media_files' mirror without bytes: no
  analysis source, no CUE slices, no cover extraction; the canon stamps
  `recording_mbid` on both). It reaches the catalogue through
  `scanner.import_metadata` with an HQPlayer `FileSink` (`hqp_library.sync`),
  so identities land on the tracks a local scan minted. Presence, coverage,
  engagement and orphan rules read the `owned_files` view — never
  `media_files` alone — and per-file things (analysis, `file://` paths
  HQPlayer opens) stay where the bytes are. When that endpoint is the active
  output its variants outrank local ones; elsewhere an HQP-only track
  streams like a phantom. The queue keeps identities across an output
  switch and re-reads each slot's way in for the new output
  (`QueueItem.play`, `playback/substitute.py`: a rip here, this
  HQPlayer's copy, else a lazily fetched stream) — `source` is the origin,
  which no switch touches; since 2026-09-30 it changes only when its file
  leaves the library (the `media_files` delete trigger wakes
  `PlaybackManager.rebind_files`: a live copy of the track, else the track
  itself, streamed) and, since 2026-11-09, when its file's copy is away
  while a copy of the track is here (it moves to that copy). Since
  2026-11-24 a slot's way in is also read again when the folder its file
  lies in stops or starts answering (`scanner.gone_prefixes`, the process's
  recorded observation — one look a folder of the library since
  2026-11-26, LIBRARY-FOLDERS-1; its change is the queue's event,
  `PlaybackManager.reach_changed` — the slot the output sounds is read when
  the output leaves it), and a file that does not open here now — its
  folder not answering, its copy away, or the file itself not found by the
  one look a start takes at the file it would open (`substitute.observe`:
  the latest look's observation, never a second definition of "here") — is
  never a way in: the slot keeps
  its origin and streams like a phantom, the demo channel's one listen
  included, or is refused where nothing streams (`sql_queries.HERE`; the
  play routes' one split, 409 `not_here`), and is its file again, with no
  question, when the file is back. A slot an automatic fill queued as the owner's own
  copy (radio, Play similar: `QueueItem.own_fill`) never streams for want of
  that copy unless `radio.streamed` is on — it is a gap of its slot until
  the file is back. A listen in progress is one listen across the canon's
  rewrite of its track's uuid: the rewrite says so with its wake, and a
  slot bound to a file and its open listen follow in one step
  (`tracker.follow`); a streamed slot keeps the uuid it was queued with
  (its outputs know its stream by it), and its listen is written on the
  track that uuid is now — the rewrite keeps its word in its own
  transaction (`track_rewrites`, read by `play_stats.track_now_sql`), and
  the save locks the track's row as the rewrite does
  (`play_stats.TRACK_LISTEN_LOCK_SQL`) — since 2026-12-05 (B-146); the stored
  queue is moved through the map at the backend's start, which drops what
  it read: the map lives one process's life. A slot that is a file is read by its `media_file_id`, never by
  the track uuid its enqueue saw (the canon rewrites it). How an owned file reaches HQPlayer is read off its
  address, never configured (`_stream_mode`, `auth_hmac.is_own_address`):
  on this machine by path, anywhere else as a stream from the media proxy
  — a share the HQPlayer would mount is an extra setup for the same bytes,
  so there is no mount mode. Only an HQPlayer on another machine has a
  library of its own (an Embedded box, a Desktop on a second computer —
  `has_own_library`, by address); one on this machine reads this node's
  folder and is never synced. No path
  mapping of a moved disk: the sync adds the copy, and a Rescan then asks to
  remove the local copy as one found again at the HQPlayer (before the
  sync, the local copy is away); the UUID keeps the analysis. Since 2026-09-28 `hqp_endpoints` is
  also the registry of every HQPlayer the owner picked (`hqp_library.
  register`, a Desktop included): the Output picker lists each one found
  by the network scan (HQPlayer's own `<discover/>` datagram on UDP 4321,
  sent unicast in the same sweep as the DLNA M-SEARCH — broadcast dies at
  the docker bridge) or added by address (one "Add device by address" for
  HQPlayers and renderers, HQPlayer probed first), and tapping one makes
  it the HQPlayer the node drives; its screen syncs its library. This
  machine's aliases (`localhost`, `host.docker.internal`, its LAN address)
  are one HQPlayer (`address_key`); there is no connection editor. The
  HQPlayer a node drives is ONE fact, the saved pick (`hqp_library.driven`,
  since 2026-11-22): with none picked there is no link and no connection —
  the environment's `HQPLAYER_HOST` and any default address are dialled by
  nothing (an install older than the picker had its choice saved once,
  `db_migrate`'s `hqp_choice_v1`), an unset `output.type` is this device to
  every gate, and the link's own connect refuses an address that is neither
  chosen, registered nor being probed by the person's own look
  (`HqpLink._may_dial`).

---

## Migration & DB Workflow

- **Schema = `desktop/migrations/001_initial.sql` + numbered deltas.** 001
  is the fresh-install baseline and the single readable source of truth —
  fold every schema change into it AND ship the same DDL as an IDEMPOTENT
  `NNN_<change>.sql` delta for the external nodes that already ran the
  earlier files. One runner applies pending files on every node; never
  ALTER a node by hand. The runner, data-migration steps, the rehearsal
  database and the ENUM change sequence load with `desktop/migrations/`
  (`.claude/rules/db-migrations.md`).
- **pgvector parameter binding**: `text("... <=> :qvec::vector ...")` plus
  `db.execute(sql, {"qvec": _to_vector_param(v), ...})`. The double-colon
  cast is mandatory.
- **Batch inserts** via `psycopg2.extras.execute_values` with 500 rows per
  batch. A single connection per sync run, not per category.
- **`regexp_count` escaping**: double-escape word boundaries in Python
  strings (`'\\yword\\y'`), single-escape in raw `.sql` files (`\yword\y`).

---

## Enrichment Pipeline Conventions

- **Incremental by default.** Query for "what's missing", process that,
  commit. Never re-process data that already exists unless `--force`.
- **Per-track processing**, not batch-by-batch — gives resumability and
  error isolation. A failure on one track must not stop the run.
- **Each step checks its own precondition.** The bio step
  (`background_enrichment._step_missing_artists`) picks only artists with
  no Last.fm bio and no recent verdict (`sql_queries.ARTIST_BIO_DUE`, the
  same for an opened composer's page and the manual run: "not found",
  "found, no bio" or an error); the gender and vocalist
  classifiers (`LastFmService._update_artist_gender`,
  `_update_artist_is_vocalist`) run only on a bio just stored, etc.
- **Explicit per-step stats.** Return a dict of `{step: count}` and log
  totals at the end — the caller is usually the launcher UI or a CLI
  progress callback.
- **Anything that fans out per artist must be gated on HUMAN ENGAGEMENT** —
  an OWNED file (`track_artists JOIN owned_files` — here or at the HQPlayer) or a COMPLETED listen
  (`listening_history.completed AND NOT skipped`, the scrobble rule) — never
  on `track_artists` alone: phantom tracklists made that column meaningless
  as "in catalog". Both signals are linear in user behavior, so a minted
  similar-stub only becomes a seed via a new human listen — no transitive
  expansion. Last.fm similars (`lastfm.backfill_similar`, the background
  `similar` step) and the sync's core pull (`sync_queries.split_engaged`)
  carry this gate — an imported Last.fm scrobble or ListenBrainz listen
  placed on a canonical track is such a listen; the DHT announce tail is gated differently — on
  held analysis ("serveability", `ANNOUNCE_TAIL_SQL`), which name-only
  stubs never enter, and on the SIZE of the network (`desktop/p2p/network_size.py`:
  per-artist keys are announced AND searched only past ~1000 reachable
  nodes — below that the node key lists everyone and a per-artist key can
  name nobody it doesn't; the rare search set is the ENGAGED artists with
  an audio gap, never the phantom layer). Tail announces and rare lookups
  share one traversal lane in `dht_service` — one initiation per ≥3 s,
  alternating. Without a gate every hop multiplies by ~50 Last.fm entries
  and the pipeline walks all recorded music. The background Last.fm bio
  step (`background_enrichment._step_missing_artists`) is one hop wider by
  design (2026-08-28): engaged, OR an MB anchor (`artist_mbids`), OR an
  edge in `similar_artists` — the discovery graph around engaged artists,
  whose pages have a bio before anyone opens one; a tracklist's name-only
  credits carry neither (on the master, 2026-11-28: 84 of the 384 599
  artists with no bio pass it). An artist Last.fm does not know is asked
  once in 90 days: the verdict's `updated_at` is when it was asked; so is
  one it knows and has no bio for — an answer that is its link line alone
  is no bio (`lastfm.bio_text`, since 2026-12-05: the row keeps its page and
  counts, the text is not stored, and the embedding pass embeds what a
  person reads, without Last.fm's licence tail).
- **Background work waits while HQPlayer plays on this machine** (since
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
  connection closed and resumed by Range —, a checksum's block, a table, an
  index build, a staging batch; `dump_common.Hold`): those past the first
  COPY under its own load lock — its try-lock readers back off as for the
  whole load, its blocking takers (a slice import, a slice rebuild) wait the
  listen too — and the downloads before it is taken. What never
  waits: playback, the queue, the tracker and scrobbles, the Web UI and the
  assistant, a person's Scan, a backup a person starts (`backup create
  --now`: the Web UI's and the launcher's button; the weekly task waits —
  since 2026-12-01, B-214 — and gives its place to a person's that comes
  while it waits: its part removed, the person's file its result, standing
  for the week — B-244), an artist page's LB request, serving peers (a
  carry push included), chat and Support, the DHT's key re-announce.
- **A dump's automatic update runs at night** (since 2026-11-30,
  DUMP-NIGHT-1; before it, once at the backend's start): one window for both
  families (`dumps.window_start`/`_hours`/`_zone`, 03:00 for four hours in
  the IANA zone the person's browser named when they set it — none yet: the
  machine's own time), one thread (`dump_job.NightlyCheck`) that sleeps to
  its start — the time the person chose is the event — asks each family's
  mirror once and queues what is newer to begin only inside the window; a
  load running at its end goes on. A backend started inside the window
  checks at once, one started outside it waits for the night.
- **Streaming follows the streaming library's switch** (since 2026-11-19):
  `streaming.service.follow_switch` brings the providers, yt-dlp's build and
  its refresh loop up and down with `discovery.phantom_layer`, at the start
  and when the switch moves; `STREAMING_PREVIEW_ENABLED=false` is a
  deployment's own off, never a second switch for a person, and so is
  `STREAMING_PREVIEW_ANALYZE=false` (a line of every compose file since
  2026-11-30): a stream still plays, and the node neither analyses its
  audio nor fetches and embeds its lyrics.
- **Streaming is a demo channel, and an excerpt is nothing.** The core
  provider (YouTube, `manifest.demo_limited`) streams a track in full at
  most ONCE — the listen is spent past 90 % (`demo_plays`, life data;
  `backend/streaming/demo.py`) — after which the track plays as the
  catalog's 30 s clip (`deezer_preview`, `manifest.excerpt`), the same
  fallback as when the core channel is missing or has nothing. A
  bring-your-own full-length provider is never limited. An excerpt
  (`FetchedAudio.excerpt`) is refused by `PreviewEnricher` before any
  write, decode or provenance row and ignored by the play tracker: no
  analysis, no listen, no scrobble. The ledger has no settings toggle — it
  is the product's legal posture, not a preference. A stream the enricher
  takes waits for its analysis on disk (since 2026-12-01, MODELS-RUN-1):
  `data/stream_spool/`, beside the transcode cache and never its LRU's
  victim, 2 GiB, its files the node's own, opened by no route, token or way
  in of the queue — analysis's input and nothing else, fingerprinted where it
  lies — and gone at its job's end.
- **P2P-facing settings** (all in `user_settings`, defaults in
  `backend/routers/settings.py` `_DEFAULTS`): `sync.pass_on` ("Pass on what
  this node holds", since 2026-11-19 — the serving side of sharing, split
  from the taking side: off, the node still asks and takes, and answers no
  peer sync route, says `sharing: false` and nothing of what it holds in
  `/health`, beacons and announces no tail and offers no carrier anything;
  default on, on every node — since 2026-11-22 a node born Nano passes on
  too, and its preset turns only `p2p.relay_enabled` off (a node born Nano
  before that keeps the off its birth wrote); shown only where it is off or
  the node is Nano), `sync.announce_limit` (rare
  artist DHT tail; 150 = half the traversal lane, announced only under the
  computed `p2p.rare_mode`), `sync.carry_limit` (foreign TRACKS carried, ~46 KB
  each), `p2p.relay_enabled` (relay role), `enrichment.reanalyze_imported`
  (re-derive first-hand analysis over P2P-imported — default off: the
  sync's whole point is not doing the work twice; an imported record of
  another material than the owned file's — another length, another print
  group — leaves the file pending whatever the switch says, since
  2026-12-02, CANON-SYNC-1), `enrichment.instruments`
  ("Recognise instruments" — the instrument pass and the tagging of
  streams; a computed default, on for full and standard, off for lite;
  off, the node computes no instruments, removes none, and still pulls,
  serves and carries other authors'), `p2p.gate_mode`
  (`off|shadow|enforce`, default `shadow` — the admission gate prices
  strangers' requests in 64 MiB tasks; arming is a release decision, see
  P2P-SYNC-INTEGRITY.md § "Pricing formula v1"), `support.diagnostics_enabled`
  (default on: answer the master's signed diagnostic warrants and send
  content-free event reports — every node's one shipper does both, the
  launcher's and, since 2026-11-21 (B-99), a Docker node's that owns its peer
  surface, the same worker (`desktop/p2p/diag_worker.py`); on a Linux Docker
  node the machine's facts and the containers' logs come from the host
  agent's `diagnostics` — silent for facts about the node alone, the
  switch and the "Support" row are the disclosure; a warrant that also names
  conversations, logs or playback traces waits, whole, for the person's own
  ticks on the request sheet, since 2026-11-04; P2P_NETWORK.md § "Support
  diagnostics").

---

## Docker & Runtime Layout

- `sautium-backend` owns **play tracking** (`listening_history` + `local_play_stats` + Last.fm scrobbling) inside its status poller — keyed source-agnostically on `track_id`, so streamed phantom plays track like owned files. There is **no separate tracker daemon** (consolidated 2026-06-30; the old `sautium-playback-tracker` was retired).
- **The code is read-only to the node** (since 2026-11-15, PI-NODE-2A; the
  design session's answer of 2026-11-03): every compose file mounts
  `./backend` → `/app:ro` and `./mcp` → `/app/mcp:ro` — a node that could
  write its tree could pin, outlive or undo an update and decide the next
  image built from it. What the node writes has a bind of its own:
  `./backend/data` → `/app/data` (its own source, so Docker makes it; the
  `./data/*` folders under it as before); `generated_eq` and the registry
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
  off — both since 2026-12-02, AGENT-PIN-1), and no CLI updates itself (`DISABLE_UPDATES`). No keep-file in a folder a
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
- **The node's agent sign-ins are its own** (since 2026-11-16, B-94): every
  compose file mounts `./data/claude` → `/home/agent/.claude` and
  `./data/codex` → `/home/agent/.codex` (the CPU image's files since
  2026-12-01, CODEX-PI-1; the bridge files keep
  `./data/claude_sessions` over `projects/`, the chat history's old place),
  never a host user's `~/.claude`/`~/.codex`: a node that could write those
  could leave a hook or an MCP command that runs on the host at the
  person's next use of the CLI. The node signs in from the Web UI
  (`desktop/agent_login.py`); the person's own CLI keeps its own sign-in.
- **The Linux file runs the backend on the host's network** (since
  2026-11-15, `docker-compose.pi.yml`): `network_mode: host`, PostgreSQL on
  its bridge published on loopback; `cap_drop: [ALL]` with only the
  entrypoint's hand-over and drop added back (never `NET_RAW`: in the host's
  namespace it would let the container sniff and spoof on the LAN); the
  node binds 8800 (`UVICORN_PORT`), 8830 and 8831 on IPv4 itself, as a
  launcher node does, and sees its own addresses (no `SAUTIUM_HOST_IPS`
  literal to rot). Behind a trusted front the peer surface binds loopback
  (`SAUTIUM_HOST_NETWORK`).
- **The host agent** (Linux, since 2026-11-15; `scripts/host_agent.py`,
  `backend/host_channel.py`): what a container cannot do for itself —
  `check`, `update` (a release the installed tree's own chain walk verifies,
  in a container with no network; the image the release names by digest,
  pulled — or built from a tree git made, where it names none for the
  install or no registry serves it (the bullet below);
  a copy of the database beside it, in its own container, and the way back
  — after any failure past the node's stop, and at the next start for an
  update a run did not finish; a release that did not start is not tried
  again for a day; since 2026-11-29 what needs no build is asked before the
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
  `sautium-hqplayer.service` made —, and `hqplayer-set.<key>.<value>`, the
  settings its control does not reach written to `settings.xml` and its Qt
  `.conf` from the agent's allowlist with HQPlayer stopped, a copy kept,
  read back, put back on a failed start; no volume key; the node hears its
  DAC leave and return by the kernel's uevents and restarts a wedged
  HQPlayer at the return, `backend/hqp_here.py`) — asked by the NAME
  of an empty file in `./run/requests`,
  the one folder of the agent's a container writes. **The host's side never
  opens a path a container can write**: the folder is emptied by handles
  (links unlinked, FIFOs never opened), its own files live in `./host/`
  (bound into no container), the answer goes back through the node's API
  on loopback signed with the channel's key (`./host/agent.env`; the
  middleware admits it on `/api/host/answer` alone), never `.api_secret`.
  User units (a path unit, a one-shot service, the probe and the restore
  units); a starter in `./host/bin/` that runs the checkout's body, updated
  by the body only under PI5-PLAN's four conditions with `OnFailure=` as the
  floor. Lingering is the owner's one root line.
- Launcher tree mounted read-only: `./desktop` → `/app/desktop:ro`, so the peer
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
  answered no warrant and sent no report) and the DHT,
  `desktop.p2p.dht_service`, instead of mirroring them.
  Anything the two surfaces must agree on *exactly* — the
  seal-verification gate, the carry SQL, the DHT announce query, the walk —
  lives there and is imported, not copied.
- Identity documents: `./data/node_identity` → `/app/data/node_identity`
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
  with an `error` naming both keys.
- HQPlayer Desktop's data folder: `${HQPLAYER_DATA_DIR}` → `/hqplayer:ro` in
  every compose file (since 2026-10-02; four since 2026-11-09, with the Linux
  arm64 `docker-compose.pi.yml`) — the playback diagnostics read
  HQPlayer's own log there, and the DSP measurements its CUDA offload
  (`settings.xml` + `HQPlayer*Desktop.log`, nothing else); unset, an empty
  folder and the diagnostics say where the log is.
- **A node the console setup made reads its music under roots** (since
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
  a Rescan did not find where its folder answers, and a folder that does not
  answer is **not connected** (its albums play as a phantom does, a warning
  toast at its onset, its dimmed row in Settings › Library). A folder leaves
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
  mounts).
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
- **The node's image is its runtime, and a release names it** (since
  2026-11-30, IMAGE-PREBUILT; `desktop/release_images.py`,
  `desktop/release_images.json`, `docs/RELEASING.md` § "The node's images").
  The CPU image (`backend/Dockerfile.mac`) holds nothing of the node's
  code — no `COPY . .`; every compose file mounts the checkout over `/app` —
  so it is exactly the paths the file lists as `inputs` (the Dockerfile and
  what its `COPY` lines take), three arguments and an architecture. The
  file names one multi-arch index per variant the setup makes
  (`m<MODELS>-a<ASSISTANT_CLI>-s<STREAMING>`) by digest, with a key over
  git's object ids of the inputs at the commit the images were built from:
  a tree that no longer matches its key names no image. The setup and the
  host agent's update pull by digest only, under an empty Docker
  configuration of their own (nobody's sign-in), and take an image only
  when Docker lists the named digest among its own — **a registry is
  trusted for availability, never integrity**. Where the release names no
  image for the install, or no registry serves it, the node builds from
  the tree as before and says why; a machine that cannot build (under
  2.5 GB of memory) is refused only where it can also not pull — after the
  survey, before anything dear, never as the day's try. The list of inputs
  is DATA in the file: the agent that reads a release is the installed
  one, older than it. An input added to the Dockerfile goes into the list
  in the same commit (a test holds them together). Each piece of the image
  is laid in with `COPY --link` from a stage of its own, so the publishing
  builder keeps an unchanged piece's digest whatever moved under it and a
  box downloads only what changed; what must be a `RUN` on the image
  itself comes first, rarest first. The images are built and pushed by the
  owner alone (`scripts/release.py images build`, his builder, his
  registry sign-in): no agent signs in to a registry, makes or reads a
  token, or pushes an image; `release.py tag` refuses a release whose list
  is not its tree's or whose digests do not answer an anonymous request.
  A published image is distributed, so each goes with its sources (since
  2026-12-02, AGENT-PIN-1 Q9, `scripts/image_sources.py`): the list of every
  package in it with its version, and the sources of its GPL and LGPL
  packages at those versions (Ubuntu's source packages, PyPI's sdists) and,
  since 2026-12-02 (AGENT-PIN-1 Q13), of the copyleft libraries the wheels
  carry — every ELF file of a distribution's RECORD but its extension
  modules, identified by `scripts/bundled_libraries.json` (licence; for a
  copyleft one the source of the build it carries, by digest; an unknown
  library or version stops `images build` by name; since 2026-12-04,
  IMAGES-PREP-1, the libraries linked statically into one — mpg123, LAME and
  the Xiph codecs in soundfile's libsndfile — named by the build, the file's
  own digest) into `/bundled/`, one
  artifact `<variant>-<key12>-sources` in the image's repository, its digest
  the entry's `sources` — still format 1: a box's reader passes over the key
  and never pulls it; `tag` refuses an image without it, one whose
  `/bundled/` lacks a copyleft library its list names, or one whose label
  says it carries Claude Code. Each CPU image says where its sources are
  (since 2026-12-04): `/usr/local/share/doc/sautium/NOTICE`
  (`backend/image_notice.txt`; the sources' reference is the build argument
  `SOURCES_REF` that `images build` passes, an image built where it runs
  says it has none), and beside it every licence text the table pins,
  fetched by digest in a stage a test holds to the table.
  The CUDA release image (`backend/Dockerfile`) is built where it runs and
  is none of this.
- Build identity: `./.git` → `/checkout/.git:ro` in every compose file
  (since 2026-09-21; at `/app/.git` until 2026-11-15, `SAUTIUM_CHECKOUT`
  names it). `config.build_identity()` is the one reader — `/config`,
  the backup manifest and the share export report the running commit through
  it; HEAD is read from `.git` by hand (`desktop/updater.head_commit`), never
  by spawning git. Since 2026-11-24 it also names the release the checkout
  is ON (`head_release`: the tag of the version the tree states, naming
  HEAD's commit, read by hand the same way) — what the start line,
  `/config`'s `app_version` and the API's version say; off a release a node
  says its commit alone, and no constant says a version.
- **Never bake models into the image.** Cache lives on the host, survives container deletes.
- **Restart backend after model/prompt changes**: `docker restart sautium-backend` then check logs for "Application startup complete".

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
   container is down; the launcher auto-creates its firewall rule
   "Sautium (TCP 8832,8833)" (profile=any). Same LAN-only rules apply.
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
   networking, else `python -m desktop.portmap map 8801` or a manual
   forward; both map only a port answering as the peer surface).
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
   bind-address layer is enough.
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
   sealed — through
   one helper each side (`routers/auth.boxed`, `Sautium.auth.boxed`),
   and the route refuses the plain body. **A paired browser is the
   owner** (the owner's decision of 2026-12-01, STEP-UP-PIN-1 §7; it
   replaced the step-up of 2026-11-18): the changes that act outside the
   node and outlast "Sign out everywhere" — the account email, an invite
   link with rights or any widening of a link, the AI key, an agent's
   sign-in — ask for nothing more than the device token; each is said on
   every page as a report (`routers/settings.report_change`: what, when,
   the address only where the node sees the real one) and undone where
   it shows, and pairing says what it gives. Only a change of who the
   node is still asks — the account's password, or on an account with no
   password the host's pairing code (`routers/auth.vouch_identity`). The
   pairing door stays the boundary: a browser gets its token only by the
   host's code or the password. Signing
   itself never needed the transport — the token never travels. Do
   not add a self-signed listener back "for security": it adds a
   warning and no protection the box does not give. TLS for the Web
   UI is a deployment front with a real name (Tailscale Serve, a
   reverse proxy) in front of the HTTP port, its name listed in
   `SAUTIUM_ALLOWED_HOSTS`. `backend/tls_gen.py` now mints only the
   Docker peer-surface cert (pinned to the node key; the SAN is static
   because peers never read it), and the launcher never generates a
   certificate for the backend. Secure-context browser APIs
   (`crypto.subtle`, `navigator.clipboard`, `getUserMedia`, service
   workers) are unavailable on the http origin: HMAC comes from
   `sha256.js`, copy has an `execCommand` fallback, and anything
   needing a microphone would need the TLS front.
9. **Every HTTPS client in the node's code verifies through the operating
   system's own trust** (since 2026-12-02, TLS-TRUST-1, B-250: a fresh
   Windows refused the seed's certificate — Python's default context
   trusts only the roots the machine's store has cached, and Windows
   fetches a missing one for its own chain engine alone).
   `desktop/tls_trust.context()` is the one policy — `truststore`
   (CryptoAPI's chain engine on Windows, the Security framework on macOS,
   the system store on Linux), certifi's bundle where it cannot run — a
   fresh context per client (truststore holds its lock across a
   handshake; pylast's one module-wide context is the exception, two of
   its overlapping requests waiting for each other's handshake), passed to
   each: `context=`,
   `verify=`, `TCPConnector(ssl=)`, an SDK's `http_client`, pylast's
   `SSL_CONTEXT`. Peer TLS keeps its pin (`peer_auth`), the loopback its
   plain HTTP. No new `verify=False`, `CERT_NONE` or fallback to an
   unverified call: `tests/test_tls_trust.py` holds every client to the
   policy and names the few that are not, each with its reason — among
   them the unpinned `/health` probes that trust nothing they read
   (`lan_discovery`, `upnp_service`; `mb_discovery`'s reads of a slice
   source are pinned since 2026-12-05, B-257). What fetches
   through a TLS stack of its own (huggingface_hub and lyricsgenius by
   requests and certifi, the yt-dlp build, git, pip, the agent CLIs)
   verifies with its own roots, outside this policy (O2).

**Before any public release, multi-user deployment, or remote-access
feature** (Tailscale exposure, "headless mode", reverse proxy), the
rules above are no longer sufficient. HMAC over plain HTTP as
currently deployed is LAN-only by design: a node has exactly ONE
account — device tokens tell browsers apart, never people, so there
is nothing to grant, revoke or audit per user. Public exposure needs:
real per-user credentials, TLS from a front with a real name
(Tailscale Serve, a reverse proxy, a CA-signed cert), and a token
lifetime shorter than "forever, until someone bumps the epoch".
Revisit this section then.

---

## Public repository rules (the tree is public — every commit ships)

1. **Provider vocabulary follows the architecture.** Streaming providers are
   plugins behind a registry, so core code, UI copy and docs name the ROLE —
   "a lossless provider", "a provider plugin", "lossless before lossy" —
   because core genuinely is bound to none of them; a brand name there would
   describe coupling that does not exist. Where an integration IS real, name
   it plainly, with what it gives and on what terms: the **Deezer public API**
   for artist images, catalog lookup and 30 s previews, no auth
   (`deezer_photos.py`, `covers.py`, `streaming/deezer_catalog.py`,
   `streaming/deezer_preview.py`); **YouTube** as the demo channel
   (`streaming/demo.py`). Credit each one in `THIRD_PARTY_NOTICES.md` — a
   lawful call to a public API is attribution, not exposure. Data literals
   stay as they are (`origin='deezer'`, provider ids, enum values) — never
   rename stored values.

   What must stay out of the tree is a **capability, not a name**: credentials
   for someone's paid account, stream decryption, or bulk retrieval of a
   licensed catalog. This project does none of that — the ledger in
   "Enrichment Pipeline Conventions" (one full demo listen per track, then a
   30 s excerpt) is the posture, stated openly rather than worked around. A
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

The web UI lives in `backend/static/`, served directly by FastAPI.
**Vanilla HTML + CSS + JS, no build step, no npm, no framework.** Keep
it that way — we rejected a React migration in favour of this
simplicity, and Claude Design's handoff format is plain HTML anyway
(see `docs/design/reference/claude-design-bundle/README.md`).

The conventions — design tokens (`backend/static/tokens.css`), the
locked design-pixel scaling model, typography, the reference-first
workflow for implementing a screen, navigation, and the view-layer
split (`app-shell.js` / `player.js`) — live in
`backend/static/CLAUDE.md`, loaded whenever you touch that directory.

One rule is binding everywhere, so it stays here: **never call
`alert()`, `confirm()`, or `prompt()`** — they render in OS chrome and
break the design language. Use `window.confirmDestructive()` for a
decision, `window.notifyDialog()` for an instruction that must not be
missed, and `window.notices.toast()` for everything else — a passive
toast takes no pointer events and never blocks the user (see
`backend/static/CLAUDE.md` § Notices).

---

## Key Files

| File | Purpose |
|------|---------|
| `scripts/setup.py` (`./sautium`) + `desktop/machine_tier.py` | The console setup of a Linux Docker node (checks, the release — never one older than the version HEAD's tree states, and none at all once the host agent is installed: then the release is the agent's, since 2026-11-25 —, the birth preset read off the machine by the one tier rule the backend and the launcher share, `.env`, the roots override, the build, the host agent, the start, the last screen with the setup code and its QR; `status`, `roots` (since 2026-11-22), `pair`, `identity export|import` (since 2026-11-26), `hqplayer` (since 2026-12-01), `update`, `remove` — every QR drawn by `backend/pairing.present`, its value as text under it; the automount's rule, unit and script, and the `/etc/fstab` line that mounts one music disk at the automount's own point for it, since 2026-11-24): standard library, never root, root steps printed and never run |
| `backend/library_root.py` + `backend/mount_watch.py` | The library's folders (`library_folders`, several at once since 2026-11-26: given, added — the inner refused, the outer merged —, named; the roots, the boundary every named path is resolved against; the picker's listing — a disk is a point a whole filesystem is mounted at, "safe to pull" the superblock's read-only word —; a disk the library never had, counted once a mount and offered for one tap), the mount table's wake for a disk plugged in later and, since 2026-11-22, the automount's word of a volume nothing mounted (`<the automount's folder>/.unread/<kernel name>`: the boot, the type — or, since 2026-11-24, `ambivalent` / `unknown` for a volume no one filesystem is found on —, the label, read bounded and never through a link; its folder watched by inotify; the notice `disk.unread.<name>` and the folder sheet's row) |
| `backend/backup_job.py` + `backend/routers/backup.py` | "Back up now" in the Web UI: the backup CLI as a child of the backend, no password and no step-up (the file is keyed on the node's own seed, since 2026-11-26), the file kept on the node — no route serves it |
| `scripts/host_agent.py` + `backend/host_channel.py` + `backend/routers/host.py` | The host agent of a Linux Docker node (check, update, diagnostics by names alone; the requests folder drained by handles; the verifier the installed tree's own `updater.survey_fetched` in a container with no network; the starter and its update; the user units) and the node's side (the request writer, the answer under the channel's key, `host_requests`) |
| `backend/device_auth.py` | Device tokens (derived from the epoch + the account's random id, `account.json`'s — born with the account, before its key — never stored); a password checked by the account's sign-in hash, never by deriving the key; the account made at once and its key made in the background and followed on its arrival (`create_account`, `rotate_identity`, `decide_new_identity`, `_key_arrived`; desktop/identity_birth) and the boxed credential channel every login/pair/create-account/logout-all/change-identity exchange — and every secret typed in the Web UI — rides, padded to a whole bucket both ways — the Web UI has no TLS (rule 8); `vouch_identity` (the password, or the host's code for an account with no password), asked only for a change of who the node is — a paired browser is the owner otherwise (since 2026-12-01); the new password's edge at every door (`check_new_password`), the time said once at a sign-in (`told_once`), the 140-bit pairing code nobody types |
| `desktop/password_strength.py` + `desktop/password_lists/` | The one password estimate (since 2026-11-25, SEC-S2): zxcvbn 4.5.0 pinned, widened language-free (years to 2050, the account's own words, EFF's list at its uniform rank, Wikidata's famous phrases, a separators pass), turned into the time one GPU takes at the key's actual cost (`node_identity.ONE_GPU_GUESSES_PER_SECOND`, scaled by t·m); refused under an hour, the person's word under a year; the four-word EFF phrase drawn by `secrets`. Every door, the wizard and the Web UI's meter (asked through the box) read it; the lists come from `scripts/make_password_lists.py` under pinned digests |
| `desktop/agent_login.py` | Headless CLI sign-in driver (`claude auth login`, `codex login [--device-auth]` over pipes) shared by the wizard and the backend's `/api/settings/ai/<agent>/signin` — no console, completion is an event; every CLI spawn's updates shut (`UPDATES_SHUT`), and the launcher's install of a CLI at the release's pin (`install_pinned`: `npm ci` of the tree's lockfile, again at a start whose tree moved the pin; since 2026-12-02) |
| `backend/agent_install.py` | Claude Code on an image that does not carry it (since 2026-12-02, AGENT-PIN-1): the lockfile's platform package fetched from npm at the person's pick into `~/.cache/sautium/claude-code/`, run only after its check against the lockfile (`checked`), its install's state and progress as events; the vendor's refusal of a carried version is `AgentAuth.version_refused` in `claude_code.py` |
| `docs/design/POSITIONING.md` | Product positioning + UI design principles (source of truth) |
| `docs/design/INFORMATION-ARCHITECTURE.md` | Navigation model, screen inventory, state flows (source of truth for UI layout) |
| `docs/design/reference/claude-design-bundle/` | Claude Design handoff bundle — visual-intent reference |
| `backend/master_node.py` + `desktop/p2p/master_node.py` | Shipped master identity pins (mirrored), and in the desktop copy alone the role each process's start decides (`decide`, `is_master` — raises before a decision; decided again where the process's key itself changes: an account made later, a rotation): the master exactly when its key is the pin. Paths that act AS the master read the role; "that peer is the master" stays a comparison with the pin. A backend meant to be the master — its database's signing key of record is the pin, or `SAUTIUM_MASTER=1` — whose key is not the pin refuses to start, before anything is written, one `error` line naming the pinned invite code and the one it holds instead (`p2p_identity.master_refusal`, since 2026-11-22, B-113); the trusted front and the username are no signal |
| `backend/invite_tokens.py` | Invite tokens + signed grants (mirrored in desktop/p2p/) |
| `desktop/mb_slice_client.py` | Slice requester — per-name verification against the original author's key and certificate, its own subtree only, clashes (an id under another MBID, an artist's or group's MBID under another id) held back and asked about one at a time, every import indexed with its author and the node that passed it |
| `backend/musicbrainz.py` + `backend/mb_answers.py` + `backend/canon/confirm.py` | MusicBrainz's web service by MBID only (one pace, the persistent cooldown, the project's User-Agent), its answers kept by MBID with the queue that asks for them, and the premises every irreversible canon decision of a node without the dump is re-made on |
| `desktop/p2p/slice_trust.py` + `slice_checks.py` + `slice_rebuild.py` | Slices from any certified author: the subject index, proven and suspected falsifications, the penalties of the slice lanes, the check before passing a slice on, the drop in the verdict's transaction, and the rebuild of the catalogue rows a backend worker runs on request |
| `backend/lb_dump_load.py` + `backend/dump_common.py` + `backend/dump_job.py` | The ListenBrainz statistics loader (stream the archive once, COPY two members into staging, `GROUP BY` into `lb_recording`/`lb_artist`, swap), the download/checksum/index mechanics both loaders share, and the one background-job runner both dump families use (queued one at a time) |
| `desktop/p2p/lb_slice_queries.py` + `desktop/p2p/lb_slice_cycle.py` | The LB slice protocol (per-artist-MBID signed blobs, versioned serve/verify/import, the pending pool — an opened page's MBIDs and a random draw of the owned and engaged) and the requester cycle shared by the launcher's P2PManager and the Docker backend (sources through `slice_sources.py`, `min_version`, one request to a source a minute, an opened page's MBIDs asked at once) |
| `backend/assistant_queries.py` | Catalog queries + result formatting SHARED by both assistant tool surfaces (MCP + `backend/tools/definitions.py`) — one copy, so neither drifts owned-only |
| `backend/notary.py` + `backend/sign_audio.py` | The sealing owner (one thread, woken by every producer of signable state) and its two stages: `sign()` author-signs at once, `stamp()` Merkle-batches + Worker-timestamps on the notary's cadence |
| `desktop/node_backup.py` | Node backup format v2 (`.sbk`: KEK = HKDF-SHA256 of the identity's seed, bound to its public key — whoever holds the seed opens its backups, since 2026-11-26; v1 refused with its words; per-file data key, chunked XChaCha20-Poly1305 with the header as AAD, framed members) + `pg_dump`/`pg_restore` drivers, staged restore opened by the seeds the node holds, the identity folder completed from its own key's backup, selftest on a throwaway seed — shared by launcher and backend (`docs/design/BACKUP.md`) |
| `desktop/node_identity.py` + `desktop/identity_birth.py` + `desktop/identity_file.py` | The identity: `derive_seed`, the ONE derivation (NFKC, Argon2id t=8000 over 128 MiB — minutes, since 2026-11-26), the account file (`account.json`: the sign-in hash, the token's id, the key to come), a random key wherever no password was given; the worker that makes a key once, in the background, its estimate said at its start and its end an event; the identity file (the key, the documents, the retired keys; an optional passphrase), `python -m desktop.identity_file new` the master's random identity |
| `backend/backup.py` | The node binding and the ONE "make a backup": `python -m backup create\|inspect\|restore\|selftest\|export\|import\|merge` on either interpreter (loads `<data_dir>/backend.env` under the launcher), the node's seed from `p2p_identity.load_signing_key` (restore/inspect/merge open with the seeds the node holds, current and retired), the playback signal as a PostgreSQL session advisory lock (`PlaybackSignal` held by the backend, `PlaybackHold` waited on by the job). The weekly task calls `create` (no password, no flag: it waits while HQPlayer plays here) — a contract; a person's roads pass `--now` and run beside the music. The Web UI makes one and downloads none (`backend/backup_job.py`, since 2026-11-19) |
| `backend/share.py` | Share export/import (BACKUP.md Product B): gzip'd JSON lines with a signed trailer, streamed both ways; every sealed record the node holds under its author's seal, structural rows from the seed builders; import through `SyncClient._import_items` (the gate) after a verify pass, default (add phantoms) or `--existing-only` (create no artist/album/track) |
| `backend/life_merge.py` | Own life-data merge (BACKUP.md Product C): `python -m backup merge <own .sbk>` — same-account rule, the dump streamed once through `pg_restore --data-only -t …` into a scratch schema in the live database, keyed union (listens, sessions, friends, messages, chats, gear, comparisons by ear, allowlisted settings, rotation records) in one transaction, unknown tracks wait; `--dry-run` = rollback |
| `backend/play_stats.py` | `local_play_stats` is DERIVED from `listening_history` — the one statement the play tracker and the merge share; never increment those counters in place. Also the one "same listen" rule (`same_listen`, `LISTENS_LOCK_KEY`) and the repair of pre-2026-09-24 naive listen starts |
| `backend/lastfm_history.py` + `backend/canon/scrobbles.py` | The Last.fm history import: the walk into the waiting room (single flight, resumable, event-triggered) and the canon that places waiting scrobbles on canonical tracks (stages A–E, one consumer thread woken by events; `python -m canon.scrobbles --eval / --report` measure it read-only) |
| `desktop/p2p/diag_worker.py` + `backend/diag_node.py` | Support diagnostics on a node: the one worker both runtimes run (warrants verified, the person's decision awaited, bundles collected over the runtime's `diag_bundle.Sources`, boxed and uploaded, event reports shipped; one connection of its own), and a Docker node's side of it — built beside its chat client, its LISTEN, its sources (a config view, its own API on loopback through `diag_bundle.BACKEND_READS`, the host agent's report asked and awaited as an event), `node.started` once the Web UI's server listens |
| `desktop/p2p/chat_client.py` | The client half of chat, one implementation for the launcher's P2PManager and the Docker backend (`p2p_chat.start_client`): the friends' addresses, the Support contact and the handshakes, the outbox (direct push, relay forward with the recipient's receipt, the master's Worker mailbox — "kept", not delivered, until a proof), the history pull, the wake streams it holds, the reachability verdict; the master runs none, a launcher-mode backend builds none (one deliverer per database) |
| `desktop/p2p/mb_slice_cycle.py` + `desktop/p2p/slice_sources.py` | The MB slice requester shared by the launcher's P2PManager and the Docker backend (one pool of every reason canon waits on, drawn at random in one form and asked at one pace — imported-scrobble names once their import session stops —, `mb.search_sources`, `mb_slice.status`) and the source finder both slice families share (every DHT holder; the directory and the master hint whenever no primary source is usable; the verified set kept between runs) |
| `backend/track_similarity.py` | The ONE "similar tracks" scorer — recall by mean-KNN plus a kin arm, rank by segment chamfer minus a Last.fm tag bonus — behind radio, the Now Playing Similar shelf, `play-similar` and Discovery's seed (`_SEED_SCORE` imports its weights). Radio itself (the drifting batch fill, the refill observer on the status tick, `manager.radio_mode`) is `backend/routers/player.py` § "Radio mode"; the decisions are in PROGRESS.md § "Radio and track similarity" |
| `backend/hqp_library.py` + `backend/playback/substitute.py` | An HQPlayer's own library as album variants (`<LibraryGet/>` → `scanner.import_metadata` with an HQPlayer `FileSink`; `hqp_endpoints` as the library's identity and the registry of chosen HQPlayers; a sync never removes rows) and what the ACTIVE output opens for each queue slot (`QueueItem.play`, re-read on an output switch: a rip here, that HQPlayer's copy, else a stream fetched lazily a lead window ahead of the playhead) |
| `backend/library_watch.py` + `backend/file_stat.py` + `backend/scanner.py` | New music appears by itself (since 2026-11-17): the folder watcher over the OS's calls (inotify, ReadDirectoryChangesW, FSEvents) where the mount delivers events, feeding the one scan queue (`main.request_scan`); a file read again when its stat moves (`file_stat`: the change time no tag editor sets back, the birth time that is a file's arrival), in place; the folder rule of album identity |
| `backend/zero_shot.py` + `backend/zero_shot_labels/labels.json` | The zero-shot values as readers see them: the release's label embeddings (made once by `scripts/make_zero_shot_labels.py`, loaded only under the pinned digest), the read-time thresholds (`MOOD_MIN`, `DANCEABLE_MIN`) and the SQL fragments the gates share. The derivation itself is SQL — `zero_shot_derive` and the two triggers on `embedding_segments` in `001_initial.sql`; `db_migrate`'s `zero_shot_labels_v1` loads the labels and scores what a node already held |
| `backend/streaming/demo.py` | The demo policy: the `demo_plays` ledger (one full demo-channel listen per track), the resolve's per-track provider order, the proxy's fetch-time gate (`link_admissible`), the status observer that spends the listen past 90 % and drops the spent buffer |
| `desktop/release_images.py` + `desktop/release_images.json` | The node image a release names (since 2026-11-30): the file's parser, the runtime key over the image's inputs, the plan (pull by digest, or build with the reason), the pull under nobody's sign-in and the check that an image carries the named digest — one module the console setup, the host agent and `scripts/release.py` share, standard library only; the file is written whole by `release.py images build` |
| `desktop/release_verify.py` + `desktop/updater.py` + `scripts/release.py` | Updates are signed releases: SSHSIG over git tag objects verified in Python (`ssh-ed25519`, `sk-ssh-ed25519@openssh.com` with a touch AND the PIN), the release chain (`walk_chain`, one implementation for launchers and `release.py`: each release against the list of the one before it, a fork takes nothing above it), the offer the installed list also verifies (a rewrite refused), the bootstraps' first checkout from the payload's release (`install-release`), and the maintainer's tag/verify/selftest/sign-file steps (`tag --new-root` when every key is lost) |
| `backend/streaming/deezer_catalog.py` + `deezer_preview.py` | Deezer public API in core: the catalog resolve (barcode → album tracklist → track gate, one pacer + memo per process) shared as `DeezerCatalogProvider` by the BYO lossless module and the core 30 s excerpt provider (`deezer_preview`, `manifest.excerpt`, always last in `providers_preferred()`) |

---

## Testing Expectations

- **Real DB, not mocks**, for anything that touches SQL or pgvector.
  Integration tests run against the live docker container; unit tests are
  for pure logic (bio classifier regex, UUID formulas, path parsing).
- **Spot-check on known examples.** Adele/Sade/Led Zeppelin should classify
  as `vocal`; Jon Hopkins/Tangerine Dream as `instrumental`; ABBA as mixed
  gender; Pink Floyd as mixed with vocals. If a classifier change flips one
  of these, investigate before committing.
- **Re-run enrichment on a subset** to verify idempotence before touching
  the full library.

---

## Language

Interactions with the user (Valerii) are in **Ukrainian**. Code, identifiers,
commit messages, log messages, comments and doc files stay in English.
