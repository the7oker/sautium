# Sautium — Progress

Short design log. **Why** things are the way they are — state, numbers and
implementation details live in the code, DB and git history.

---

## Phases

| Phase | Scope | Status |
|-------|-------|--------|
| **P1** | Docker env, scanner, CLAP embeddings, audio similarity search, Claude integration | DONE |
| **P2** | Last.fm enrichment (bios, tags, similar; the album wiki fetch was removed 2026-06-09), text embeddings (BGE-M3), enhanced RAG | DONE |
| **P3.1** | Audio feature extraction (librosa + CLAP zero-shot, no essentia) | DONE |
| **P3.2** | HQPlayer control via XML protocol (port 4321) | DONE |
| **P3.3** | MCP server for HQPlayer + PostgreSQL + search + gear (48 tools) | DONE |
| **P3.4** | Desktop launcher (CustomTkinter; Windows installer + macOS bundle as carriers) | DONE |
| **P2P-P0..P4** | Launcher↔backend bridge, UUID v5 refactor, P2P sync, NAT traversal, account system, E2E chat, email CA | DONE — see `P2P_NETWORK.md` |

---

## Design Decisions

### Architecture & data model

- **Normalized multi-source metadata**. Last.fm/MusicBrainz data lives
  in separate normalized tables (`artist_bios`, `artist_tags`, `similar_artists`,
  `album_descriptions`, `lb_recording`), not JSONB blobs. Allows per-source re-fetch and
  provenance tracking. First iteration used JSONB in `external_metadata`, that
  was scrapped because PostgreSQL functions on JSONB get unreadable fast.
- **A composer is a credit, not an artist (2026-11-18, CREDITS-1).** Of 191
  sites reading or writing `track_artists`, 61 would change with a
  `composer` role, 25 of them the engagement gate and its fan-out (similars,
  slice pools, the announce tail, the rare search), which read every role on
  purpose so that a featured artist engages. So a composer lives in a table
  of its own, `track_credits`, with its own role enum and a `source` (tag or
  MusicBrainz): the gate stays in the schema, not in every reader's memory.
  `artist_id` RESTRICTs rather than cascades — every `DELETE FROM artists`
  is a sweep or a merge written against `track_artists`, and one that forgot
  the new table now fails in its test instead of losing a credit quietly.
- **A composer credit is derived from the files, like a genre count
  (2026-11-21, CREDITS-1 step 2b).** Each file row keeps the composers its
  tags name (`raw_composers`, split before naming), and a track's tag
  credits are rewritten from its owned files' rows, best copy first,
  whenever one of them is written — an import, a re-read, a re-home, a
  confirmed prune, the HQPlayer sync. Written once at import, as
  `track_artists` is, a second copy with other tags, a corrected tag and a
  file moved to another track would each need a rule of its own; derived,
  they are one, and a second scan is a no-op by construction. A file not yet
  read by this reader contributes nothing, and a track whose files are all
  unread (or gone) keeps its rows: the credit is of the music. A comma is a
  list (2026-11-22, the design session's Q15): the owner's tags held 491
  comma values over 896 credits, lists of writers nearly all ("Ed Simons,
  Tom Rowlands") — so a value with `, ` is split, unless the whole is a name
  the node knows: an artist row something besides a composer credit holds
  (a performer here, the phantom layer's) or an MB artist's name or sort
  name among the MB rows the node holds ("Earth, Wind & Fire", "Bach,
  Johann Sebastian", which MB's sort name also turns). **What the node
  holds decides the rest (2026-11-23, LIBRARY-FIXES-1, B-130):** MB rows are
  evidence however they came — the dump's or a slice's, which carries a
  composer's row wherever MB's artist credits of an engaged artist name
  him — and their absence says nothing on a node without the dump, so
  there a two-part value whose first part is one word ("Debussy, Claude",
  "Loewe, Lerner": no shape tells them apart) is one name as written —
  unless the script writes names without spaces ("坂本龍一, 細野晴臣") or a
  part is no given name ("Traditional"); a list kept whole shows the file's
  own text, a split would invent two names. A part the node knows as an
  artist says nothing either way: without the dump "Björk, Nellee Hooper"
  is one name as written, as "Mozart, Wolfgang Amadeus" beside a performer
  "Mozart" is. On a dump node MB's silence is evidence, and such a value is a
  list. Of the owner's 483 spaced comma values 12 have that shape: 3
  inverted names, 1 band, 8 lists. A generational suffix belongs to the
  name before it ("Ray Parker, Jr."). Inside a comma list the last part's
  `&` / `and` is the list's own joiner (2026-11-26, CANON-TRACKS-1, B-136):
  "Hans Zimmer, Klaus Badelt & Lisa Gerrard" is three writers, an Oxford
  comma's "…, and C" too, and the `&` says a list before the shape rule does
  ("Björk, Guy Sigsworth & Mark Bell" is three on any node); a value without
  a comma keeps it ("Lennon & McCartney" is how a team is credited), and so
  does a last part the node knows whole ("Simon & Garfunkel" performing
  here). The master held 35 composer rows of that shape that only such a
  list's last part named (46 credits); the 41 comma-less `X & Y` rows that
  perform nothing stay teams. The file's COMPOSERSORT is not read:
  17 of 42 840 files carried it, each a copy of its COMPOSER value, lists
  included. The decision is the derive's, beside the turning: whenever MB
  rows arrive or go (a dump's load or deletion, the canon pass slices wake)
  the comma tracks whose composers would now be named otherwise are
  derived again, and only those — compared by artist, or by name folded as
  the canon folds, so a composer the canon merged into a performer's
  spelling stays merged. Known limits: a list whose whole happens to be some artist's
  name stays whole; on a node without the dump a list led by a one-word
  name ("Loewe, Lerner", "Björk, Nellee Hooper") stays one name as written
  — 8 of the owner's 12 values of that shape; on a dump node an inverted
  name MB does not know
  ("Ingrams, Robert Q.") splits; a band the node learns of later as a
  performer stays split until the next whole canon pass or a re-read of
  its files; a list that begins with a band ("Earth,
  Wind & Fire, Maurice White") is not known whole and splits through the
  band's name; a description split at its commas ("… from Valdres, Norway")
  credits its parts. `Various`, `Various Composers` and `Unknown` are no composer,
  as Various Artists is no artist (Q16); `Traditional` and `Anonymous` say
  something true and stay. A composer owned this way is owned
  (no phantom), never engaged; his page fetches his Last.fm bio once when a
  person opens it — the one per-artist call he ever causes. Nothing travels:
  a credit is an unsealed string from someone's tags, and MusicBrainz's work
  relations (CREDITS-MB) are what would give a peer the same thing properly.
- **A classical album is read as MusicBrainz writes it and bound by its
  positions (2026-11-20, CANON-CLASSICAL).** The owner's library showed the
  canon damaging classical albums. 138 files carried TITLE as two values
  (work, movement); the reader kept the first, so a work's movements were one
  track. The reader now joins them as `Work: Movement`, and the re-read
  splits such a track file by file. The matcher scored a recording with no
  length as a perfect duration, so it won over the timed recording of the same
  name. Now a lengthless recording anchors no duration pass, the album's own
  group ranks first (timed over lengthless alone moved 141 of the master's
  bindings off their album's group), and a track's length counts beside its
  recording's. A fuzzy title must agree on its movement numeral and its
  catalogue number.
  - **The positional tier** is a pass of its own after the cascade, over every
    copy the cascade left without a group. A copy binds to the one release
    group of its bound artists (track or album credit) whose release, or one
    medium of a release of several, fits every position's length:
    - Digital Media within 0.5 s where MusicBrainz keeps milliseconds, and
      [−0.5, 1.5) s where it keeps the floor of whole seconds; every other
      medium within 2 s. These are per-copy knees measured on the master; a
      per-position percentile was whole wrong copies, not drift.
    - One group per album. A barcode or a catalogue number breaks a tie and
      never binds alone. Under three positions a second witness is needed.
    - MusicBrainz's special-purpose artists are never candidates, and nor are
      'Other' and 'Broadcast' groups.
    - The bind is the copy's own (`album_variants.positional_bound`), and no
      other tier re-decides it.
  - **What it measured:** on a 3 000-album harness drawn from the dump in the
    library's own tag forms, group precision went from 0.966 to 0.971, and
    position precision from 0.82 to 0.945. On the master's unbound copies,
    three fresh draws of 50 binds read right 50 of 50 each, after a first draw
    with 2 wrong made a medium of a box a candidate too.
  - **No outcome is the query plan's:** equal-named groups of different
    performances tied in `_RG_SQL` and the plan picked. Ties now go to the
    closest summed length, then the MBIDs, so two nodes with the same data
    reach the same group.
  - **A binding's seal carries the matcher's methodology**
    (`record_sig.MATCHER_VERSION`). The first start deleted every imported
    binding, so their authors' re-derived ones come again.
- **Canonical UUID v5 for shareable entities**. Artist/Album/Track/Genre/Tag/
  EmbeddingModel all use `uuid5(NAMESPACE, "entity:{normalize(...)}")` so the
  same data on different nodes collapses to the same ID. Namespace is
  `adc1ec0b-2c81-5e26-9938-a369c6f7a5e1` (in `backend/uuid_utils.py`).
- **`normalize` v2 folds typography (2026-08-25)**. The identity key drops
  apostrophe-like marks and turns every other non-word character into a
  space (`Hello Dolly!` = `Hello Dolly`, `See - Line` = `See-Line`,
  `Don’t` = `Don't` = `Dont`); a name that folds to nothing (`!!!`, `†††`)
  keeps its key form. Measured before the change: of 1701 pairs where an
  owned track and an MB-minted phantom shared a recording under two uuids,
  197 differed by punctuation alone. Identifier-like keys (embedding model
  names, gear spec attribute keys, registry sources) stay on `normalize_key`
  — their punctuation is structure. A formula change is an identity
  migration, never a code-only change: `canon.migrations --renormalize`
  rewrote 1.35M track uuids, merged the collisions (survivor = whoever holds
  files/analysis/listens), shed every seal (payloads bind the uuids) and
  `sign_audio` re-sealed in one batch; the scanner minting on one rule next
  to rows on the other would fork every entity.
- **Phantom tracklist slots carry the TRACK's artist credit**. The MB mint
  keys each slot the way the scanner keys a tagged rip: title + the track's
  own credit (`mb_artist_credit.name`, join phrases included), not the
  album's artist — a "Various Artists" phantom keyed on the compilation
  could never collapse with a rip (530 same-recording pairs on the master).
  Credits that are not the album artist get a name-only artist row, no MB
  anchor: an anchor would enrol them in the discography re-derive, and a
  compilation's fifteen credits times their discographies is the fan-out the
  engagement rule forbids. Per-artist fan-outs (Last.fm bios included, since
  the same day) gate on engagement, never on "has a track" — a dump node
  minted ~250k such stubs. A slot that moves to another uuid carries its
  analysis/listens/files along (`_update_track_uuid` rename-or-merge).
- **Album has no artist_id**. Artists derived via `track_artists` — handles
  compilations, features, collaborations without awkward joins or nullable FKs.
- **Genre is a track property, not album**. Many-to-many via `track_genres`.
  One album can span multiple genres track-by-track.
- **`ON UPDATE CASCADE` on all track/album UUID FKs**. Artist normalization
  rewrites UUIDs when cleaning names — cascade makes this safe without custom
  migration scripts.
- **ENUM over VARCHAR+CHECK** for `artists.gender` and `artists.is_vocalist`.
  Type-level enforcement, smaller on-disk footprint, self-documenting schema
  (`\d+ artists` shows allowed values).
- **CUE images import as virtual tracks, not split files**. An EAC/XLD rip
  (one .ape/.flac/.mp3 image + .cue) becomes N `media_files` rows sharing one
  `file_path`, bounded by `cue_start_seconds`/`cue_end_seconds` (NULL for
  regular files; `UNIQUE NULLS NOT DISTINCT (file_path, cue_start_seconds)`).
  Because each slice is its own row, playback keying, analysis-source
  election, tracking and browser identity all worked unchanged. Two rules
  carry the design: *the cue governs the image* (scanner reconciliation
  supersedes a legacy whole-image row AND its whole-image analysis — no
  embeddings-spare there, unlike prune), and *a slice is always consumed as
  its own resource* — local engine decodes with `-ss/-t`, every HTTP consumer
  (HQPlayer, DLNA, browser) gets a cached tagged FLAC cut
  (`transcode.flac_slice_path_for_file`, Opus tiers chain off the cut), so
  positions are track-relative everywhere and the tracker never learned CUE
  exists. Sheet defects are tolerated: FILE extension/casing lies resolve
  against the real dir listing, encodings fall back utf-8-sig→cp1251→cp1252,
  multi-FILE cues (already-split rips) are skipped whole. The chromaprint is
  computed per-slice, so a slice's content address equals a properly split
  rip of the same disc — cross-rip P2P anchors converge; grid stays v1
  (windows are material-relative).
- **The chromaprint is the only content address (2026-09-18)**. Until then
  `analysis_sources` carried two anchors: a BLAKE2b hash of the decoded PCM
  — the key, and a possession proof of exact bytes that changed with every
  decoder build and every lossy decode, so two nodes analysing the same
  stream addressed two materials — and the AcoustID fingerprint beside it.
  One anchor, and one that converges: the fingerprint is a public recording
  identity any decode reproduces. Its ~3 KB of text is too long for a btree
  row, so the key is a stored generated digest (`chromaprint_key`). The
  audio record payload went to v3 (enrichment records stay v2 — no material
  hash in them, so those seals survive); every audio seal was re-made,
  foreign audio analysis deleted (its authors' v3 seals return over the
  network), the seed bundle re-exported as v2 — and moved out of git: a
  bundle is a 17 MB artifact regenerated on every re-sign, and two of them
  made up ~90 % of the repository, so it is a GitHub Release asset now,
  fetched on a node's first start and checked against the sha256 that
  `backend/seed/bundle.json` pins (the history was rewritten once to shed
  the two committed copies). Material under one grid window (10 s) is not
  analysed at all: fpcalc yields nothing for a few seconds of audio, and
  no address means no analysis worth saving.
- **A hardware profile governs compute, never retention (2026-08-27)**. The
  lite tier used to auto-delete the phantom album/track layer after three
  consecutive lite boots (`hardware.lite_streak`, shipped 2026-07-10 as a
  disk saving for small machines). The trigger measured the wrong thing:
  `lite` means "no CUDA", not "small disk" — a 32-core / 16 GB laptop
  switched to iGPU-only mode would have lost 3.09M phantom tracks and 288k
  albums on its third start, and on a genuinely lite node the deletion is
  one-way (re-minting needs the MB dump it cannot hold). Now the layer is
  the owner's setting (`discovery.phantom_layer`, default on everywhere —
  off stops minting and keeps what exists) and removal is the explicit,
  confirmed "Remove phantom layer" job in Settings › Library. Nothing
  tier-driven deletes rows.

### Embeddings & search

- **CLAP (laion/clap-htsat-unfused) for audio**, 512-d, batched on GPU.
  Until 2026-07-05 one vector from the middle 30 s of a track; since then
  the normalized mean of 10 s segment embeddings on a canonical grid
  (12/16/24 windows by duration), the segments kept — they are what is
  signed and synced, and what ranks similar tracks (§ "Radio and track
  similarity").
- **BGE-M3 for text embeddings** (1024-d, multilingual). Switched from
  all-MiniLM-L6-v2 after multilingual queries broke. Text is composed from
  ALL available metadata per track (tags, bios, genres) in one SQL query
  with JOINs and LATERALs.
- **Hybrid search default: 70% text + 30% audio** — historical (the RAG
  assistant, removed; the search is one engine that normalizes each source
  against calibrated bounds, `docs/design/DISCOVERY-SEARCH-ENGINE.md`). Text
  captures semantic/conceptual similarity, audio captures sonic.
- **Retrieval floor: 0.3 min_similarity, cap at 30 tracks for context** —
  historical, the same RAG. Wide pool, let Claude decide. Higher thresholds
  caused false "nothing found".
- **Subtle popularity boost (15%, log-scale)** — historical: the boost was
  ripped out of search later, and since 2026-09-20 popularity is a
  ListenBrainz rank, not a Last.fm figure. Listeners range from 6 to 300k+
  → power-law distribution → log normalization. Without boost, obscure tracks
  dominate by chance; with >15% boost, popular tracks crowd everything else.
- **Hi-Res is defined once (2026-11-17, SEARCH-GATES): lossless past CD on
  either axis — more than 16 bits or more than 48 kHz, DSD included (1 bit
  at MHz rates)** — `sql_queries.rip_quality`, the expression every quality
  badge and Discovery's quality gate read. The gate takes a track's tier from
  its best copy in `owned_files` (here or at the HQPlayer): a CD rip owned
  beside a 24/96 one is Hi-Res, and only a track with no lossless copy is
  Lossy. "Lossless" is lossless or better, the way a listener filters lossy
  out. A phantom has no tier — what a stream delivers is the serving
  provider's, decided at play time and stored per track nowhere — so no
  quality gate passes one; the older plan of a stream tier beside the file
  tier was dropped for that reason. The year gate is the album's release
  year (`sql_queries.YEAR_GATE`), shared with the CLI's `--year-from/--year-to`;
  alone it answers albums and artists, as a genre does. Both run in SQL: the
  quality gate is an `EXISTS` over `owned_files` on the `track_id` indexes of
  both file tables, the year gate a range on `idx_albums_release_year`.

- **A name is found by any whole word of it (2026-11-18, CREDITS-1 2a).**
  Trigram similarity dilutes a short query in a long name: "bach" ~ "johann
  sebastian bach" is 0.23, "mozart" ~ "wolfgang amadeus mozart" 0.29, both
  under the 0.3 floor and neither a prefix — a classical owner's first
  search found nothing. The names source has a third arm, pg_trgm's strict
  word similarity (`<<%` at 0.6 on the same GIN index, `WORD_ARM_MIN`),
  scored 0.85 ×, as a prefix is — under an exact name's 1.0 — and zero
  below its threshold, so a word fragment trigrams find keeps its own score.
  The weight is what the measurement decided (T14 through the engine,
  CREDITS-1-DESIGN §12.3–§12.4 in the private docs): with a library's 3 197
  names owned and a node-sized phantom layer (289 k MusicBrainz names) under
  `corpus=all`, at 0.8 an owned "Johann Sebastian Bach" ranked 33rd, past
  Discovery's first 30, behind every phantom name that merely starts with
  "bach" at a prefix's 0.85 — ownership only breaks ties, so the whole word
  had to tie the prefix. At 0.85 it ranks 3rd; "mozart", "handel", "reich",
  "part" and "elgar" rank an owned whole-word name first, and before the arm
  all of them but "reich" had it outside the first fifty. Words of any length are
  taken: the fragment share of "the", "love" and "orchestra" in the first 30
  does not rise. The threshold stays 0.6: a one-letter near surname passes
  ("reichl" 0.63 for "reich"), as do the typos a person types (0.69–0.71).
  The arm costs up to 33 ms on that layer (45 → 78 ms for "the") and
  up to 0.3 s on all of MusicBrainz's 2.68 M names.

### Audio analysis

- **No catalog audio-features API**. The industry one closed to new apps on
  Nov 27, 2024. Replaced with own pipeline: librosa (tempo, key/mode,
  energy, brightness, dynamic range) + CLAP zero-shot (moods,
  vocal/instrumental, danceability); instruments moved to the AST + PaSST
  ensemble on 2026-04-19. Since 2026-11-10 the zero-shot values are derived
  from the stored segments, not analysed, and since 2026-11-11 no
  vocal/instrumental class is made of them (the entries below).
- **CLAP zero-shot instead of essentia**. essentia brings TensorFlow dependency
  and trained models; CLAP already loaded, works out of the box with text
  prompts ("energetic rock song", "ambient pad"). Simpler, no TF.
- **Two sample rates per track**: 22kHz for librosa (sufficient for DSP,
  faster), 48kHz for CLAP (model requirement). Load once at 48k, downsample
  for librosa.
- **Vocal detection thresholds**: >0.65 vocal, <0.35 instrumental, else mixed.
  Known unreliable — for vocal/instrumental queries use `artists.is_vocalist`
  (classified from Last.fm bio keywords). The class went on 2026-11-11 (two
  entries below): nothing derives it any more.
- **The zero-shot values are derived from the stored segments (2026-11-10).**
  The analyser scored one random 10 s crop of the middle 30 s, so a re-run
  of one file on one machine moved the vocal score by up to 0.33 and no two
  nodes agreed. Now the database derives the scores from the segment
  embeddings a node holds — per segment the softmax within each label set
  of scale × (segment · label), per embedding the mean over its segments —
  and two statement triggers on `embedding_segments` keep them, so every
  writer of segments (the analysis pass, a stream, an import, a seed or
  share file) gets them with no code of its own. Measured on 90 files
  across CUDA bf16, x86 and ARM: the vocal score moves by at most 0.0043,
  danceability 0.012, the moods 0.020 in L1. The label embeddings are made
  once (`scripts/make_zero_shot_labels.py`) and shipped as a file with a
  pinned digest: no node encodes a label, so no device or dtype enters the
  constants. In SQL rather than Python because the launcher's P2P process
  imports segments without numpy, and one derivation serves every write
  path. Rows, not JSONB; no stored class — thresholds are read-time
  constants (`backend/zero_shot.py`; set from a real library on
  2026-11-11, the next entry). The
  full fill of 494 000 synthetic segments, the master's scale, takes 11 s
  in memory (the segments already in the page cache; a cold start adds the
  read of ~1.4 GB). The derivation is total: a seal says who made a vector,
  not that it is a unit one, and PostgreSQL's `exp()` raises on overflow —
  so a bundle holding a segment whose norm is outside 0.99..1.01 derives no
  scores instead of failing its writer, and the import gate refuses such a
  bundle (every analyser normalizes in float32: within 1.5e-7 of 1 on CUDA
  bf16, x86 and ARM). The bias of the vocal score is
  the prompts', not the crop's: `artists.is_vocalist` stays the vocal
  signal.
- **The derived thresholds set from a real library; the vocal class gone
  (2026-11-11).** Measured read-only on a library of ~41 000 analysed
  tracks (504 000 segments), the derived scores against the values the
  analyser had stored and against `artists.is_vocalist`. Each mood has a
  threshold of its own (`zero_shot.MOOD_MIN`, a map): the one at which its
  gate passes the share of that library's tracks the stored value passed
  (stored above 0.05 of one random crop), so each gate keeps its share
  there by construction, to the rounding of the threshold to three decimals
  (under 0.2 points of share) — 0.048 for "romantic and dreamy" up to 0.089 for
  "aggressive and angry". One threshold for all eight was tried first and
  dropped the same day: how high a prompt scores is the model's and the
  prompt's doing, and at the median, 0.06, "romantic and dreamy" would
  pass about half the tracks it did. Danceable counts at 0.48, which keeps
  its share at 0.79 (0.5 would pass 0.77). The vocal score separates nothing:
  AUC of singing artists' tracks against instrumental artists' is 0.67
  (0.70 for the stored crop), the medians are 0.038 against 0.014, and at
  the old 0.65 / 0.35 lines 95 % of singing artists' tracks read
  "instrumental" — no threshold sorts even the spot-check artists. So the
  class is gone, not re-tuned: no reader derives vocal / instrumental /
  mixed from the score, the score is shown as the number it is, and the
  CLI's `--vocal` / `--instrumental` flags filter by `artists.is_vocalist`.
  The mean over the windows and the portrait agree (correlation 0.95–0.99
  per label, the same top mood for 95 % of tracks); the windows stay, being
  the steadier across devices.
- **A record version per kind, and the cutover that made it (2026-11-10).**
  One audio version governed the segment and the features record, so a
  change to the features would have re-signed every segment (~497 000 on
  the master, half an hour of seal shedding) and made every node pull them
  again. Each kind has its own now: the segments stay v3 untouched, the
  features are v4 without the five fields that were not theirs, and the
  instruments are a v1 record of their own in `track_instruments` — the
  expensive pass, often another node's, which a later change of the
  features' format must not leave without a verifier. No compatibility with
  the old format: the gate refuses a v3 features record. At a node's first
  start on that release, delta 056 copies every features row's instruments,
  unsigned, and the data step `analysis_records_v4` tells the node's own
  records from another author's by the seal and the node's keys (the one
  it signs with and the ones it retired): kept is what no other key sealed
  and no imported source holds, every features seal left is shed for the
  notary to sign anew (~80 000 records on the master, one batch), the rest
  goes and comes again from its author. A row under an imported source goes
  even when this node's key sealed it — a node of the same account shares
  the key, and sign() never re-signs under an imported source. It fails
  closed: with seals on records no imported source holds and no key
  resolving, deciding would delete the node's own as another's, so it waits
  for a start that finds the key. The grids a registration had flipped
  first-hand (before rows became per origin) move back to their imported
  twin, verified against its declaration; this node's own grids an old merge
  re-pointed onto an imported row, unsealed since, are deleted where a file
  can derive them again. The instruments' methodology is the tagger's own
  version (`ensemble_instruments.INSTRUMENTS_ANALYSIS_VERSION`), and an
  imported record of a newer methodology replaces an imported one of an
  older, never a first-hand one — before, the planner pulled it and the
  importer dropped it, every run — and only up to the methodology the
  release computes (`record_sig.FEATURES_ANALYSIS_VERSION`,
  `INSTRUMENTS_ANALYSIS_VERSION`): without that ceiling a certified key
  sealing a version no release makes replaced every imported record of its
  kind and kept the honest ones out for good (the first review of the
  cutover). A record's seal binds the declaration of the row it links to,
  so the guards shed it on a new link too, and read a value in the form its
  hash does (a float bit for bit, the instruments map as its text); and
  sign() writes every seal — a record's, an album's, a tracklist row's, a
  recording binding's — only onto the row version it read (xmin): a save
  landing between its read and its write is a change no guard can shed a
  later seal from, and leaves the row for the next pass. sign() reports what
  it wrote and what it tried, and the notary drains a capped backlog by the
  second.
- **Two passes on every profile; the instruments are the owner's
  (2026-11-11).** The analysis run already decoded every track twice, once
  per stage, so splitting its stages by what they make costs no node a
  decode: the **sonic pass** (the fingerprint, the balanced grid, CLAP and
  librosa — segments and features, the zero-shot scores following by
  trigger) and the **instrument pass** (the AST+PaSST tagger alone). A fused
  pass would save one decode a track on GPU nodes only, for a second code
  path. On a Pi 5 the sonic pass costs ~10 s a 4.5-minute track and the
  tagger ~86 s, and the sonic part carries most of the value (similarity,
  radio, Sound search, the derived moods), so lite runs the sonic pass
  itself and the instruments sit behind a switch, "Recognise instruments"
  (`enrichment.instruments`, a computed default: on for full and standard,
  off for lite), with this machine's estimate beside it — the instrument
  pass's pending audio at the pace the passes record per device and core
  count after every batch (`analysis_pace`, forgetting past ten hours of
  audio), the sonic pace × the tagger-to-sonic ratio until the tagger has
  run here — on a CPU by the tagger's torch threads, linear in their log
  between a Pi 5's 2 threads (8.5) and a 32-core x86's 16 (2.66), × 0.3 on
  CUDA, where the GPU's tagger costs less than the sonic pass's CPU work —
  and nothing ("measuring") on MPS where no ratio was measured. With the
  switch off no instrument batch ever corrects the figure, and it is the
  line the owner decides by, hence the threads. No model is loaded for it,
  and it reaches the screen with the library event. The switch is read
  where the instruments come up and at every seam of their pass: off stops
  a pass under way, on adds the pass to a run under way. The order rule: every track's sonic pass
  goes before any track's instruments — the instrument pass asks at each
  batch seam whether a file newer than the sonic pass's queue waits (a scan
  added it) and gives way, as the run gives way to a stream; a file the
  sonic pass saw and could not analyse never calls it back. Both passes
  register before they compute and skip what the material group holds at a
  rank no lower; an embedding without its segments (the legacy mean) holds
  nothing and outranks nothing, so a first-hand pass makes its segments
  whatever copy made it. Streams decode once and make each kind the track
  lacks — segments where no embedding has them, features where there are
  none, instruments only with the switch on — so a phantom with imported
  segments and no features (the cutover deletes imported features) gains
  them from its stream, and a stream of a track whose sonic records are
  held runs the tagger alone, its record bound to the stream's own row;
  "already held" is decided per kind, so a better copy holding no
  instruments leaves a stream something to add. Off computes no
  instruments and removes none; the node still pulls, serves and carries
  those other nodes made. What a pass holds of one track grows with its
  length (the decode, its resamples), so each takes a track only up to the
  longest this machine can hold now (`analysis_pace.longest_track_seconds`),
  leaving a longer one out, counted and never deleted — lite never ran the
  bulk pass before, and a 45-minute mix on an 8 GB Pi would have killed the
  backend on every run. The amplitude block is computed chunk by chunk and
  the decode read into one array, so the bound is the decode and its
  resamples, plus a model's forward over one track (a measured constant),
  within what is available less every model not resident in the process
  that the pass loads or that may load beside it (the text encoder; the
  translator on standard). It is read at the queue read and again as each
  batch is planned, and the decode stops past it, since a tag can
  under-state a duration; a stream, decoded at its native rate and
  channels, is bounded by its own header. HARDWARE-TIERS.md § 5's last
  note has the numbers, worked from the formula, not measured on a Pi.
- **No identity is made over a node's own seals (2026-11-11).** A launcher
  whose identity folder held none made a new one at its start, silently —
  and the database's seals were the lost identity's: its next start's
  cutover would have taken the node's own records for another author's. The
  identity is the key file (`node_identity.has_identity`; a key left without
  its info gets the info again from the key): a start that finds none reads
  the database first (`ensure_identity`, `OWN_SEALS_SQL` — the node's
  signing key of record, the key the launcher's last P2P run held,
  `p2p.bound_identity`, or any seal of the node's own: its analysis, the arms
  the records' cutover fails closed on, its canon rows, its witness
  statements). With none of that it makes one as
  before; with any it makes none, P2P stays off, the status line says so,
  and the window says once a start how to bring the identity back (the
  folder from a copy; the same nickname and password at the web interface's
  account setup — the pair is the key, though not the record of the keys it
  retired, which only a folder copy or a backup brings back, and without
  which their records are another author's; since 2026-11-26 its identity
  file, which a backup no longer replaces: a restore opens only once the
  identity is here)
  and offers a new identity on the owner's choice. That one is random,
  without a nickname: browsers reach it only through Open Web UI or a QR
  code, and chat, friends, the invite code, support requests and backups are
  off with it. The web interface's account setup on such a node takes back
  only the node's signing key of record (`identity.signing_key`: the key the
  backend found at its last start, or that the setup, a rotation or the
  launcher's new identity put in place since — neither `p2p.bound_identity`,
  which the launcher's P2P alone writes, nor the keys that sealed records
  name the key last in place, and a rotation while P2P was down or a Docker
  node's older pair slipped past them); a node that lost its folder before
  its first start on this release recorded none and falls back to the
  launcher's last P2P key, then to the keys that sealed its records. The
  info the folder kept of that same identity stays, with its retired keys
  and email, and another identity is made only on the owner's word, after
  the page said what it costs (`device_auth.create_account`,
  `new_identity`). A new key is placed exclusively, written under a
  temporary name and linked into place after the info of the identity that
  is gone was moved aside (`node_identity.place_key`), and one operation
  settles the identity at a time (`IdentitySettling`): two keys and two P2P
  starts came of a restart during the owner's choice. What a new
  identity costs depends on the cutover: on a node that started on this
  release with its identity, its records stay under the lost identity's
  seals, and what is analysed or changed from then on (a canon pass shedding
  a seal included) is signed with the new key; on one whose identity went
  before, the next start's cutover runs with the new key — the lost key's
  features and instruments are deleted, its whole embedding grids are kept
  as another author's imported twins, and grids mixed with unsigned segments
  are deleted; what is deleted is analysed again where a file is here
  (instruments only with "Recognise instruments" on, lite's default off), a
  stream's on its next full stream where one is still to be had (a provider
  of the owner's own, the demo listen not yet spent), else only if a pull
  brings it back.
- **Track-by-track incremental enrichment**. Each step checks if data exists,
  only runs if missing. Resumable without losing progress. Idempotence is a
  **correctness property, not an optimization** — enrichment re-runs must be
  safe.
- **Manual run = analysis only; network enrichment lives in the background
  loop (2026-09-05).** "Analyse Library" (launcher) / "Analyse library"
  (More → Library) run audio embeddings + features — since 2026-11-11 the
  sonic pass, then the instrument pass while "Recognise instruments" is on
  — seal them, then the text encoders. Last.fm bios/stats/similars and lyrics are fetched only by
  `background_enrichment.py`, on every profile — lite's "manual button"
  exception went with the split. Its network steps drain a backlog
  pass-to-pass (a full batch means more behind it; a short batch, or one
  whose failed rows stay queued, is the signal to sleep out the 30-min
  interval — the failure taxonomy of 2026-09-22 below), the DB-only
  steps stay on the timer. One job per kind of work: the GPU run
  is bounded by the library, the network trickle by per-call API delays,
  and neither waits on the other. A node with no ML runtime has no button
  at all — launcher disabled, web hidden, endpoint 400 — because the run
  would be a no-op there (`/stats` → `analysis_available`).
- **Enrichment followed the sync (2026-09-05 → 2026-09-22).** While bios,
  stats and similars travelled between nodes, the background loop's first
  pass waited (≤10 min) for the first P2P sync and every later
  `sautium_sync_done` woke a pass: peers filled a fresh library's gaps for
  free, the API pass fetched the rest. The Last.fm layer became node-local
  on 2026-09-19 (migration 019) and a sync now imports only audio analysis
  and track anchors — nothing the loop's network or model steps consume —
  so the wait and the wake went on 2026-09-22: the loop runs on its 30-min
  interval, its own drain, the playback falling edge and the canon wake.
  The sync itself runs on events — first source after start, a scan that
  added files, a LAN peer appearing, the interval — and the manual buttons
  (launcher "Sync Library", web "Force sync now") are gone; the web button
  was already dead on a Docker node, which did not pull then (it walks the
  network like a launcher since 2026-09-08). Peer-search
  details in P2P_NETWORK.md § Layered sync flow.
- **Analysis is the last step of setup, and only the Web UI starts it
  (2026-09-09).** The launcher's "Analyse Library" button is gone. Running
  the GPU straight after a scan burns it on tracks peers have already
  analysed: the scan gives the network something to match on, the sync
  brings the analysis back, and only the remainder is worth computing. So
  the button lives on one screen (Library, Web UI) and the node points at
  it when the moment is right — `GET /api/settings/guidance` reports
  `analyse_library` once a sync has run over what the last scan added
  (`sync.last_at >= library.last_scan_at`, or immediately with P2P off),
  the node analyses audio locally, no scan/enrich is running, and an owned
  track still lacks embeddings or features. It retires itself when the gap
  closes. The gate is `profile.local_analysis`: until 2026-11-11 a lite
  node skipped the audio phase, so the gap would never have closed there;
  since then every profile with the ML stack runs the sonic pass, and the
  trail is the sonic pass's — the instruments' progress shows in their own
  row.
  The pending probe is driven from `media_files`, never from `tracks` —
  the phantom layer makes the tracks-first shape 2.9 s against 46 ms.
- **The text half of the analysis drains itself (2026-09-09).** Steps 6-8
  of the background loop — text, lyrics and bio/genre-wiki embeddings —
  are drained by `background_enrichment` as well as by the manual run. They are work
  that loop creates: the bio was fetched two steps up, the lyric one step
  up, no peer carries these vectors (not sync categories) and nothing else
  computes them. Under the old split a person had to authorise embedding a
  bio the machine had just fetched, with no way to know it was owed — the
  first node asked was sitting on 7.3k unembedded bios. The manual run
  exists for the AUDIO phase, which only a new file creates and which therefore
  converges to zero; that is what the guidance trail can honestly point at.
  Two supporting fixes: the loop now calls `notify_library_subscribers()`
  at pass end (a producer that mutates state and tells nobody is what
  forces a client onto a timer — the Sync screen's own progress block was
  stale for the same reason), and `_wants_more` reads `failed` as well as
  `errors`, or a model step whose every item fails would drain forever.
  Three planner bugs surfaced the moment a loop ran these instead of a
  person, all pre-existing and all cheap only at one-run-per-button:
  `text_embeddings` and `lyrics_embeddings` both walked the phantom layer
  from `tracks` to find the owned few (3.4 s and 3.9 s per batch, against
  16 ms and 100 ms driven from `media_files` / `track_lyrics`), and the
  lyrics planner returned a track once PER SOURCE — `track_lyrics` is
  unique on `(track_id, source)`, so a track fetched from both lrclib and
  genius violated `uq_lyrics_embeddings_track_model_chunk` on its second
  copy. 92 tracks on this node. One failure per batch reads as "stop
  draining", so the queue would have advanced one batch per 30 min;
  `DISTINCT ON (track_id)` with the artist-bio generator's richest-field
  preference fixes it.
- **The text half yields to playback (2026-09-09).** BGE-M3 is the one part
  of the background loop heavy enough to be heard, and HQPlayer wants the
  machine more than we do, so steps 6-8 skip a pass while
  `load_meter.playback_active` — the same rule the identity miner already
  follows, and the same reason: playback is a priority signal, not a load.
  A batch already running yields at its next internal boundary (the model
  steps get a `cancel_flag` that also trips on playback), and the meter's
  playback falling edge wakes a pass, so a node played in half-hour
  stretches does not wait out the interval each time. Deliberately NOT
  gated on headroom: headroom counts our OWN process tree, so a step that
  paused on it would pause on its own CPU and oscillate — `mining_hold`
  states this for the miner. Foreign load (a game, a compile, HQPlayer's
  own CPU) is simply not measurable here: on a Docker install `/proc/stat`
  inside the container is the WSL VM's, and HQPlayer runs on the Windows
  side of it. Playback is the proxy because it is the one signal every
  runtime can observe.
- **A pass the device's memory stops is not done (2026-10-21).** The four
  text passes caught a failed encode per batch, logged it and went on: out
  of memory, every later batch met the same full device — 314 error lines
  in one pass on a Mac (MPS) — and the pass then said "done: 0 genres, 0
  chunks", the analysis run "success". Now one encode for all four
  (`text_embedder.encode`): out of memory, the device's cache is freed and
  the batch goes one text at a time (said once a process). A text that does
  not fit alone fails its own row and the rest are written: stopping there
  would have held every later pass at the same batch, the selection being
  ordered. Whether the device is full is asked of a text of a few tokens
  after such a failure, never of a text of the batch, whose fit depends on
  the batch (one of long texts only stopped every pass): when that does not
  fit either, the pass stops with one line and `stopped` in its stats, and
  the run that held it is no success. Nothing marks a
  row as tried: each pass selects what is still unembedded, so what a
  stopped pass left comes back at the next one, and a stopped pass holds
  `failed`, which `_wants_more` reads as waiting out the interval. The two
  audio passes do the same since 2026-12-05 (ANALYSIS-LANE-1, B-17; before
  it a full device failed every track left in the queue, one decode each): a
  CLAP forward or a tagging out of the device's memory goes one window at a
  time — the same vectors and scores to the kernels' rounding, each window
  being its own in the eval forward — and where a window does not fit
  alone, one window of silence is asked. That fitting, the track fails
  alone (the sonic pass keeps its features, which are not CLAP's; the
  tagger's whole-track resample is what a track holds beyond a window); not
  fitting, the pass stops at that track, which keeps nothing, with the rest
  of its queue for the next run, `stopped` in its stats and said in the
  run's words beside the text passes'. A sonic pass so stopped ends the
  audio half — the order rule: no instruments before every track's sonic
  pass. A stream's analysis is one job: a full device costs it its
  embedding alone. No ledger of failed tracks: each pass's own "what is
  missing" query is the retry, and a person's run bounds what it costs.
- **MPS keeps something for every shape it has run — 8 bytes a score on the
  Metal side, ~7 MB of graphs on the host; one heavy pass at a time, and a
  closed set of shapes (2026-10-25; the host side 2026-10-26).** On a
  24 GB Mac a fresh backend's first background bio pass took 32 GiB of Metal
  memory in 47 s, and from then on the process could allocate nothing on
  MPS: the passes stopped every half hour, and anything else on the device
  would have failed with them. It was not attention buffers waiting in a
  cache. torch 2.12's MPS `scaled_dot_product_attention` over more than
  eight tokens builds a graph per shape (q/k/v shape, a mask or none) that
  holds two fp32 B×H×L×L constants — 8 bytes a score — in a graph cache
  that is never evicted: they stay until the process ends, and
  `empty_cache`, idle time, a "visit" and unloading the model return none
  of it (measured: 8.00 to 8.06 bytes a score on every shape from 4M
  scores up, 0 for a shape run again). A pass pads every forward to its
  longest text, so nearly every forward is a new shape: 118 shapes come to
  36 GiB at that rate, and torch's limit, which counts the whole process's
  Metal memory, refuses every allocation past 30.19 GiB (reproduced at a
  lowered limit). The first reading — eight buffers of 3.0 GiB in one
  forward, kept in MPS's heap cache until a visit — was four forwards' pairs
  of constants; the cap on a forward's share, which that reading led to,
  bounded one forward and not a sum over shapes. The lesson: "MPS
  allocated" is not the process's memory — "other allocations" in torch's
  message is the frameworks' own — and on MPS a model that meets a new
  shape every forward must not run SDPA. Now the text encoder and AST load
  with eager attention there (`device.attn_implementation`): its scores are
  PyTorch tensors, which come back with `empty_cache`; the small per-op
  graphs it still caches on the Metal side are ~50 KB a shape (measured over
  800), and that was the Metal side only: see the last paragraph. A forward
  is faster, and the encoder gives PyTorch's cache back after each forward.
  A forward's texts still fit 1/8 of the working set (at ~40 bytes a score:
  a larger share made a pass slower). A text over it alone, or one MPS
  refused, went to a CPU copy of the encoder loaded for the pass — 2.3 GB more
  RAM until its end. Since 2026-12-05 (ANALYSIS-LANE-1, B-25) there is no
  copy: a pass's text is a chunk of at most 2,000 of the encoder's own tokens
  (`text_embedder.chunked`, a word-count estimate before, which let a text of
  an unspaced script through whole), and a text alone is charged eager's own
  cost with a margin, 10 bytes a score — a chunk alone fits the share of an
  8 GB Mac's working set (2,113 tokens there). A device that cannot take a
  text of a few tokens stops the pass. And the heavy passes take turns
  (`device.heavy_pass`), since each sizes its work to the whole device: the
  analysis run's two halves, which give way at their batch seams; the
  background text half, which gives way and is woken when the accelerator is
  idle; a stream's analysis and lyrics, which wait rather than drop (a
  demo-limited provider streams a track in full once). The node's stop
  closes the lane. **The host side (a node's passes read over an hour,
  2026-10-26).** Every attention, eager's and SDPA's alike, also leaves the
  graphs of the ops of each shape on the HOST heap — 4 to 7 MB and some
  60,000 allocations a shape for the text encoder (8.7 MB under SDPA), none
  of it returned by `empty_cache`, unloading or time, and torch 2.12 has no
  call to evict it. The Metal side's 51 KB had been measured with the
  driver's counter, which does not see the host; the gate ran one pass,
  where a cumulative cache is a few hundred MB among the rest. A node
  drained 13.4k bios in 28 passes: 2,827 forwards were 1,746 distinct
  shapes, 10.8 GB of `Malloc Small`, 17 GB for the backend, 99 % of it in
  swap, and the growth of a pass followed its NEW shapes (r = 0.97), not its
  forwards. A forward padded to its own longest text is a new shape at
  nearly every turn, so the text encoder on MPS now runs only shapes of a
  closed set (`_rungs`): the length of a text padded up to the first of 64,
  128, 256 and then steps of 160 tokens up to what the share admits alone
  and the encoder takes at all, the texts of a rung in forwards of a power
  of two (a remainder split, 11 = 8 + 2 + 1, no padded row), and every
  caller goes through `text_embedder.encode` — the search queries too
  (`encode_query`; since 2026-12-05 a query is cut to the 2,000 tokens of the
  chunks of the index it searches, B-18). At most 39 shapes at a 24 GB Mac's
  working set and a batch of 16 (62 on a 64 GB Mac), ~0.3 GB for good — 51
  and 82 since 2026-12-05, the rungs a text alone reaches, met only by a text
  that long — and a pass 10 % FASTER than
  before (55 s against 61 s for 500 bios): a rung's texts are of one length,
  where a forward used to pack a short text after a long one. The padding is
  done after the tokenizer, which keeps its default settings for every
  thread (a per-call padding length would change it under a search running
  beside the pass). The vectors are the unpadded ones to bf16: cosine 0.9998
  on average and 0.9983 at the worst over 48 texts of 3 to 1,900 tokens,
  where the CPU's fp32 is 0.9975 away at the worst (the unpadded path
  0.9988). CLAP's text tower, the sound search's queries, is padded the same
  way to a rung of 16 to 512 tokens: 74 query lengths were 74 shapes and 371
  MB, four shapes and 21 MB now. AST's and PaSST's batch sizes are a closed
  set already (1 to 12: 37 and 56 MB on the host for all of them), and not
  worth a ladder. What is left once the grid is warm is some 1.5 KB of host
  a text (about 0.15 GB per 100,000 texts), not a shape (measured
  2026-10-27). The lesson: a cache keyed by shape that nothing evicts is a
  leak by another name, wherever the framework keeps it — bound the shapes
  you hand it, and read the host's memory (live malloc, not the driver's
  counter) over many passes, not one.
- **A failed Last.fm fetch means one of three things (2026-09-22).** The
  source's verdict about the entity (a `WSError` that reaches the caller:
  not found, or another per-entity refusal) is cached in
  `external_metadata` for its window. The source being unavailable to us —
  a transport failure, a 5xx, its own "try again" statuses, and the
  refusals: rate limit 29, a dead key, an HTML challenge page where XML was
  due — ends the batch without marking anything (`SourceUnavailable`), the
  refusals also arming the persistent cooldown (`SourceRefused`). Our own
  failure (a UniqueViolation, a TypeError) is never cached, but registered
  for the process (`lastfm.internal_failures`) and excluded from the
  candidate queries until a restart, because the same code fed the same
  row fails the same way and a fix IS a restart. Before the split every
  error was one thing: a ban (an HTML page, swallowed per section) marked
  thirty innocent artists per pass as `error` for a week and genres as
  `not_found` for 90 days, while one bug of ours — uncached, alphabetically
  first, re-selected every pass — ended every batch "with an error", which
  the drain read as "back off", and held the step to 30 artists per 30 min
  instead of a few thousand an hour.

### Radio and track similarity

- **Radio is a state of the queue, not a playlist (2026-05-26).** The Radio
  toggle on Now Playing — it took the Repeat button's place — starts a
  station from the track that is playing: the seed plays on, every other
  slot of the queue is cleared, and similar tracks flow in behind (`POST
  /api/player/radio/start`, `manager.clear_for_radio`). Stop
  (`/radio/stop`) only drops the flag: the queue stays as it is and stops
  growing. `radio_mode` rides in every status payload, so the toggle follows
  SSE and never asks. Every endpoint that REPLACES the queue with picked
  content — play-track, play-album, play-tracks, play-similar, the phantom
  plays, a session replay — leaves radio through `_exit_radio_mode`; the
  append paths ("+", Queue album) leave the flag alone, they extend the
  station. The flag is process state: a backend restart restores the queue
  and comes back with radio off.
- **The station drifts (2026-06-29).** A batch is seeded from the track
  playing when the refill fires, not from the track the station started on,
  and what the station has already queued is excluded for its whole life
  (`_radio_played`). The refill is an observer of the status tick
  (`manager.subscribe_status`): three or fewer tracks ahead of the playhead
  start one background fill, one at a time. Every filler captures the queue
  generation (`PlaybackQueue.generation`); a new start or any replace bumps
  it, and a fill that finds another generation stops appending while the
  proxy drops the fetches bound to the old one.
- **Owned and streamed tracks share a batch (2026-06-29), streamed ones only
  at the owner's word and only whole (2026-11-22, B-121).** Ten tracks per
  fill. Streamed tracks enter a batch only while the owner's switch "Radio
  plays tracks you don't own" (`radio.streamed`, Streaming library, under
  Discover new; off by default for every node) is on — Play similar follows
  the same switch — and only when their chain plays them whole: up to twelve
  streamed candidates of the pool are resolved first, and one qualifies when
  its chain's head is full-length (a bring-your-own full provider, or the
  demo channel while the track's one listen is unspent — radio may spend
  it, past 90 % heard). At most four qualify a batch and, while owned
  candidates remain, never first and never adjacent: two owned tracks
  between streams are the buffer time the single-lane fetcher needs. Owned
  tracks take the places of candidates that do not qualify, so the batch
  keeps its ten. A radio slot is `QueueItem.whole`: its chain never holds
  the excerpt provider, so a full link that fails (or a demo listen spent
  since the batch) makes the slot fail and be walked past, never a 30 s
  clip. Since 2026-11-24 the owner's own files in a batch (and in Play
  similar) carry the mark too: one whose file is not here now is a gap of
  its slot, a stream — whole — only while the switch is on. The batch is
  appended whole, in one mutation (since 2026-11-22,
  QUEUE-STREAM body 1): no tap lands inside it; its streams come in the
  queue's order through the fetch lane. With the switch off and nothing of
  the owner's like the seed, radio's start answers in words that name the
  switch instead of an empty station. The seed may
  itself be a streamed track (`track_uuid` in the request); a seed without
  an audio embedding is refused with 409 "isn't analysed yet" rather than
  answered with an empty station. Since 2026-09-27 "owned" in a batch means
  the ACTIVE output opens the copy itself — a local file, or one held at
  the HQPlayer that is the output; a copy at another HQPlayer streams like
  a phantom.
- **One scorer for every "similar" (2026-07-13, reworked 2026-07-23).**
  `track_similarity.similar_tracks` feeds radio, the Now Playing "Similar"
  shelf (`GET /api/player/similar/{track_uuid}`, no jitter), `play-similar`
  (the assistant's `play_similar`: a fixed list, archived as a radio
  session, the mode stays off) and, as `_SEED_SCORE`, Discovery's "Similar
  to now playing". Two stages, one statement. Recall: the 600 nearest track
  means (HNSW) UNION a kin arm — every analysed track by the seed's primary
  artists and their Last.fm similars, capped at 1200 by exact mean
  distance. Rank: segment chamfer — for each of the seed's 10 s windows the
  candidate's best window, averaged — minus 0.08 × the weighted Jaccard of
  the two artists' Last.fm tag profiles. The mean only shortlists: a whole
  radio batch fits in distance 0.042–0.070 while one track's own windows
  spread ~0.19, so mean ordering is near-noise, and its recall misses the
  neighbourhood a listener hears — for a Smooth Operator seed, Sade's own
  The Sweetest Taboo sat at mean-rank 678.
- **What the listening probes removed (2026-07-23).** Album-genre overlap
  (broad file tags handed "Pop" rock the maximum bonus against a Sade seed
  while Anita Baker's adjacent tags earned nothing), octave-folded BPM
  distance (the beat tracker locks on non-octave metrical levels, and one
  bad SEED detection poisons the whole pool's column) and the energy delta
  (RMS encodes master loudness, not musical drive) all went, each by
  measurement; artist bio embeddings and instrument profiles were measured
  as candidates and rejected. Hungarian assignment and all-pairs averaging
  scored worse at track grain — all-pairs is mathematically the mean again,
  a one-to-one assignment lets odd intro and outro windows dominate — and
  stay with albums (`album_similarity.py`). The figures are kept in the
  `track_similarity.py` docstring.
- **Tags rank, never gate; the artist cap is structural.** The tag bonus
  lifts an artist's whole catalogue uniformly and raw KNN clusters hard (a
  Tangerine Dream seed put Edgar Froese in 10 of the top 30), so radio keeps
  each artist to two rows of a pool and avoids the same artist back to
  back, the queue tail included — the playing track's own artist is usually
  its nearest neighbour. A jitter of 0.2 on the final score reshuffles
  near-ties: one seed never yields the same station twice, while the shelf
  stays deterministic. Tags and similars are the node's own Last.fm layer
  (local-only since 2026-09-19): a node without it ranks by chamfer alone
  and its kin arm holds the seed's artists only. `artist_tags.weight` is
  INTEGER — the `::numeric` casts keep the Jaccard division from flooring
  to zero.
- **The station dried up after four batches (2026-07-06).** HNSW's default
  40-candidate wave was eaten whole by the growing exclude list and the fill
  silently returned nothing. Every similarity query goes through
  `db_query_with_ef_search` with `ef_search ≥ pool` and iterative scan.
- **Every output has to hear a refill.** Tracks appended behind the playhead
  reach HQPlayer as playlist entries; the other outputs each lost the
  station once. A dozing phone's SSE channel is dead exactly when a refill
  matters, so the browser output hands the fresh queue tail back on the
  renderer's own POST (2026-07-12); the DLNA poll restarts on a gapless
  auto-advance, or the backend goes deaf and radio dies on the next
  boundary (2026-07-23); the local engine reopens its tail when items land
  behind the end of the queue.
- **A radio queue is an ordinary queue.** Reorder is keyed on track UUIDs
  (2026-07-23), the one identity owned and streamed slots both carry — by
  media-file id a station could not be reordered. The start is
  single-flight (2026-09-13): a second start while one runs answers 409.
  In Listening history a station is archived with origin `radio`, titled by
  its seed and labelled "Radio", and replays as a `mix` — the snapshot is a
  static list, and replaying it does not turn radio on. On every hardware
  profile radio is pure pgvector over the embeddings the node holds,
  imported ones included (`docs/design/HARDWARE-TIERS.md`).

### AI assistant

- **Claude Code + MCP tools, not custom RAG**. Earlier version had a 557-line
  `assistant.py` with multi-source retrieval, hybrid search, enrichment pipeline,
  popularity re-ranking. All ripped out. Claude Code with PostgreSQL + HQPlayer
  MCP tools writes SQL directly — more flexible, less code, traceable through
  MCP logs. Main trade-off: each query costs tokens for SQL, but quality is
  higher and maintenance drops.
- **Queries are translated, not transliterated.** "шульце"
  → "shultse" (lossy) vs "Schulze" (correct). Algorithmic transliteration
  destroys proper names and grammatical cases ("від шульца" = genitive).
  Historical: the first translator was Haiku (~$0.001 and ~0.3 s per
  Cyrillic query) in front of the RAG assistant. Since 2026-07 the
  translation is local — MADLAD-400 on CTranslate2
  (`backend/translation.py`), for the English-only CLAP text encoder; the
  trigger is a non-ASCII query, not a Cyrillic one, and ASCII queries bypass
  it.
- **The chat stream reconnects; it never reports a dead socket as a failure.**
  A phone that sleeps mid-generation loses the TLS connection, and the reader
  surfaces that as `TypeError: network error` — which used to be printed in
  the thread while the finished reply sat in the DB unseen. Server-side
  keepalives don't help: they keep proxies from timing the connection out,
  but a client whose socket died silently never learns anything. The fix
  leans on `_LiveRun`, which already outlives its HTTP connection and replays
  its full history to any later subscriber: a transport drop now reattaches
  to `/stream` and repaints the same bubble (404 → the run finished, load the
  row from the DB). Only the backend speaking — `provider_error` or an
  `error` event — is fatal. Reconnects escalate (1/3/9/20s) because
  `navigator.onLine` stays true through most real drops, so there is no
  event to wait on and same-tick retries all burn before the network returns.
- **OpenAI Codex CLI as the second chat agent** (2026-08-23,
  `backend/codex_runner.py` + `codex_cli.py`, provider id `codex`). Mirrors
  the Claude runner shape (150s watchdog, stderr drain, non-root demote,
  same StreamEvent contract) with every difference forced by the CLI:
  no `--system-prompt` → assistant prompt is a file in a Sautium-owned
  workdir passed as `model_instructions_file`, which REPLACES codex's
  built-in coding-agent prompt (the `--system-prompt` analog) and is
  re-read on every spawn, `exec resume` included (measured 2026-08-25);
  volatile player context prefixes the user message so the instructions
  prefix stays cacheable (until 2026-11-19: since then what plays is the
  answer of the assistant tool `get_player_state`, in no prompt and no
  message, SEC-S4). Until 2026-08-25 the prompt rode as AGENTS.md
  and every turn after the first ran WITHOUT it: `exec resume` takes no
  `--cd`, the process cwd fell back to the backend's (the repo, on the
  launcher), and codex told the model the AGENTS.md instructions "no
  longer apply" — the launcher's "codex only searches MusicBrainz when
  asked" complaint was a prompt-less turn 2. Every spawn now pins Popen
  cwd to the workdir. Same day: MCP tools forced DIRECT via
  `features.code_mode.direct_only_tool_namespaces=["mcp__<server>"...]` —
  codex 0.149 otherwise defers every MCP tool behind its code-mode
  `exec` JS host, where the model greps `ALL_TOOLS` by regex before it
  can call anything (the ENABLE_TOOL_SEARCH=false analog) — and, since
  2026-11-27, offered from the first request: codex sends it after 1 s
  without a server still starting, the assistant's answers after ~1.2 s,
  so a fresh turn's first step had no library tool and the model's call
  came back "unsupported call"; `mcp_optional_startup_grace_ms=0` waits
  for each server's own startup timeout (codex 0.151+; 0.149's 1 s was
  fixed, and the tests' probe server started fast enough to hide it); reasoning
  effort `medium` — at `low` terra ran the tag SQL and gave up without
  naming one candidate from its own knowledge, at `medium` it named
  three and verified them in a single parallel mb_resolve round (+4s);
  agent SQL is capped per statement (30s: `DB_QUERY_TIMEOUT` of the in-tree
  `mcp/postgres_server.py` since 2026-11-02, the npm servers' settings
  before it, and the assistant login's own `statement_timeout`) — an OR'd-EXISTS
  join across every tagged artist ran 3+ minutes, ate the whole wallclock and,
  after the SIGKILL, kept running under an orphaned MCP server; inside the
  turn the same failure is a tool error the model retries lighter. The cap
  is a session setting the session may change, so since 2026-11-02 the
  backend also ends every session of the login still open when the last
  live agent turn ends (`claude_code_runner.library_turn`), and every start
  ends what a stopped backend's turn left, before its deltas;
  no `--mcp-config` → the
  SAME MCP configuration (the launcher's mcp-windows.json, the Docker
  backend's `/app/data/mcp-docker.json`) is translated at spawn into
  dotted `-c mcp_servers.*` overrides + `--ignore-user-config` (analog of
  `--strict-mcp-config`), the login's password named in `env_vars` and
  valued in codex's environment, never on its command line (other local
  accounts read process arguments on macOS; Claude Code reads the same
  file by its path); no `--disallowed-tools`. Until 2026-11-02 no
  sandbox either — under any sandbox `codex exec` refused every MCP
  call ("requires approval, but approval policy is never", upstream
  openai/codex#24135), so the runner bypassed approvals and the sandbox.
  Since 2026-11-02 codex keeps both: `sandbox_mode="read-only"` (a
  setting, since `exec resume` takes no `--sandbox`), `approval_policy=
  "never"`, and each MCP server pre-approved with
  `default_tools_approval_mode="approve"` — the per-server approval the
  earlier measurement lacked. Measured against a fake of the API on
  loopback: under the bypass an apply_patch wrote outside the working
  directory; read-only refuses it, and the pre-approved MCP call runs;
  a thread started under the bypass resumes read-only. web_search stays
  `"disabled"` explicitly. Other fences: `--disable shell_tool` (verified
  — the model has no shell), `--disable plugins/apps/multi_agent/
  tool_suggest/goals/image_generation/view_image` (each measured to remove
  roster or prompt noise — the "plugins available but not installed" list
  alone was 3 KB of streaming-service bait per session; view_image read
  any image file and sent it on), prompt-level prohibition. The
  apply_patch file tool has no off switch (feature flag unknown,
  include_apply_patch_tool=false inert — both measured); the sandbox
  refuses its writes. The title one-shot runs on an instructions file of
  its own, so codex's coding-agent prompt never rides along. Auth is auth.json-ONLY — a bare
  OPENAI_API_KEY env is ignored by the CLI (measured, 0.149), so the
  runner mints auth.json via `codex login --with-api-key` when needed,
  and no key reaches the CLI's environment — the backend drops the
  node's credentials before any child starts (`serving.hold_secrets`,
  2026-11-02; before it the runner popped the keys when auth.json
  existed): billing must not silently leave the subscription. Resume
  handle: `chat_sessions.codex_thread_id` next to
  `claude_session_id` — per-agent columns, switching providers
  mid-session resumes each agent's own thread. No sessions sub-mount for
  `~/.codex` (unlike claude_sessions): codex indexes threads in sqlite
  files at the .codex root, splitting `sessions/` onto a project volume
  would desync index from rollouts. Transient `error` JSONL events
  (websocket reconnects) are NOT failures — only `turn.failed` is
  authoritative. Known gap vs Claude: codex has no `system/init` MCP
  health report, so a dead tool server can't be caught pre-answer yet
  (stderr is scanned and logged loudly instead).

### HQPlayer integration

- **XML protocol over TCP port 4321**. HQPlayer Desktop API is simple
  request/response. No auth for local control.
- **Path translation**: Container `/music/...` → Windows `E:/Music/...` at
  scan time — the database stores the path the host sees, which an HQPlayer
  on this machine opens as is; the container translates back for its own
  reads. Both sides see the same files through different mount points.
- **HQPlayers are found, not typed (2026-09-28).** HQPlayer answers its own
  discovery datagram — `<discover/>` on UDP 4321, what HQPlayer Client
  broadcasts — with its name and product; sent unicast it crosses the
  docker bridge like the DLNA sweep's M-SEARCH, so the Output picker's scan
  asks every LAN address for both in one pass and lists each HQPlayer as its
  own entry beside the renderers. Tapping one makes it the HQPlayer the
  node drives (the address rides with the selection, as a renderer's record
  does); "Add device by address" is one entry for both kinds, HQPlayer
  probed first (a box that is both — HQPlayer OS is a renderer too — is
  driven as the HQPlayer). The connection editor is gone. `hqp_endpoints`
  became the registry of every HQPlayer the owner picked; this machine's
  aliases are one HQPlayer. A library of its own is an HQPlayer's on
  ANOTHER machine — a Desktop on a second computer included — and the
  HQPlayer screen syncs it; one on this machine reads this node's folder
  (Valerii's rule, 2026-09-28, replacing "Embedded only").
- **Where HQPlayer runs is read off its address (2026-09-28; a setting for
  one day before that).** An HQPlayer on this machine — loopback, the Docker
  host, one of our own addresses — is handed `file://` URIs at the stored
  paths; any other — a Desktop elsewhere, HQPlayer Embedded on a Raspberry
  Pi — gets `/file/{token}` URLs on the media proxy like a DLNA renderer.
  The mount mode (the path under the root HQPlayer mounted the library at)
  was the same bytes for an extra share on the HQPlayer side and went with
  the setting (Valerii, 2026-09-28); it returns only if Sautium scans files
  over the network itself. Streaming is what HQPlayer Embedded on a
  Raspberry Pi needs (verified against Embedded 6.2.3 / HQPlayer OS: same
  control protocol, no client change). Media URLs name the address HQPlayer can reach
  us at (`streaming/media_host.py`, shared with DLNA), owned-file tokens are an
  HMAC of the path under the node secret (stable across restarts), the drift
  canary and adopt read the playlist back through the same rules, and the
  first status answer after HQPlayer was out of sight (a dropped socket, or
  failed polls across a power cycle — the case a same-tick socket comparison
  missed live on 2026-09-27) triggers an immediate playlist read: a
  restarted HQPlayer (trial-mode Embedded stops every 30 min) that lost the
  mirror gets the queue back at its first answer (since 2026-10-12; the next
  play re-mirrored it through the play-intent gate before). The
  gate's liveness probe asks `GetInfo` — the trial stop keeps the port open
  and closes every connection.
  **The HQPlayer library as a source** (2026-09-27, evening): `hqp_library`
  imports `<LibraryGet/>` as album variants located at that HQPlayer
  (`location`/endpoint on `album_variants`, `hqp_library_files`), through
  the scanner's `import_metadata` with a file sink; the canon reads the
  `owned_files` view and stamps recording MBIDs on both tables. Live: the
  Pi's 928-file library (a flash drive + one shared folder) landed 429 of 845
  tracks on existing rows, 45 albums gained a second variant; 8 local/copy
  pairs stayed twin "(Alt)" editions — editions are resolved per album row,
  the release-group fold followed the same night (below). Later that night every
  owned gate, page and tool took the `owned_files` rule: the artist and
  genre pages, the Home shelves, `library_stats` (migration 029), session
  replay, radio and play-similar (the copy the ACTIVE output opens
  natively, else a stream), text embeddings, the lyrics planner, the
  scrobble canon, the MB slice tiers, the share scope and the assistant
  prompt — the audit found 40-odd `media_files` sites that still meant
  "owned". A held album keeps its Cover Art Archive cover: the discography
  reconcile used to clear `cover_url` from every album with a variant.
  The "(Alt)" twins (a rip and its copy as two rows of one release group)
  fold in the canon: `_split_album_editions` tests a lone edition against
  the RG's other owned rows with the edition grouping and merges it into
  the row named for the RG — identical track-id sets count as one edition
  (two copies' recording stamps can disagree where MB binds a title to
  several recordings), and the recording Jaccard now needs both sides
  well stamped (one shared stamp on a sparsely stamped variant read as
  1.0 and would have folded a single into an album). The scanner never
  stamped `raw_title` (only the 2026-06 folder-album migration had) —
  fixed at variant creation, HQP variants re-stamped by the sync.
  The next layer down (2026-09-28): a folded album showed one song as
  three rows — "Eyesdown (feat. Adreya Triana)" / "ft. Andreya Triana" /
  "Eyesdown" — because the track uuid is the title as tagged;
  `fold_credit_duplicates` merges rows of one album that differ by a
  featuring credit when they never share a variant and a file of each
  sits at the same slot or length (19 merged, 13 vetoed as real duets and
  remixes, 3 left unproven on the master). Identity itself stays the
  tagged title: folding the credit into `normalize` is a network-wide
  identity migration, not a canon pass. Its keeper is the one rule of every
  fold since 2026-11-26 (`content._keeper`): the title MusicBrainz's
  recording carries, else the smallest uuid — it had been the older row,
  which differs from node to node.
  Retired 2026-12-02 (CANON-SYNC-1): a file's title is its tag's, less a
  remaster note alone (`canon.occurrence.file_identity`) — "feat." is a
  distinction — and a fold that read both rows was a decision a node
  holding one copy could not make.
  Same night: rows of one tag holding different discs fold on their
  folder names (CD1/CD2/CD3, Disc 2) — the local scanner leaves
  `disc_number` at 1 for such rips — and the fingerprint titles run
  through `normalize` (3 more folds on the master).
  Morning of 2026-09-28: an HQPlayer library became a thing with an
  identity (`hqp_endpoints`, migration 030: name, GetInfo facts, the
  library hash the last sync saw; the mount mapping it also carried went
  the same day with the mount mode, migration 031) — a friend's streamer
  or the Pi after a DHCP lease is recognised at a new address by its hash,
  a different box that inherits an address is a new library, and the
  owner forgets a library on the HQPlayer screen ("Forget this library") or
  by the `×` on its picker row; an HQPlayer on this machine is never synced
  (`has_own_library`, read off the address), so the node's own files are
  never imported as copies. Then the queue: an
  output switch keeps identities and re-reads each slot for the new
  output (`QueueItem.play`, `playback/substitute.py`) — a rip here, this
  HQPlayer's own copy, or a stream fetched a lead window ahead and landed
  on the slot as it buffers; no switch touches `source`, so the way back to
  the HQPlayer that opens it natively is free (only a file leaving the
  library moves it, since 2026-09-30 — "A queued file that leaves the
  library"). The HQPlayer output takes
  native copies only (HQPlayer fetches an http entry at add time, so an
  unbuffered stream cannot sit in its 1:1 mirror). The pure substitute
  test drives a fake proxy through the lead window; the copy resolution
  is a database test over both file tables.
  Lesson: the first import of an
  endpoint is a previewed decision — a tap on the Desktop endpoint imported
  21k files of the same library as copies before it was cancelled and
  reverted (`--forget-endpoint`); `album_genres.count` for the albums that
  import touched stayed roughly doubled (no per-file record to undo it).
- **A SelectTrack starts a stopped HQPlayer** (Desktop 6.2.4, 2026-10-11).
  The one-second beat between select and play on a resume rested on the
  opposite reading and is gone: a start is a build, and Play waits for its
  own answer. No path sends a SelectTrack just to ready a slot — a queue
  rebuilt while stopped sent one, and played; a paused one is now left
  stopped at its spot, resumed by the play press.
- **A DSP change waits out a build** (2026-10-11). HQPlayer answers nothing
  while it builds a setting and carries out afterwards what was sent
  meanwhile, so the 5 s command client reported a long filter build as a
  failure, and the knobs after it as "not connected", while HQPlayer applied
  them later anyway. The end of a build is the answer to a request held on
  the same client — a new connection is accepted all through it, and the
  meter's first frame comes after the answer — and the one build watch
  (`hqp_link.BuildWatch`) holds every other command out meanwhile.
- **People are refused, background work waits a build out** (2026-10-12).
  Refusing every command at once (409) during a build was right for a tap
  and wrong for the work behind it: a filler adding an album died on the
  refusal, the radio start answered 500 with the session already rotated,
  a re-bind of the queue's files dropped, and an output switch swallowed
  its Stop, leaving HQPlayer playing undriven beside the new output.
  Background work now waits for the build's end through one mechanism
  (`hqp_link.through`: the watch's event, bounded by the build limit, called
  off when the work goes elsewhere), checks again whether it is still
  wanted and goes on, or gives up with why when HQPlayer does not finish or
  goes away; the switch goes on at once and the Stop follows the build,
  called off if HQPlayer is picked again first. A held answer whose
  connection breaks is HQPlayer gone or restarted — no build, no
  `unfinished` — and the poller reads its return as any other: counting
  every miss only while the build was on had hidden a restart (the mirror
  never marked lost) and kept a vanished HQPlayer "building" forever. A
  start waits without the queue lock — a Play holding it through a start
  build parked every queue edit behind it — and the play gate's probe goes
  under the command lock, where a command's silence turning into a build is
  busy, not "offline". The assistants' transport goes through the backend's
  routes: their own connections set off builds the watch never heard of.
- **One link per HQPlayer** (2026-10-12). The fixes above kept landing on
  two questions — whose command is this, and when may it go: work outlived
  the HQPlayer it was made for, a start left for later overrode a later
  intent, and neither the node stop nor an address change cancelled
  anything. Everything this node says to an HQPlayer now goes through that
  HQPlayer's link (`playback/hqp_link.py`): one connection, one request of
  this node's on it at a time — two connections only sent requests into each other's
  silences, and HQPlayer's one control thread answers in order anyway — an
  intent clock that drops what was left for later once a newer intent
  supersedes it, checked right before the bytes go, and a life cycle:
  another HQPlayer retires the old link, the node stop closes every link
  first, sockets shut down and closed so a blocked read ends on Windows
  too. A dedicated executor thread per HQPlayer was weighed and not taken:
  the caller's thread already sends one request at a time, and a thread of
  its own added no coverage. The link's invariants are checked under random
  interleavings by a seeded scenario runner
  (`tests/test_hqp_link_scenarios.py`); taking one guarantee out of the
  link — the check right before the send, a question waiting for the
  connection's owner, the wake at a build's end — fails it within a dozen
  seeds, and the run found a filler that a pick of another HQPlayer stopped
  for good. Around the link: a queue edit HQPlayer could not take lands in
  the queue all the same, the mirror lost, and HQPlayer gets the queue back
  once it answers; the resume spot names a queue item; listening history
  rotates only once the output took the queue.
- **The link reviewed again** (2026-10-12). A review of the three link
  commits found faults, nearly all regressions of those commits: one file
  HQPlayer refused kept a re-mirror going round, a lost mirror read as an
  unhealthy output
  (so a switch away sent no Stop), and a command sequence held the
  connection for an album's adds while the poller waited. The fixes: each
  request takes the connection for itself, and after a command a build or a
  Stop's teardown may follow it passes on, to the sequence's next request or
  to a Status the link holds itself; the mirror has one state — in step, a
  tail mirror, lost, drifted — and HQPlayer is back only when it ended a
  connection, never on a reconnect of our own; what HQPlayer refuses leaves
  the queue only when it took the rest of the batch, and a person's replace
  or append refused whole commits nothing; a play press on a playlist that
  is no mirror rebuilds it in the background; the switch-away Stop is judged
  on what HQPlayer was given and the switch waits a second at most for it;
  one line for an HQPlayer that refuses people, a filler that never sleeps,
  a benchmark put-back the owner's newer change supersedes. Lesson: a test
  that guards a fix must fail on the code without it — four of this round's
  passed on the old code for the wrong reason (a Stop the fixture's own
  attach had sent, adds the fixture had made), caught only by running each
  against the parent commit and against a mutation of the new code.
- **Gaps, not removal** (2026-10-13). The next review found that removal
  broke what an output switch promises: a slot held only in another
  HQPlayer's library, or one whose file left the library, was handed over,
  refused and deleted from the queue at the first mirror, so the switch back
  found it gone. A slot an HQPlayer does not hold is now a gap of that
  output: it stays in the queue, named in the playlist, and is never handed
  over — HQPlayer's playlist is the queue without its gaps, in order, and
  each slot's way in is read again at every mirroring, so a copy that came
  back is taken; a file HQPlayer refused is tried again at the next full
  mirror. A queue slot and HQPlayer's entry are different types (`Entry`),
  translated by one layout, and the client's SelectTrack and PlaylistRemove
  take only an entry. On the way: the clear of a full mirror rode on the
  first add alone, so a refused first file left the new queue behind the old
  playlist (pre-existing); the mirror steps asked for HQPlayer's slot
  through the poller's guard against a read made before a commit — a guard
  for one caller that, inside their own mutation, refused every tail-mirror
  edit. Lesson: a rule about one batch (what HQPlayer refused) must not
  decide what the queue — which every output shares — holds.
- **A wait another thread ends closes its own socket** (2026-10-13). A
  benchmark cancel waited its whole 45 s answer now and then — once in 6 to
  40 cancels — because the cancelling thread shut down and closed the socket
  the run was reading: CPython reads the descriptor, lets the GIL go, then
  polls it, so a close in between left the read polling a number that was
  free or already another socket's, and macOS does not wake a poll on a
  close. Every wait on HQPlayer now watches its socket and a socketpair
  together (`hqplayer_client.Waker`, through the selectors module's
  default — `select.select` refuses a descriptor past 1023); another thread
  wakes it, and the waiting thread closes its own socket — the links' reads
  and connects, the benchmark's, the meter's. A wake-up that comes before the
  wait is kept until a wait meets it. The same commit: the request a
  command's silence passes to waits as that command may make it (watched to
  the build limit, or `STOP_ANSWER_S`), and past `STOP_ANSWER_S` HQPlayer is
  not answering before the connection goes on. Lesson: a test of who closes
  what is red every time where a loop of the symptom is red now and then.
- **The play press: the newest word wins** (2026-10-13). A play press held
  the queue lock through its whole hand-over, and every play route took that
  lock first: a second Play, a tap or Next waited out the adds, a Play that
  came while one was pending joined it without a word of its own (Play,
  Pause, Play ended stopped; a tap played the first press's track), and a
  queue edit waited too. The press now reads the queue under the lock, hands
  it over off it, and judges what HQPlayer took under it again; a route
  takes the queue lock only to attach an output. Every play intent made
  while it runs is a start of its own, numbered as it comes, and the newest
  one no newer intent superseded goes at its end; a Pause or a Stop drops
  the start while the hand-over completes. On the way: a start spends the
  spot under the command lock, and a start dropped later puts its spot back
  only if nothing moved it since (a dropped press start re-armed a spot under
  a playing track); a start given up on past the build limit and then taken
  by HQPlayer is judged at its next answer; a DSP change reads the entry it
  would resume in its own command sequence (it read the old queue's while a replace
  still added, and its resume cancelled the new album's Play); the detach
  waits for no teardown (the owed Stop's, a person's Stop just before) and
  not for the old poller.
  Lesson: an intent that joins pending work without a number of its own is
  not the newest word — it is no word at all.
- **A switch away is a person's word** (2026-10-13). A switch supersedes
  what was made for the output it leaves — a benchmark run's owed put-back,
  the rest of a DSP change, a start left for later — and every detach said
  "switch", two that are none among them: the play gate re-attaching the
  HQPlayer it drives after an unanswered probe, and a benchmark run's own
  hold. The first closed an owed put-back as left to the owner, HQPlayer on
  the run's test settings with its volume at the bottom of the range. Only a
  person's word says it now — their release of the output, or another
  HQPlayer picked — and a new run takes a put-back still owed before it
  reads what it found. A put-back a person's change did supersede stays
  superseded — their change wins, and the volume is never raised after it
  — and is no longer a line in the run's record
  alone: one notice, in the notices channel and on the HQPlayer screen,
  names each setting still at the run's test value (now → before the run)
  and the volume left to raise; it ends once each of them changed, or a new
  run starts (`hqp_benchmark_runs.left_at`). On the way: the drift canary's
  verdict is a compare-and-set on the mirror's moves (a loss between its
  read and its "in step" was undone); the reading tools go on while
  HQPlayer refuses commands, and the status tool says its line; a radio
  begun on a stopped HQPlayer loses the mirror — the clear keeps the
  reading entry only while one plays, so the seed was gone from a playlist
  marked in step; an attach that finds HQPlayer playing judges its playlist
  at once — a tap ahead of the poller's first answer selected into another
  controller's playlist and played its entry. Lesson: an intent clock is
  ticked by the decision, never by the mechanism that serves it — a detach
  serves a switch, a re-attach and a hold alike.
- **A refusal of everything is no gap** (2026-10-13). The review of the
  series found the gaps commit's own regression: a mirror batch HQPlayer
  refused whole made every slot a gap, and over its empty playlist the
  canary then read "the queue without its gaps" — in step — so Play sent a
  bare Play to nothing and every tap was refused, until a new queue. A
  refused file is now a gap only while HQPlayer took others of its batch
  (beside a slot it cannot open at all), and the refusals are the
  HQPlayer's (its link's), not one attachment's: a
  backend attached again read a refused gap as drift and rebuilt on the
  next Next. A "play next" goes after the last entry HQPlayer holds at or
  before its anchor — a spot on a gap, a run's piece HQPlayer does not hold,
  a tail mirror counted from the entry read; it fell back to HQPlayer's end
  unmarked. A gap is never the entry HQPlayer reads (the same track queued
  as a gap elsewhere stopped the reconverge); a tail edit behind a file
  queued twice lands on no copy by a guess; a radio that keeps the entry
  read leaves the mirror in step. The queue sheet now fades a gap and says
  why on a line of its own; a tap answers the output's words. Lesson: a
  rule about what HQPlayer holds must count what it holds — an empty
  playlist and a queue of gaps compared equal.
- **What HQPlayer answers late, it still does** (2026-10-13). A removal or
  the radio's clear HQPlayer left unanswered within its wait was taken as
  refused — the queue kept the slot, the mirror stayed in step — and
  HQPlayer carried it out after its silence, so the next removal by index
  took the wrong entry. Unanswered is now a silence, as it was for adds:
  the queue takes the edit, the mirror is lost, and HQPlayer answering
  again gets the queue back. A new order is applied only to the order of
  the queue it was planned on (a filler's append landing between the
  route's read and the apply left HQPlayer in another order than the queue,
  "in step"), refused whole otherwise. An entry not ours that HQPlayer
  reads while the mirror is in step is judged at that answer, not at the
  canary's next turn half a minute later, during which a tap selected into
  the other controller's playlist. Lesson: an edit planned off the lock is
  a compare-and-set or a guess.
- **Only a live press takes words** (2026-10-13). The press joined every
  Play, tap, Next, Pause and Stop without asking whether a new queue had
  overtaken it: a Play while a picked album loaded cancelled the album's
  start and joined a press that led nowhere — nothing played — and a Pause
  after a radio start sent nothing. A press takes words only while its
  queue and its hand-over stand — and only then does the reconverge leave
  HQPlayer's playlist to it; a new queue is the newest word as it is
  asked (numbered before it waits for the command lock), so the hand-over's
  next add is dropped instead of waited out for seconds, and a Play made
  while the new queue is handed over plays that queue. A Seek during a
  press moves the newest word's second instead of waiting the hand-over out
  and dropping the start. A plain Play spends the spot: a Play during a
  reorder's rebuild left the old spot under what played (and started the
  wrong track — the lesson below). Around it: the judge of a start given
  up on waits for a
  tick that names a slot; "ours" at a switch is what this attachment handed
  HQPlayer, never the process's ledger of every file ever handed; the
  benchmark's hold lends the link before it detaches the backend; the play
  gate asks nothing while the press drives HQPlayer; a switch waits for no
  Stop still waiting its turn on the connection. Lesson: a pending word
  belongs to the work that will carry it out — once that work is overtaken,
  joining it is dropping the word.
- **A word names a track while the queue is in flight** (2026-10-13). A
  replace, a new order, a re-bind and the radio's clear hand HQPlayer a
  playlist before the queue commits it, and the words a person made
  meanwhile were translated by slot against the queue as it stood: a tap on
  the old sheet's third row during a new album's hand-over played the new
  album's third track, and a Play during a reorder's rebuild started
  HQPlayer's entry 1 of the new order from 0:00, dropping the rebuild's own
  resume of the track that played. The mutation now holds the words as a
  play press does (`PlayerBackend.mutation`): each names a track — the tap
  carries the one the sheet showed (`/jump`'s `track_id`) — translated
  against what HQPlayer is handed, the newest goes once the queue stands,
  and a Play joins the start the mutation owes. Lesson: a slot is a name
  for a track only while the queue under it holds still; carry the identity
  and translate it against what the output is handed.
- **A run left to the owner is written where it happens** (2026-10-13). A
  person's switch away or DSP change superseded a benchmark run's owed
  put-back only in what the process held: after a restart, HQPlayer picked
  and answering again had the run put back over their change and its volume
  raised. The supersession is now the run's row (`left_by_person`), and a
  knob the owner set in HQPlayer's own window counts too — judged knob by
  knob on what HQPlayer answers once it is not building: one that is
  neither the run's last point nor what was there before it is theirs. The
  notice of such a run stands on its row (a restart or another output no
  longer ended and raised it again), names what is left from the lists of
  the mode the run measured, and ends only once a new run opened its row;
  the database failing a read or a write of it costs the notice, never the
  poll. Lesson: a decision a person made is state — kept only in memory, it
  is undone by the next restart.
- **Every wait of a connect is one the node can end** (2026-10-13). Three
  waits still escaped the wake channel: the meter's connect, which a page's
  stop ended for good even when the page turned the meter on again before
  it was made (and a stop's wake-up that outlived it closed the stream it
  then opened); a request that held the connection outside a wait when its
  link closed, whose socket stayed open; and the connect's name lookup,
  which nothing could wake or bound — a `.local` HQPlayer switched off held
  the node stop for seconds. The lookup now runs on a helper the same wait
  watches, a closed link's holder closes its socket as it lets go, and the
  meter's newest wish decides whether a connect that was stopped connects
  again. The media host's own lookup of the same name, at each attach and
  each read of HQPlayer's state, is still neither woken nor bounded: such
  an HQPlayer can still hold an attach, and the node stop behind it, for
  seconds (open, 2026-10-14). Lesson: a wake-up is about a moment — spend
  it when the moment has passed, or it ends the next one.
- **A property runner must ask that something happens** (2026-10-13). The
  scenario runner checked that nothing went wrong and never that the music
  played: a press that never handed the queue over, or every start dropped,
  passed a dozen seeds; a refusal at rest passed as "busy"; the tail mirror
  it claimed to check was never reached at rest; and two of its checks read
  the wrong evidence (the last drift logged instead of the move that made
  the state, a radio's mark kept past its own step). At rest a press must
  now be taken unless HQPlayer is away, silent, building or its breaker
  open, and the track it starts must play; every move of the mirror is
  logged with its reason; the step that makes a tail mirror makes its own
  precondition and is judged at rest. Lesson: invariants of the form
  "never" need a twin of the form "eventually", or a system that does
  nothing passes them all.
- **An oracle's false alarm is a way the design gets there** (2026-10-14).
  The "eventually" checks above called the design a fault: a link that
  refuses until it hears HQPlayer after a build, a build of HQPlayer's own
  left armed for the rest's press, a pressed file HQPlayer refused (the next
  track plays) — and the tail mirror was still never judged, the rest's
  press always beating the reconverge it waited for. The rest now waits for
  every way the design converges — the link hearing HQPlayer, the reconverge
  a silence made due — and judges the track the press starts; it is quiet
  (nothing armed), says what never got quiet, and the runner's own judgments
  have tests. Lesson: before an "eventually" may fail, every path to it the
  design has must have had its turn.
- **An oracle may not be excused by its own setup** (2026-10-14). The tail
  mirror judged at rest still could not fail: a tail that did not hold was
  waited on until the canary drifted it, and the drift was excused as an
  edit made elsewhere by the very entry the tail step had put before the
  playing one. Right after that step a tail that does not hold is now a
  broken invariant at once, and a tail's drift is explained only by an
  entry at or behind the one HQPlayer reads. The self-test of the rest's
  wait after an unfinished build asked only that nothing broke; it now asks
  that the press was taken. Lesson: an explanation an oracle accepts must
  not be one its own setup supplies.
- **The order of intents is the order of the asks** (2026-10-14). The
  intent clock numbered a new queue and a rebuild as they were asked and
  everything else once it held the command lock. A queue edit refused with
  409 while HQPlayer built had still superseded — it cancelled a DSP
  change's resume and HQPlayer stayed stopped; a Play asked before a new
  order but waiting its turn behind a slow command was numbered after it and
  cancelled the order's resume; and a replace or a rebuild was numbered
  after it began holding words, so a word between — the reconverge cutting
  a CUE slice for its URIs — was older than the mutation and dropped though
  the route had named what it starts. Every intent is now numbered as it is
  asked and holds once its sequence has the lock; a new queue and a rebuild
  hold from their ask and are withdrawn if the lock refuses them; a mutation
  takes its number in the step that begins holding words. The scenario
  runner spreads a sequence's ask and its taking the lock apart at random
  and checks that no number is taken at the lock. Lesson: one clock read at
  two moments is two clocks.
- **A held word answers for itself** (2026-10-14). The words a person made
  while a queue mutation handed HQPlayer its playlist were carried out
  inside the mutation's own call: a Pause held during the radio's clear that
  met a silence or a filter's build raised its refusal into the radio's
  route — 409 after the radio's queue had committed, and no radio. On a
  tail mirror a held tap was started at the layout's entry, which names no
  slot there, and the playing track restarted; a mutation that did not
  commit dropped a Pause its route had answered; Pause, Seek, Play lost the
  Seek; a tap that read the words as the mutation ended joined a mutation
  that was over. The words now go once the queue lock is let go, committed
  or not, as the same words would go then, each with its own outcome —
  overtaken by a newer word, waited out past a build, or logged — and a
  start whose track the queue does not hold is said with the refusal of the
  queue that did not commit. Lesson: what a mutation holds for a person is
  the person's, its outcome included.
- **A tap names its track, whenever it is made** (2026-10-14). The sheet
  sent the track a row showed only so that a mutation in flight could find
  it; with none in flight the slot alone was played — a sheet not yet
  refreshed after a queue was played from another device started that
  queue's track at the tapped row — and a "play next" or a removal, which
  move HQPlayer's entries under a slot, held no words: a tap during one
  started the entry its slot had before the move. The jump route now plays
  the track the row showed wherever the queue holds it, for every output,
  refuses one the queue no longer holds, and a "play next" and a removal
  hold a person's words as the other mutations do. Lesson: an index is a
  name only for the list the reader saw.
- **No answer is no reading** (2026-10-14). A "play next" whose PlaylistGet
  HQPlayer left unanswered took the empty list for a playlist shorter than
  the queue and marked it drifted — an edit made elsewhere, which nothing
  mends — so HQPlayer played the old next track; it is a silence now, the
  mirror lost and the queue given back at the next answer. The same
  confusion of "not read" with "read as": the at-once judge of an entry not
  ours was spent when asked, not when it judged, so a tick whose read
  failed left the entry to the canary's half-minute cadence; a new order was
  refused as made on another queue when only a slot's way in had been read
  again — it is checked against the order of the queue now; a new order
  behind a tail entry that names no one slot of the queue's was answered as
  a refusal of HQPlayer's instead of being the queue's; and a new order at a
  spot on a gap moved the spot to the next track. Lesson: an absence of an
  answer is not an answer of absence.
- **What HQPlayer boots with is no one's change** (2026-10-14). A benchmark
  run HQPlayer went away under (powered off, restarted) owed its put-back
  to the next answer, and that put-back judged HQPlayer as it found it:
  the mode or the volume HQPlayer booted with read as the owner's change,
  so the run was left to the owner — the test settings kept, a level the
  box had saved taken for theirs. Such a run is marked as it ends
  (`lost_at`) and put back whole once HQPlayer answers. Its volume is
  lowered when HQPlayer came back louder, raised only from the level the
  run set itself, and otherwise left — and one notice says HQPlayer
  restarted during the run and its settings were put back. The bookkeeping
  of the notice of a run left to the owner had the same blind spots: a
  NOTIFY the database refused cost the poll a miss; a list HQPlayer did not
  give was never asked again; in another mode the notice ended though the
  measured mode still kept the run's test values (HQPlayer keeps one
  selection per mode); a close overtaking the poller's first read was
  kept as "no run left"; a person's DSP change waiting for the lock could
  record a put-back that went as left to them; and a new run's first step
  closed a run the owner had changed with a notice the new run then ended.
  Lesson: a state you did not see set is evidence of nothing but itself.
- **A licence to put back is bounded by what licenses it** (2026-10-14).
  The whole put-back of a run HQPlayer went away under had no bound: at
  the node's next meeting with HQPlayer — the poller's first answer after
  its back-off, or the attach after the node was stopped or asleep — it
  stopped HQPlayer and reset its mode and selection whatever HQPlayer did,
  another controller's playback included, and the mirror then replaced
  that controller's playlist. It now goes whole only while HQPlayer shows
  what a box that just booted shows — stopped, reading no other
  controller's entry — and otherwise the run is judged as any run cut
  short. A run cancelled during a silent build was marked lost too — a
  busy HQPlayer is no lost one: the mark is now for a connection HQPlayer
  closed, reset or refused, the causes the poller's "came back" reads. The
  notice names the run's date and says the connection was lost, never
  that HQPlayer restarted. With them: the whole put-back left the measured
  mode's own selection when HQPlayer came back in the mode the run found
  (HQPlayer keeps one per mode); the restored notice, once seen, came back
  unseen at the next visit (the seen map was written from the filtered
  list); a new run's start closed the run it took with a notice the run
  ended a moment later; and a switch away accepted at once could record a
  put-back that went as left. Lesson: a licence granted by a moment ends
  with that moment.
- **A put-back's end is what it met** (2026-10-14). A switch away that
  woke the put-back's request on its way read as a failure to retry, and
  the run was recorded nowhere: after a restart the person's choice was
  overwritten. The put-back of a run cut short by the node's own stop
  entered a mode it never read. The node's own entries — at a new run's
  first step, the run's DSD source, streams of an earlier session — read
  as another controller's. And a lost run was judged by the class of the
  last failure, not by whether HQPlayer had closed, reset or refused the
  connection. Each now ends as what happened. Lesson: judge by the events
  you counted, not by the last error you happened to hold.
- **A held word goes under the number it was held with** (2026-10-14). The
  words a person made while a queue mutation handed HQPlayer its playlist
  were carried out as fresh intents, numbered as they went: a Play pressed
  after a held Pause, waiting its turn behind a slow command, went first,
  and the Pause then undid it; and a Seek after a held Pause took a number
  of its own, so the carry-out found the Pause and the Seek overtaken by
  that very Seek and sent neither — the route had answered ok, the music
  played on. A held word now goes under its own number with no intent of
  its own, and a Seek after a halt only moves the halt's second, as in a
  play press. With it: a DSP change made while a Pause was held read
  HQPlayer as playing and resumed it after its build; a Next with nothing
  to start started playback at a stopped spot; a new queue HQPlayer refused
  whole answered as if nothing were wrong and dropped what a tap made
  meanwhile could not do; a Next held over a "play next" HQPlayer refused
  was lost; Seek, Pause, Play lost the Seek. Lesson: a held word is the
  same word later, not a new one.
- **An early number has one owner** (2026-10-14). A new queue's or a
  rebuild's number holds from its ask, and was withdrawn only when the
  command lock refused its sequence. The reconverge asks its number and
  then makes each slot's URI: when that failed (a media port another
  process held), the number stayed pending for the life of the link, and
  every start or resume older than it was dropped as "the queue was taken
  afresh". The hand-over now owns its number from the ask to the end:
  published once its sequence holds the lock, withdrawn on any exit before
  that. Lesson: a resource asked in one place and released in another leaks
  on every path between them.
- **A new order names slots, on its own output** (2026-10-14). The reorder
  plan named its slots by track id: a track queued twice from two rips was
  handed to HQPlayer as the first rip twice, a tap on its second copy
  during the edit restarted the first, and a re-bind that cleared a slot's
  track id between the route's read and the apply misplaced that slot —
  HQPlayer and the queue apart, the mirror "in step". Checked by identity
  against the queue's items, a plan made on one HQPlayer was also taken on
  another chosen before the apply, which started B from A's position. The
  plan is now the queue's items in their new order, and it is refused on
  any output but the one it was made on; a step HQPlayer refuses is its
  answer (OutputRefused), logged once in its words, never as a fault.
  Lesson: an id is a name, a slot is a thing — order things.
- **In step is a reading, not a memory** (2026-10-14). "No answer is no
  reading" had reached the "play next" and the removal, not two more edits:
  a seamless new order whose removal HQPlayer left unanswered answered 503,
  kept the old order and marked the playlist drifted — nothing mends a
  drift — while HQPlayer removed the track late; and the reconverge's
  repair, met by the same silence, left the mirror lost for good, never due
  again. A re-bind took a playlist HQPlayer did not give for an empty one.
  And in step, a seamless new order and a "play next" took the playing slot
  from the last status: HQPlayer moving on by itself in that second made
  the edit remove the entry it now played — the sound stopped — or a
  rebuild start the finished track again. The edits now read HQPlayer's
  entry in their own sequence, as the tail mirror's did: moved on, a new
  order is the queue's and the mirror lost — what plays is never stopped
  nor restarted, the reconverge repairs behind it — and a "play next" goes
  behind what HQPlayer reads. Lesson: the state an edit acts on is read in
  the edit, not remembered from before it.
- **What the edit read, both sides take** (2026-10-14). The in-step read
  put a "play next" behind the slot HQPlayer had moved on to, while the
  queue still took it behind the slot of the last status: the two apart,
  the mirror said in step — a removal of the new track by its row then
  removed the playing one, and a tap on it restarted what played. The
  output now names the slot it went behind, and the queue puts the tracks
  there. The same reads took a status that gives no verdict — a state the
  SDK does not name, an entry HQPlayer is opening — as leave to act, and
  removed or restarted what HQPlayer was starting: such a status is now no
  reading, the edit the queue's and the mirror lost. A rebuild that sent
  nothing for it left a failed attempt for Now Playing to explain; a Play's
  repair of a drifted playlist that met a silence armed nothing, and
  HQPlayer's late removal left it short with nothing to mend it. Lesson:
  a reading taken in one place must be the one every party acts on.
- **One rule, every reader** (2026-10-14). The read a "play next" makes
  in its own sequence was the one in-step read that still took another
  controller's entry, or a state the SDK does not name, as HQPlayer
  reading its anchor: it removed the entries behind the anchor — the one
  another controller played among them — and HQPlayer stopped. It now
  reads as a new order's reads do. Lesson: a rule stated for "the reads"
  is checked at every read, not at the first two.
- **Decided late, numbered as asked** (2026-10-14). The tap decided again
  under the command lock took a fresh number when a mutation held it or
  it became a play press: a Pause the person made while the tap waited
  its turn was then older than it, and the tapped track played over the
  Pause. Its sequence also held its number from the moment it had the
  lock, before it decided: a tap refused there still dropped a new queue's
  own start, and nothing played. And it looked its slot up by the queue
  item, so a replace that committed meanwhile with the same track refused
  it. The tap now reserves its number as it asks, holds it only once it
  goes (HqpLink.hold_as) — held, pressed or started under that very
  number — and finds its slot by its track. The scenario runner checks
  every number a sequence publishes under the lock, not only the first.
  Lesson: deciding later must not mean asking later.
- **A held word is the word later, with all it meant** (2026-10-14). A held
  Seek after a held Play went raw to HQPlayer when that Play became a play
  press, in the middle of its hand-over, and was lost; it now moves that
  press's start. A held Next or Previous was counted again on the queue as
  it stands only when its target was gone, so over a "play next" or a
  removal HQPlayer refused it landed where the refused layout put it, and
  a Play or a Seek after it dropped the count; a held step that finds a
  slot among what HQPlayer is handed now always counts on the queue as it
  stands from where it began, and keeps its count through the words after
  it. Lesson: carry a word out as the person meant it then, on the queue
  as it is now.
- **What the edit read, the words count from** (2026-10-14). A "play next"
  that found HQPlayer moved on went behind the track it read, but the
  words held meanwhile still counted from the track of the status before,
  on the old anchor's layout: a Next made during the insert restarted the
  track HQPlayer played, where the route had said the new track starts.
  They now count from the track the insert read. And a held Seek met by
  the press its batch's Play became moved that press's newest start even
  when a tap made after the Seek led it; it now moves only a start no
  newer than itself. Lesson: when a reading moves the anchor, move all
  that counts from it.
- **A mode HQPlayer does not show is read before it is judged**
  (2026-10-14). The put-back of a run cut short by the node's own stop had
  stopped entering the mode the run measured, since it reset a selection it
  never read; but when the owner had only gone back to their own mode, that
  mode kept the run's test point under a note saying the settings went
  back, and the next run of that mode took it for the owner's own. The
  mode is now entered and read, and judged knob by knob as the rest — only
  on an HQPlayer at rest, since switching its mode restarts its output;
  busy, the run is marked, a notice says so, and the mode is judged at
  HQPlayer's nearest rest or at a new run's start — after the run's own
  Stop (2026-10-15: the first cut checked there before it, under the
  owner's track) — before that run reads the owner's selection. Lesson:
  what you cannot see is neither yours nor theirs until you look; and a
  rest is what HQPlayer shows, never what the caller expects of it.
- **A check is no poll** (2026-10-15). The check of a measured mode left
  unchecked tried again at every tick of the same rest whenever it found no
  verdict — HQPlayer refusing the SetMode into the mode, or showing no State
  there, or the database refusing the verdict — so HQPlayer was asked to
  switch every second, and switched into the mode and back whenever it took
  the switch, each time restarting its output; its note and notice said
  "HQPlayer was busy" of an HQPlayer at rest; and every new run was refused
  at its start, a run of another mode too, so a mode the output no longer
  offers blocked the benchmark for good. Now every rest tries once: busy, or
  the verdict not written, not again until HQPlayer moves; at rest and not
  let through, not at any later rest — only a new run's start tries again
  (migration 040), and it refuses only a run that would read that mode. The
  notice says HQPlayer did not let the settings be read, and that they are
  checked again before the next run at the latest; the run's note names the
  reason. The rest a try is spent at is the one the check reads HQPlayer in
  itself (2026-10-21): keyed by the poller's read, which comes first, a
  check that found HQPlayer moved since spent its try at the rest it had
  left, and the next answer tried the same rest again. Lesson: a try that
  ends without a verdict is an outcome, and it is recorded as one.
- **Where a check found HQPlayer, it goes back to** (2026-10-15). A check of
  a measured mode put the found mode's selection back without looking where
  HQPlayer was: when HQPlayer refused the way back, that selection was set
  inside the measured mode; and a check cut short between its two SetModes
  left HQPlayer in the measured mode, which the next check took for the mode
  it was found in — the owner's mode never put back, and nothing said so.
  Before it leaves, a check now keeps the mode it found and that mode's
  selection by name on the run's row (migration 041): the return point. The
  next check — a put-back's own too — or run start goes back there first, on
  a stopped HQPlayer, and only then judges — after a node restart too — and
  a run never reads the mode Sautium left HQPlayer in as the owner's. The
  point goes when HQPlayer is back there (the way back, or the owner's own
  switch, which the poller sees) or a person's change makes HQPlayer theirs;
  while it stands, the notice says where HQPlayer was. Lesson: a round trip
  is done only once it is back, and where it must come back to is written
  down before it leaves.
- **A run's start is a rest** (2026-10-15). A run's own Stop made no rest
  while HQPlayer stopped on another controller's entry: a mode a run before
  had left unchecked was not tried there, and a run of another mode went —
  under a notice saying the settings are checked again before the next run
  at the latest. The start is the owner's own act, and the run takes
  HQPlayer over anyway: its own Stop is the rest now, whatever entry
  HQPlayer stopped on, and the mark is tried before every run of that
  HQPlayer: judged once HQPlayer carries the Stop out — one it does not
  carry out makes no rest — and a mode HQPlayer does not let be read there
  stays marked, only a run that reads nothing of that mode going. The notice
  names no HQPlayer: its next run is one on the HQPlayer it is about, and a
  run on another leaves this one's mark as it is. The poller's rest keeps
  the rule — no SetMode under another controller's entry without a run.
  Lesson: a notice's promise holds on every path it names, or the path
  changes.
- **What the run handed, it knows by** (2026-10-14). A lost run's
  put-back knew the run's DSD source by the owner's newest DSD listen at
  the time of the put-back: a listen, a Last.fm import or a merge since,
  and the run's own entry read as another controller's — the run was left
  to the owner at the bottom of the volume range. The run's row now keeps
  the URI it handed HQPlayer (migration 038). And a run left to the owner
  because of a knob of theirs kept a volume still at the run's own level:
  that level is the run's, and goes back to theirs. Lesson: know your own
  by what you did, not by what is newest now.
- **A refused word keeps its place, and is said** (2026-10-14). A command
  refused at its first request once it held the command lock — HQPlayer
  found building, or silent behind the link's held Status — kept its
  number, where the link's own words said a busy refusal supersedes
  nothing. Decided: it keeps its number, or an older word would beat the
  person's newer one; the words now say so. Its route answers that it did
  not go, and the UI now says such a refusal for a Pause, a Stop and a
  Seek too — the Pause and the Stop had gone to the console, the Seek
  nowhere, and the music went on. Lesson: a word that did not go is the
  person's to know.
- **The older word yields** (2026-10-14). A tap numbered as it was asked but
  decided once it had the command lock — held by a mutation that began while
  it waited, or a play press once the mirror left step — was older than a
  Play or a Seek the person made meanwhile, taken on what played without it:
  that word superseded the tap's start, and the carry-out then sent nothing,
  or the press rebuilt for a start already dead and left HQPlayer stopped.
  The older tap now yields: the words made after it go as if it never came,
  and a press none of whose starts is live, holding no Pause or Stop,
  rebuilds nothing. Holding words from the ask, so a tap and the words after
  it combine, is left for the next slice. Lesson: a number taken early must
  not let a later decision overrule what was decided meanwhile.
- **A tap is decided where its start goes** (2026-10-14). A tap on
  HQPlayer checked whether a queue mutation held words and whether the
  playlist was a mirror, then computed its entry and waited for the command
  lock: a "play next" that began in between moved HQPlayer's entries under
  it, a removal that committed in between moved the slot, and a playlist
  that drifted in between named another track at the entry — the tap
  started the wrong track, and the route said ok. And while any mutation
  was in flight the jump route handed every output the row's index as the
  sheet sent it, for HQPlayer to find the track among what it was handed —
  but a renderer plays the slot it is given. The tap is now decided inside
  its own command sequence (held by a mutation begun meanwhile, moved with
  a slot that moved, a play press on a playlist that is no mirror), its
  attempt watched only from the start it sends, and only an output that
  holds words is handed the raw index. A Play that resumes a spot still
  finds its entry before the command lock — the same window, left open
  (2026-10-14). Lesson: a check and the act it guards belong to one
  critical section.
- **The position runs on the clock while Status stands still** (2026-10-23).
  Now Playing and the play tracker read Status's position. With the meter
  stream closed, a filter whose start takes seconds keeps it standing still
  for up to about the output delay from the take's start — a start window
  that held the meter before changes nothing once it closes — so Now
  Playing stopped and then jumped, and an entry that ended inside that
  stretch was recorded short of its end: a skip, no scrobble. Once the meter
  heard a take's start, the position handed on runs on the clock inside
  that stretch — to the output delay and two seconds past the start heard —
  while Status's stands still: held while paused, set by a Seek, and
  Status's takes over whenever it moves; a stand after the stretch is a
  stall, never a listen. A Seek counts for the take it was sent in — the
  person's once a tick read that take, a start's own at the entry it
  selected: the first cut ran the clock over the whole take, bounded only
  past the last time it was set, so a stall minutes in counted as
  listening, and a Seek made in one entry seeded the clock of the next one
  HQPlayer moved on to — on a gapless move still, until the person's Seek
  waited for a tick of the take — a false completed listen and scrobble.
  Left: on HQPlayer 5, which names no take, the same entry played again
  while Status still stands under 1 s keeps the old clock running through
  its build, and a Seek to the start inside a window begins a stretch
  anew; and a start's own Seek is not taken by a clock made on HQPlayer's
  opening tick (track 0) — it under-reads until Status's position moves,
  at most the output delay and 2 s past the start heard, never a listen.
  Keeping the meter open whenever HQPlayer plays was set aside: what it
  costs HQPlayer near the real-time limit is not measured. Lesson: a
  reading that stopped refreshing is not one that says "stopped" — tell
  them apart by what else is known (here the start the meter heard), and
  bound the guess by what is measured of the refresh.
- **A start under way spins the transport button** (2026-10-24). HQPlayer
  may answer a Play at once and build a heavy filter for seconds before any
  sound leaves, its control port answering meanwhile: no build of ours to
  say, the entry at 0:00, and a second press sent a second Play, which makes
  HQPlayer take the entry again and build it anew. The status now says
  `starting` from the play intent, or HQPlayer's own advance, until the
  attempt's start rule hears the entry or sees its position move, and ends
  with every other end of the attempt; the transport button spins meanwhile
  and takes no tap, as for a renderer's `loading` — no words: a label needs
  time to be read, the spin is the loader the app already shows for a track
  change. The backend guards the start as well: a Play, or a tap of the
  track starting, sends nothing and is taken as that start; Next, Previous,
  another track, a Pause and a Stop go as ever. The flag is worked out as
  each status is said, never stored on the tick: a silence says the last
  tick again (a build, HQPlayer not answering), and a flag kept with it
  would have spun through a DSP change that ended the start; the poller says
  the last status again when the answer changes after its pass, or an
  attempt closed on a read HQPlayer did not answer spun on until the five
  misses that say it disconnected. Its reviews found more. A stop is a build
  or an end by HQPlayer's take and by what it played as the start itself
  went out: a heavy filter on CUDA answered the Play from a stop and said
  stopped, `track_serial` unmoved, until its engine ran, while a stop after
  the take (refused, or from its own window) ends the start; a Next while
  HQPlayer played moves the serial at once and stops it between the two
  entries for the tail and the build, as its own advance does — but a new
  queue's own Stop before its Play leaves nothing to play out, so a stop
  after that Play is its end. A flag that knew only "stopped" either stopped
  spinning at once or spun through the end. A guard decided as the word is
  asked ran ahead of words still waiting their turn on the command lock — a
  Play swallowed while a Pause waited left HQPlayer paused, a Play that
  waited behind a tap sent the very second Play the guard exists for — so
  every word is decided as its turn comes, and a Play holds its number only
  once it goes: published at its turn regardless, it would drop the start
  owed and not yet sent that it was answered as. And a guard that named the
  start by its track alone took a tap from 0 for a resume at 1:30, while one
  aimed at an entry no status named swallowed a tap of a track that was not
  starting: the start is named by its queue slot and second, and only where
  the node knows it. Lessons: a state derived from something else is derived
  where it is said, not copied with the message that last carried it; a
  guard against a repeat compares what the word asks for with what is under
  way, named the same way, at the moment the word is carried out — and
  changes nothing until it decides to let the word go.
- **Open after the series' review** (2026-10-14), found in code the series
  did not change, left for the next slice: a removal of the very slot
  HQPlayer reads on a tail mirror is the queue's alone, and the canary then
  calls the node's own removal an external edit — the scenario runner's
  narrowed drift explanation reports it (decided: the removal stays the
  queue's alone, the track playing out, and the node remembers it until
  HQPlayer passes that entry, so the canary never calls it an external
  edit — the oracle excuses nothing; done 2026-10-23, in step too, where
  the removal had gone to HQPlayer: read in its own sequence, the entry
  HQPlayer plays or pauses is never removed; it keeps a place in the
  queue's order — behind the last of the slots that were before it still
  queued — which every edit, the canary, the repair, a play next and a
  radio count from, and its listen is its own: the first cut named it
  slot 0, which older code reads as no slot of the queue's, so a second
  edit put the queue's head behind it, a play next went to the end, a
  radio claimed step, and its seconds went to the listen before it;
  Previous from it starts the slot before its place as a press, since
  HQPlayer's own left the removed entry behind the one it landed on, and
  a play next HQPlayer moved past goes behind what plays on a tail mirror
  too. Left with it: a new order while it plays out is refused (the
  reorder route asks for a playing slot; the row snaps back); on HQPlayer
  5, which names no take, a radio's clear answered late — or a tick read
  just before it — loses it, reported as another controller's with a short
  skip written, and the radio plays after it only once Play is pressed;
  Previous pressed in HQPlayer's own window replays the removed track
  after the one it lands on, as another controller's, untracked; since
  the removal is let go with the tick that names what HQPlayer reads past
  it (2026-10-24), a Previous made before that tick (HQPlayer's opening
  tick, a pending edit) counts from the removal's place even
  when HQPlayer went further meanwhile (its own Next or window: track 1
  where 3 is right), and on HQPlayer 5 its own Previous back onto the
  removed entry in that window brings the play-out back as the node's
  own; a Previous whose reads straddle that tick can still send
  HQPlayer's own; a Next
  or a Previous held during a play next or a removal
  while it plays out counts from nothing and goes nowhere; a DSP change
  that leaves HQPlayer stopped meanwhile resumes nothing; the preview
  window anchors at the queue's first slot; and the end-of-queue archive
  does not run when the queue's last slot played out); with two
  HQPlayers, a seen
  restored-run report comes back once the other HQPlayer's newer report is
  cleared (the seen map keeps one onset per key); and a held Play that
  meets a build is recorded as an unreachable attempt with nothing sent
  (its attempt opens before the lock refuses it).
- **Open after the second look at the fixes** (2026-10-15), left for the
  next slice: a Pause, a Stop or a Seek HQPlayer refuses in its own words
  (an Error answer: the route says HTTP 200 with `ok: false`) is said to
  nobody — the UI says only what the route itself refused (said since
  2026-10-23: the shell's one reporter toasts the output's refusal in its
  own words for a Play, Pause, Stop, Next, Previous and Seek, and the
  Seek's route answers it as the others do; a refusal that was a play
  attempt's step names that attempt, and the tab says it in one toast with
  the attempt's diagnosis, which takes it over in place with its Why?
  whichever comes first; an output with no words of
  its own says why on its status, and a Next past the queue's end is no
  refusal — the first cut toasted those again, "It gave no reason"); and
  on a tail mirror a "play next", a removal and a new order still take an entry
  HQPlayer reads in a state the SDK does not name, or with a stop under way,
  for a reading (the entry read is never touched); when the output no longer
  offers a mode a run left unchecked, its mark and notice stand for good —
  the owner is to close them with a word ("leave it as it is"), the run then
  left to them (done 2026-10-23: a mark HQPlayer at rest did not let be
  judged offers "Leave it as it is" on its notice, toasted as the refusal
  comes; the mark, a return point and their notices go, the run's note says
  whose word it was, and what HQPlayer holds in that mode — a test point
  too — is the owner's by that word, no left notice raised; the return
  after a node restart was already the return point's, 2026-10-15); and a tap that
  yielded to the words made after it comes back
  with the person's second word. Held words count on from the yielded tap's
  start (a tap, a Play, then a Seek plays the tapped track), and a Seek or a
  Pause made while its play press prepares joins that press: a full
  hand-over to the tapped track, or HQPlayer stopped with Now Playing on it,
  a track it does not play. Done: a press none of whose starts is live lets
  go as it decides, so a word made after that goes on its own; and since
  2026-10-23 a start a newer word superseded takes no more words: a tap
  that waited its turn while a newer word was held — a Pause or a Stop too
  — or went on what plays yields to it, held as nothing, so it leads no
  word and leaves no spot; held words count from what played; and a press
  none of whose starts is live, holding no Pause or Stop, takes no word but
  a start of its own — a Pause, a Stop or a Seek made while it prepares
  goes on what plays, nothing rebuilt, Now Playing on what HQPlayer plays;
  a tap, Next, Previous or a Play from a stop is a start, handed over as a
  press does. Left: a Pause or a Stop that joins the tapped track's press
  while its start is still live, before the word the tap yields to takes
  hold — a command that takes no number between them, a race of
  milliseconds — still has the press stop HQPlayer at the tapped track
  after its hand-over. And two Nexts at a spot with a "play next" inside
  one status skip the inserted track: the spot a held Next moved was
  counted on the layout before the insert read HQPlayer, and is kept;
  counting such a step again from the spot the insert reads belongs, with
  a held step that finds no slot, to words held from the ask. Left too
  (2026-10-24): a Next or a Previous at a stopped spot made before a
  mutation began moves the spot with no number, so a tap that waited its
  turn behind the lock still plays, as it does with no mutation at all —
  whether such a step is numbered, the tap yielding to it, is the owner's
  call; after a held Stop, a step held at a spot is lost (a seamless edit)
  or, with a Seek between the Stop and the step, keeps that second on the
  track it steps to (a rebuild) — only the assistant sends a Stop; and the
  jump's answer for a tap that yielded to a Seek or a step that moved the
  spot carries no `starts`, where its contract says null — nothing reads
  it.
- **Open after the fixes' review** (2026-10-14), in code the fixes did not
  change: a "play next" on a tail mirror whose anchor HQPlayer moved past
  goes to the queue alone, before the entry HQPlayer reads, and never plays
  (whether the entry it reads should place it, as in step, is open) — and
  the words held meanwhile count from the last status, not from the entry it
  read: a held Previous starts the track two slots back, two held Nexts
  restart the track that plays (2026-10-15; with the words held from the
  ask); a held Next or Previous that finds no slot among what HQPlayer is
  handed moves nothing, even where the queue left has one (a removal of the
  last track HQPlayer refused); and the scenario runner's rest misreads one
  answer late past its scaled waits — a poller tick that misses re-loses the
  mirror and the reconverge hands HQPlayer the queue stopped before the rest
  presses (`test_a_build_left_armed_never_meets_the_rest_press` then fails
  on its last line), or the play gate's GetInfo late at the rest's press is
  reported as an I13 refusal with HQPlayer up.
- **Open after a further look at the fixes** (2026-10-15), left for the next
  slice: on a tail mirror HQPlayer moved back, in its own window, onto a
  slot of the queue's before the tail: the tail's read takes that slot, and
  an edit lands with the tail's offset — a removal takes off another track,
  a new order doubles one, a "play next" lays the foreign entry behind it —
  the mirror still a tail. Stopped there, nothing notices: the canary never
  judges a stopped tail mirror, and the wrong playlist stays, HQPlayer's own
  window playing it, until Sautium's next Play hands the queue over.
  Playing, the canary finds the tail broken at its next turn (about 30 s)
  and marks drift; nothing mends it but the next Play's hand-over, and an
  edit made inside that window lands wrong. The cure: each tail edit checks
  in its own sequence that the tail holds from the entry it read (a
  PlaylistGet, `_tail_holds`' comparison), which covers a read of slot 0
  too. And a run's end that marks the measured mode has it judged against
  the point the run noted last: a cancel between a point's knobs and its
  note leaves that note a point behind, and the check takes the test knob
  for the owner's change — the run closed as left to them, the test point
  kept as theirs. The cure is to note a point before sending it
  (write-ahead), a new mechanism. And a run whose HQPlayer's rows go while
  one of its points is being written ends "failed" on the points table's
  foreign key, not as forgotten: the point's insert (`_ledger`;
  `hqp_load.write` has the same shape) finds the run's row in its snapshot,
  and its key check then meets the deletion in flight. In the scene of
  `test_an_hqplayer_forgotten_mid_run_ends_it` on a run of PCM from SDM, the
  rows deleted as the run's second point starts: 5 of 80 runs, against 0 of
  20 in that test's own scene. The route refuses to forget an HQPlayer a run
  measures, so through it the rows go during a run only in the forget's own
  window — its check made before the run began, its deletion after: Forget
  and Run pressed together; the library CLI's `--forget-endpoint` deletes
  them with no such check. Both are open too. The rows go either way; what
  is lost is the last run's words. The cure: a violation of the run's or the
  endpoint's key read as forgotten. And a check cut on its very switch,
  HQPlayer never carrying it out, leaves the return point its round trip
  wrote before the SetMode: every tab is told HQPlayer stayed in the
  measured mode while it never left the mode it was in — for a tick at the
  poller's rest; at a run's start, until HQPlayer answers again. The cure:
  the point's onset written once HQPlayer is seen in the measured mode.
- **One error, not reproduced** (2026-10-15).
  `test_a_new_run_judges_an_unchecked_measured_mode_before_it_reads_the_owners`
  (tests/test_hqp_benchmark.py) ended once in an ERROR — in its setup or
  teardown, not its assertions — in one run of the whole file in a worktree,
  the scenario runner's seeds running beside it; the error's text was not
  kept. Since then it ran alone 100 times and 20 times beside seeds 30, 33
  and 47 in turn: 120 clean runs, and two runs of the whole file stayed
  clean. Open: should it come back, the whole output is the evidence, never
  the summary line.
- **Open after the checks on Windows** (2026-10-16). On HQPlayer Desktop
  6.2.4 a long filter set in mid-play, in PCM and in SDM, never stopped the
  transport — its build only fell silent — so the resume after such a
  change, with its Seek before the start, never ran: to check again should
  a newer HQPlayer stop after such a change. A track change in PCM answered
  once after 1.3–1.4 s, HQPlayer re-initialising its CUDA offload — slow
  in the first run, at once in a later one — so the link called about
  0.3 s of it a build: open whether a late answer to a track change is one.
  The assistant's `hqplayer_set_matrix_profile` only switches a profile on
  and has no way back to none, while HQPlayer has one: MatrixSetProfile with
  an empty name answers OK and turns the active profile off.
- **Stop-clear-add-select-play sequence** for `play_track`/`play_album`. Without
  explicit stop, HQPlayer occasionally started the wrong track from the
  existing queue.
- **What plays is the entry HQPlayer names, not its index (2026-10-04).**
  The poller mapped `<Status track>` onto the canonical queue and left an
  external edit to the 30-tick drift canary. A measurement run
  found the cost: a file played from HQPlayer's own window was tracked,
  now-played and scrobbled as the queued track at that index for up to half
  a minute, and once the canary flagged drift the open listen went on
  growing on the foreign file's positions (the tracker's stale-index rule)
  until a stop. Desktop 6.2.3 names the entry it reads in every Status
  (`<metadata uri>`, to an unauthenticated client too), so `_playing`
  checks it each tick without a round trip: the hand-over ledger first (the
  track Sautium handed that URI for — still right after the slot was
  re-bound to another copy), then the path and CUE start, the proxy's
  `/file/` registry, a preview's session track. The design weighed against
  it, a `PlaylistGet` on every track change, costs a round trip per change
  on a control port that stalls under DSP load and misses a replacement of
  the same length. Sautium's own mutations mirror before they commit:
  `CanonicalQueue.mutation()`, entered by every queue mutation of the
  manager, marks that stretch, and both the per-tick check and the canary
  give no verdict while it lasts (the canary could read a playlist halfway
  through a mirror as drift). External playback ends the open listen
  (`track_play_event(external=)`) — since 2026-11-09 unless another
  controller cut it there, held then as a pause (`taken`, ROON-COEX F6);
  only a stale index without that flag still carries it. The live test caught what the index had hidden: the
  first PLAYING tick after a Play from stopped says track 0 and length 0
  while it already names the entry, so the listen opened there froze a
  length of 0 and a fully heard track was saved as a 0 % skip (corrected by
  hand). That tick now gives no verdict, and a listen opened before the
  player knew the length takes the first one a tick brings
  (`_PlaySession.update`). A review the same day settled four more points:
  - The ledger alone misnames a CUE image handed whole for every slice, so a
    slot is the entry when the ledger or the path names it.
  - A token counts only at our own proxy address; another node's stream is
    foreign.
  - The status carries the item it found, and the manager reads the slot off
    it rather than looking the index up again after a commit.
  - The queue is read as one view (items, version, in-flight flag).
  Deferred: crediting an external play to the library
  track its file is (`_items_from_hqp_tracks` resolves files that way) —
  today it is nobody's listen.
- **Why didn't it play — traces in memory, scoped as content (2026-10-02).**
  Each play intent on the HQPlayer output is watched for ten seconds and
  judged (`playback/hqp_diagnostics.py`; the verdicts and HQPlayer's log in
  `docs/HQPLAYER_INTEGRATION.md` § "Diagnostics"). The last 20 live in the
  backend's memory and nowhere else: a trace is paths and track identities,
  which is what the owner listens to, so it is not a row to sync, back up or
  migrate, it is gone with a restart — the question it answers is about the
  last few minutes — and it never enters the content-free event reports. It
  leaves the process only through the local API, whole, or in a support
  bundle under the `playback` scope, which a warrant must name, with every
  path cut to its last two components. HQPlayer's own log follows the same
  rule and is read only on demand, never tailed. Positive evidence of play is
  weighed before any absence of it: a Next onto a track HQPlayer pre-buffered
  sends no GET, and with Roon in charge our file is never asked for — the
  media server's silence is a verdict only once nothing better explains it.
- **An answer is not an acceptance (2026-10-07).** HQPlayer answers a command
  it will not carry out: `<Volume result="Error" />` while Direct SDM holds
  PCM at −3 dB (Desktop 6.2.3, seen live), and every state change of an
  unauthenticated client while HQPlayer 6 has no internet access. Fifteen
  client commands counted any answer as done — the volume routes said `ok`,
  the assistant said "Volume increased.", a refused PlaylistRemove dropped
  the slot from the canonical queue while HQPlayer kept it. One rule now,
  the error ring's (`CommandOutcome.failed`, `HQPlayerClient._accepted`):
  only `OK` or a bare element is acceptance, and a refusal is told in
  HQPlayer's words. The queue stays mirror-first: a slot HQPlayer did not
  remove stays, a new order or a radio clear it did not take is not the
  queue's either, and a mirror step it did not take marks its playlist no
  mirror (drift) — never an entry twice; a playlist that is no mirror is not
  edited by index. The HQPlayer screen's volume steps within `VolumeRange`
  (never above 0 dB without one) and rests while it is fixed; the reason —
  HQPlayer's own refusal says only Error — stands under the row, as volume
  gets no toast.
- **DSP load is measured, not predicted (2026-10-02).** Whether a filter or a
  modulator keeps up depends on the HQPlayer host — CPU build, CUDA (filters
  can offload, modulators never do), memory, cooling — and no spec sheet
  predicts it, so the pickers badge what HQPlayer's own `process_speed` said
  on THIS HQPlayer (`playback/hqp_load.py`, `hqp_benchmark.py`; the rules in
  `docs/HQPLAYER_INTEGRATION.md` § "DSP load"). Passive first: every listen
  leaves samples, keyed by what HQPlayer reports it runs and the build it runs
  — names, never indices; a build change makes the old ones another key, so
  "stale" is derived, never stored. The benchmark only fills gaps: one mode,
  the points nothing covers — a sample of the key, or an earlier run's point
  that ASKED for it (a refused combination or an adaptive output rate never
  becomes a sample of what was asked; the ledger `hqp_benchmark_points` is
  what keeps them from coming back on every run) — and the owner's own setting
  first and last. Its settling rule waits out a running average that can be
  equal three times and still lag, and records an unsettled point marked
  rather than dropping it — the time a heavy filter takes to initialise is
  data too. The class boundaries come from where points dropped out on that
  host, not from the author's rule of thumb — so a dropout is the DSP falling
  behind and nothing else: a sign held for ticks once the readings run, at a
  speed under 1.5× (before them, under 1×), recorded only once HQPlayer
  answers again (a trial-mode Embedded stops its transport before it drops
  every connection); a stop at a healthy speed fails the point, which a later
  run measures again. One output buffer still filling at 2.5× once marked a
  whole host red. A source is measured at its own rate family only (and at the
  owner's rate): the first live run (2026-10-03) put a 44.1 kHz signal through
  sinc-MGa at 48k × 1024 on its probe row, HQPlayer stopped each one at Play
  ("Requested filter not possible with this rate combination"), and the run
  waited 60 s per point and gave up — a stop at Play is a refusal now,
  recorded in seconds. The second run that day failed on HQPlayer's silence:
  its control port answers nothing while it builds a setting (10–27 s for
  sinc-MGa at 512× and 1024×), the run gave up on an answer after 10 s,
  reconnected and sent Stop to set HQPlayer up again, and HQPlayer, once
  free, carried that Stop out on the setting it had just built — the
  silence was read as a lost connection. A point now waits the silence out
  however long the build takes (poly-sinc-long-lp at 44.1k × 256: 3 min
  13 s) and is measured — HQPlayer keeps a design it built, so a slow first
  build is a start time, not a setting the host cannot run (poly-sinc-mp
  built in 56 s, then started in a second and ran at 1.5×). The third run
  read that wrong twice: it took a silent build past three waits for an
  HQPlayer gone, and it held the silence to the Play when a stopped
  HQPlayer already plays the slot a SelectTrack gives it. Only a point that
  HQPlayer is still building 10 minutes after Play is `unstarted` — never
  asked again, once a setting that started earlier in the run starts again;
  a silent HQPlayer ends the run there. The grid is ladders since (Valerii's call, 2026-10-03): a
  setting's speed falls as the rate rises in every ladder measured, so each
  modulator starts at DSD256 and climbs while it keeps up, and goes lower
  only while DSD256 does not — the 1024× points it passes over were the
  slowest and the heaviest on the machine; the probe row (every modulator
  at the top rate first) is gone. Embedded on a Pi 5 (6.2.3, a DAP as the
  USB DAC, same day) taught three more: it answers all through a build —
  playing, position 0, speed 0, nothing out — so that is a build too, not a
  start that failed at 60 s; a run there needs what the host does run
  first, so a ladder steps down at once, and the filters wait while the
  owner's own setting does not keep up (they only measure the modulator
  then); and an HQPlayer that takes connections but answers nothing made
  the output's return wait out a 5 s timeout per queued track — the queue
  hand-over now stops at the first unanswered add. A fourth that evening:
  Embedded refreshes its `<Status/>` per output block, not every second —
  position, speed and fills frozen together for up to 7.6 s at 32× — and
  the run read each repeat as a frozen position: every setting near or
  above real time ended "no verdict within 90 s", and at 9–32× "its
  position froze — not the DSP". A tick counts only when HQPlayer refreshed
  the status since the last one. One owner of HQPlayer
  during a run:
  the output is lent (`PlaybackManager.hold`) the way an output switch
  detaches it, after a queue replace still adding and a play intent still
  attaching are through, and the detached backend refuses what was already on
  its way — so no tick reaches the tracker, no mirror fights the run, and the
  canonical queue, never replaced, mirrors back when the output returns. The
  run's own connection survives HQPlayer dropping it (a trial Embedded stops
  every 30 minutes) and lowers the volume again before anything plays, and a
  run cut short is put back the next time HQPlayer answers, while a mark of
  the run remains — the lowered volume, its signals, or the selection it set
  last, in the mode it measured too (read there only on an HQPlayer at
  rest). Mute is the bottom of `VolumeRange`, read back, because `VolumeMute`
  is a toggle no reply reports. Sharing over P2P is deferred to its own design, in this shape: the
  host class (CPU, GPU, CUDA, build) + the setting + the speed, never a track.

### MCP server

- **Spawned by the agent CLI, wherever it runs.** Claude Code and Codex
  spawn MCP servers as child processes, so the servers live beside the CLI:
  inside the backend container on a Docker node (both CLIs are baked into
  the image, the config is `/app/data/mcp-docker.json`, which the backend
  writes at every start), on the host under the launcher (`backend/mcp-windows.json`,
  regenerated at every start). Both name the same two servers from one
  builder (`desktop/config_manager.mcp_servers`). All heavy work is delegated
  to the backend via HTTP.
- **The SQL tool is in the tree** (`mcp/postgres_server.py`, since
  2026-11-02): before it, the launcher ran `npx -y postgres-mcp-server` and the
  Docker node `npx -y @modelcontextprotocol/server-postgres` — npm resolved
  each by name at every agent spawn and ran whatever it found. The query is
  opened as a cursor (`OPEN … FOR EXECUTE`), which PostgreSQL does only for
  ONE statement that returns rows, inside `sautium_query` — a function of the
  schema (`046_sql_tool_query.sql`), not of the session, so the tool's login
  creates nothing — in a READ ONLY transaction under the statement timeout;
  at most 500 rows return, as JSON.
  The npm servers sent the caller's text over the simple-query protocol,
  where a second statement after the first ran too.
- **The assistant's own login** (since 2026-11-02). Both servers, and the
  API providers' `execute_query`, connect as `sautium_assistant`, a role
  that reads the catalogue (`desktop/db_init.ASSISTANT_READS`) and nothing
  else — never settings, keys, conversations, friends or the P2P ledgers —
  writes no table and creates nothing: no object in the schema, no
  temporary one (PUBLIC's TEMP is revoked in the node's database; the SQL
  tool's function is the schema's), no large object (their creation revoked
  from PUBLIC by the cluster's administrator). The one settings view it reads, `assistant_settings`, is
  a `security_barrier` view. Its sessions default to read-only with a 30 s
  statement cap, but those are defaults a session may change — and
  PostgreSQL lets a role set its own password and defaults — so the bounds
  are the privileges, the backend ends the login's sessions when the agents'
  turns are over (`claude_code_runner.library_turn`) and the migration
  runner at every start (`db_init.end_assistant_sessions`; the launcher's
  `sautium` is a member of the role for that), `execute_query` cancels its
  statement at a deadline of its own, and every start re-states the login.
  Its password is derived from the owner's, so both writers of an MCP file
  (the launcher, the Docker backend) and the backend's own query tool reach
  the same one without a store of their own. The cluster's
  administrator makes the login (the launcher's `create_database`, Docker's
  bootstrap superuser at start); the migration runner re-states the grants
  (`db_init.apply_migrations`, which a restore runs too), because a restore
  (`pg_restore --no-privileges`) and the LB loader's table swap drop them.
  Before it the Docker MCP file used the node's own role — on Docker the
  bootstrap superuser.
- **Lazy connections** (HQPlayer / DB / backend). Connect on first use,
  auto-reconnect on failure. A cold MCP startup is fast; only the first tool
  call pays the connection cost.
- **Dual fuzzy matching** (pg_trgm threshold 0.15 + ILIKE). Trigrams handle
  misspellings, ILIKE handles exact substrings. Single strategy left too many
  holes.

### The key's cost ×1000, and the account before its key (SEC-S5, 2026-11-26)

The key is Argon2id t=8000 over 128 MiB (SECURITY-PRE-RELEASE §9.13): a
thousand times the first release's, half its memory and twice its passes —
the same memory traffic a guess, room beside Nano on a 1 GB board. What it
took to make a key cost minutes without the node waiting for it:

- **The account is not its key.** `account.json` exists from the first
  second — the nickname, a sign-in hash (t=8 over 128 MiB: what a sign-in
  checks; the disk holds the key or the password anyway), and a random id the
  device token is derived from in the key's place (so the creating browser is
  signed in at once, and a node made anew still never admits the old one's
  browsers). The key follows, derived once by one worker
  (`desktop/identity_birth`) on every road; what speaks for the node (P2P,
  the notary, the email's code) waits for it and starts on its arrival.
- **Progress without a tick.** Argon2 says nothing until it ends: the worker
  says one estimate at its start, from a short derivation at the same memory
  (the same board measured 1.9× slower under a memory cap), and its end is the
  second event.
- **No reader derives.** The env road derived twice per process, inside the
  lifespan — 25–50 minutes of a node answering nothing at every start at the
  new cost; it is gone with the env road itself (one logic for every node:
  the master too is an anonymous node, a random key in its folder).
- **One derivation, NFKC first.** Three copies of the Argon2 call read the
  password as typed; a "й" composed or not was two keys. `derive_seed` is the
  one, `account_password` its one reading, the estimate's too.
- **No version kept.** A key with no account file was made before: nothing
  checks its password (the owner's word — only test nodes existed), and the
  node is made anew; the same nickname and password then make a new key.
- **The backup's key from the seed, the identity first.** A backup needs no
  password; a restore opens by a key the node holds — the identity comes back
  by its pair or by its identity file (the key with its certificate, its
  proof and the keys it retired; a passphrase at the key's cost, offered
  first and shown, never masked).

### Account & chat (P4)

See `P2P_NETWORK.md` — "Account System" and "Security Considerations" sections
for the full rationale (Argon2id, NaCl Box, mutual invites, Worker as CA,
TLS).

The short version of the hard-learned lessons:
- **Event-driven everywhere**, polling is banned in new code. DB polling for
  chat cost ~8s latency — unacceptable. SSE + direct HTTP push is the default.
- **Persistent DB connections in long-lived services**. `ChatService` opened
  a new connection per call and cost 2 seconds per message. Connection reuse
  is the default now.
- **Mutual invite exchange, enforced in code not docs**. The initial "design
  decided, impl pending" state was a real vulnerability — a leaked invite code
  granted friendship. Now both sides must add each other before the handshake
  completes.

### Desktop packaging (macOS)

- **The .app is a carrier, not a frozen launcher.** `desktop/build_macos.py`
  ships a private CPython (python-build-standalone, Tk included) plus a
  snapshot of the git-tracked tree; `bootstrap.py` installs both into
  `~/.local/share/Sautium` on first run and execs the launcher from there.
  PyInstaller was the obvious answer and the wrong one: the launcher's job is
  to PROVISION and RUN a Python — pip-installing torch, spawning uvicorn and
  the MCP server — and inside a frozen bundle `sys.executable` is the bundle,
  `get_project_root()` is `Contents/MacOS`, and there is no `backend/` to run.
  Installing into a writable copy also means the launcher keeps the dev-mode
  shape it was written for, so the bundle needed zero launcher changes.
- **Nothing may write inside the bundle.** A venv keeps its stdlib in the base
  prefix, so a venv built against the bundled runtime had the launcher, the
  backend and every child process importing — and bytecode-caching into — the
  signed app: 46 `.pyc` files after one run, and `spctl` then reports "a sealed
  resource is missing or invalid". The runtime is therefore copied out to the
  data root, and the stub execs `python3 -B`. Same reason an app in
  `/Applications` must be treated as read-only.
- **The payload is `git ls-files`, read from the working tree.** Tracking is
  the filter — everything a build must not ship (`backend/data/.api_secret`,
  the maintainer's `mcp-windows.json`, pgdata) is already gitignored — while
  the bytes come from disk so an uncommitted fix still reaches the DMG. A name
  sweep over the staged payload fails the build if that ever stops holding.
- **macOS has no tray to minimise into.** pystray's AppKit backend wants the
  main thread, which Tk owns, so on darwin the close button only hides the
  window and the Dock tile takes over the role: `::tk::mac::ReopenApplication`
  brings it back, and `::tk::mac::Quit` routes Cmd+Q into `_quit` so
  PostgreSQL and the backend are stopped rather than orphaned.
- **Homebrew stays the macOS dependency.** PostgreSQL 18 + pgvector, ffmpeg,
  flac and fpcalc arrive through it (`db_init`), so the bundle asks
  for brew once — command ready to paste — instead of carrying relocated
  dylibs it would then have to keep patched. deno left it on 2026-10-05:
  Homebrew carries Intel Macs at Tier 3 (no bottles), deno's formula then
  wants a full Xcode to compile, and a fresh Intel install never got it, so
  macOS takes Deno's release zip, as Windows always has.
- **The dependency install got an hour, not ten minutes.** The first backend
  start pulls ~1.3 GB of wheels; a 600 s cap is a guess about the builder's
  link speed, and when it expires the node has no backend at all.
- **The packaged tree is a clone, so updates are the launcher's own.** The
  bootstrap clones `main` into the data root instead of copying the bundle's
  snapshot (which stays as the offline fallback), because the update path it
  needs already exists and is exercised daily: pull, reinstall changed
  requirements, run new migrations, restart the backend. A clone is then left
  alone by every later DMG — a disk image must not roll a node back to whatever
  snapshot it happens to carry. The cost is deliberate and accepted: an install
  tracks `main` with no release branch between it and a work in progress.
- **An install that could not clone cannot pull, and does not pretend to.**
  The offline fallback (the bundle's snapshot, stamped `.sautium_build`) is
  not a checkout; there the update check returned "no updates" and the UI
  said "You're up to date!" — a guess worn as a fact. Worse, `is_git_repo()`
  asked `--is-inside-work-tree`, which also answers for the nearest repository
  ABOVE the directory, and the tree now lives under `$HOME` — which plenty of
  people keep in git for dotfiles. It compares `--show-toplevel` against our
  own root now, "Check for Updates" becomes "Refresh Registries" (the other,
  real half of that button), the window title carries the build id, and the
  startup check does not shell out to `git` at all — on a Mac without the
  command line tools, invoking it pops the Xcode installer. That copy is
  replaced by a newer package, or by a clone on a start that reaches GitHub.

### Desktop packaging (Windows, 2026-09-14)

- **Same carrier, Windows shape.** `desktop/build_windows.py` stages a
  python-build-standalone CPython (Tk 8.6; the `.pdb`s — half the archive —
  pruned), a MinGit and the git-tracked payload into `build/windows`, and Inno
  Setup wraps them (`desktop/installer/sautium.iss`) into
  `Sautium-<version>-Setup.exe`. `desktop/windows/bootstrap.py` mirrors the
  macOS one: clone `main` into `%LOCALAPPDATA%\Sautium\app`, fall back to the
  payload offline, pip-install `desktop/requirements.txt`, start
  `python -m desktop`. The PyInstaller build (`desktop/build.py`) and the
  `.iss` that wrapped a frozen exe are gone, and `get_project_root()` lost its
  `sys.frozen` branch with them. `desktop/build_common.py` holds what the two
  builds share (version, the CPython pin, payload staging, the secret sweep);
  `desktop/icon.py` the mark — one renderer for the .icns, the .ico, the tray
  and every launcher window.
- **Per-user, never elevated, runtime used in place.** The runtime under
  `%LOCALAPPDATA%\Programs\Sautium\runtime` takes pip's packages directly (the
  macOS copy-out exists only because a signed bundle must not be written
  into), so the install folder has to be the user's own:
  `PrivilegesRequired=lowest`, no per-machine override. An upgrade wipes and
  re-lays runtime, git and payload (`[InstallDelete]`); the deps marker lives
  inside the runtime so it goes too, and the bootstrap reinstalls. Unsigned +
  per-user also spares the user the UAC prompt for an unknown publisher —
  SmartScreen's "More info → Run anyway" on the download is the one warning
  left, and the README says so. Firewall rules stay the launcher's job (one
  elevation per rule, as before); the uninstaller offers to close them with
  one more, skipped when silent.
- **The clone is made in place.** `git init` + `fetch` + `checkout -B main
  origin/main` in the app dir, not `git clone` into it: on Windows the
  launcher downloads PostgreSQL, the backend's Python and the audio tools
  BESIDE the tree (`pgsql/`, `python312/`, `ffmpeg/`…), so the folder an
  offline first start left behind is never empty, and a clone that needs it
  empty would throw those gigabytes away. The bundled git runs with
  `GIT_CONFIG_NOSYSTEM=1`: MinGit's own system config switches on autocrlf and
  the credential manager and includes a Git for Windows installed beside it,
  and the checkout must look the same on every machine (measured: HTTPS to
  GitHub works without it — the CA bundle is found by the compiled path, not
  through the config).
- **Task Manager, the taskbar and Setup all need to know which process is
  Sautium.** `pythonw.exe` copied as `Sautium.exe` gives the process its name
  (CPython finds its DLL and stdlib beside the exe, whatever it is called —
  what every Electron app is to `electron.exe`), and rcedit then rewrites
  the copy's icon and version strings: a renamed stub still said
  `FileDescription: Python` where Windows shows that instead of the file
  name (Task Manager's Processes tab, the firewall dialog), and its
  `OriginalFilename: pythonw.exe` is the mismatch "renamed binary" EDR
  heuristics look for. Nothing here is signed either way — the
  python-build-standalone binaries carry no Authenticode signature, and a
  signature is over the image, not the name; a certificate would sign
  `Setup.exe` (the one file SmartScreen judges, as the only one downloaded)
  and this copy in the same step.
  `SetCurrentProcessExplicitAppUserModelID` plus the same `AppUserModelID` on
  the installer's shortcut make the pinned tile and the running window one
  taskbar button; a named mutex (`AppMutex`) is how Setup and Uninstall refuse
  to rewrite a runtime that is in use. The three constants live in
  `desktop/utils.py` and are repeated in the bootstrap and the `.iss`, which
  cannot import it.
- **CustomTkinter owns the window icon unless told otherwise.** Both CTk and
  CTkToplevel stamp their own icon 200 ms after creation (the Toplevel
  unconditionally), so an icon set once was overwritten on every dialog.
  `desktop/icon.brand_windows` points both classes' `iconbitmap` at the
  rendered .ico — one place, not an `after(250)` at every Toplevel site.
- **Node is the launcher's to install, on Windows too.** The old installer
  bundled a portable Node beside the frozen exe; there is no "beside the exe"
  any more, and Node is only needed when an agent is picked.
  `db_init.install_node` downloads the pinned LTS zip into `<root>/node` (the
  path `get_bundled_node_dir` already looked at), and the wizard's panel
  offers the same button on both platforms.
- **Dependency installs have exactly one owner per interpreter.** The updater
  used to `pip install -r backend/requirements.txt` into `sys.executable` with
  a 300 s cap after a pull — on Windows that is the launcher's interpreter,
  not the backend's, and anywhere a torch bump blew the cap. Removed: the
  backend start already installs its own file from a requirements hash
  (`_ensure_backend_deps`, 3600 s), and the bootstrap installs
  `desktop/requirements.txt` — which is why `_restart_self` now relaunches
  THROUGH the bootstrap (`SAUTIUM_BOOTSTRAP`) on both platforms instead of
  `python -m desktop` directly. On macOS it goes through LaunchServices
  (`open -n` on the bundle, since 2026-09-25): a bootstrap the launcher
  spawned itself was a bare python3 to macOS, with a Dock tile and an app
  name of its own while the Sautium tile vanished, and the first live
  relaunch read as "the launcher closed".
- **Testing beside the checkout.** The installed app and the launcher
  checkout share `%LOCALAPPDATA%\Sautium` (pgdata, config), like the two
  runtimes on macOS. `scripts/test-node.ps1 run` points LOCALAPPDATA and
  APPDATA at a sandbox with shifted ports and `reset` deletes it; the launcher
  cannot be told apart by path (every install runs the same `Sautium.exe`),
  so `reset` asks for it to be quit first.

### CLI agent sign-in without a console (2026-09-09)

- **The console was the only interactive thing about either login.** Both
  CLIs finish their OAuth without a terminal: `claude auth login` and
  `codex login` run on plain pipes (no pty, no ConPTY), print the link, open
  the browser themselves and exit 0 with the credentials stored where the
  chat turns already read them. `desktop/agent_login.py` drives that process
  for the wizard and the backend alike; `desktop/utils.launch_*_setup` and
  the `cmd /k` / `osascript` console launchers are gone.
- **Claude prints one URL and opens another.** The printed link carries
  `redirect_uri=platform.claude.com/oauth/code/callback` — a page that shows
  a code — while the browser gets the same request with a
  `localhost:<random>/callback` redirect. On the machine running the CLI a
  click on Authorize therefore completes the login; the printed link plus
  the code (written to the CLI's stdin) is the path for a browser elsewhere:
  a phone, the host of a Docker node. Measured by capturing `$BROWSER`.
- **Codex has a device-code flow.** `codex login --device-auth` prints
  `auth.openai.com/codex/device` and a one-time code the user types there;
  the CLI polls OpenAI itself. Inside a container that is the only flow
  that can finish (the browser cannot reach the container's localhost:1455),
  so the backend forces it there; on the launcher the browser flow is the
  default and the device flow is the "not at the computer" alternative.
- **`codex login` is a logout first.** It deletes the existing `auth.json`
  the moment it starts, before any authorization (measured on 0.149 and
  0.153, browser and device flows alike); `claude auth login` keeps the old
  credentials until the new ones land. A cancelled codex re-authorization
  therefore leaves the node signed out of ChatGPT (falling back to
  `OPENAI_API_KEY` when one is set), and the row under its Switch account
  (Sign in with ChatGPT, on a key) says so.
- **Docker signs in from the Web UI now.** Both CLIs are baked into the
  image, so `host_unsupported` shrank to "a container without the CLI"; the
  sign-in process runs as the agent user like every chat turn, which is what
  puts the credentials in the mounted HOME — the host user's `~/.claude` /
  `~/.codex` until 2026-11-16, the node's own `./data/claude` /
  `./data/codex` since (B-94) (since 2026-11-02 the backend itself runs as
  that user: the image's entrypoint, `node_user.py`, drops root before it
  starts).
- **Completion is an event, not a poll.** The driver's reader thread wakes
  the settings SSE stream on every parsed change and on exit — the wizard's
  2-second credential poll (5 minutes, then "click Refresh") and the Web
  UI's "detects the sign-in automatically" promise that depended on a state
  read are gone. A failed attempt keeps the CLI's last line
  (`agent.signin_failed`), a 15-minute deadline kills an abandoned one
  (`agent.signin_timeout`).
- **Rejected: writing the credentials ourselves.** `claude setup-token` +
  `CLAUDE_CODE_OAUTH_TOKEN` is documented for CI but yields a one-year token
  with no refresh that Sautium would have to keep; `.credentials.json` is
  undocumented (and a Keychain entry on macOS) and performing the OAuth flow
  with the CLI's client id ourselves is neither. The CLI-driven login is the
  supported surface and needs none of it.

### Updates are signed releases (2026-11-12)

- **A launcher takes a release, never a branch tip.** A release is a signed
  annotated tag `v<major>.<minor>.<patch>` on a commit of `main`
  (`docs/RELEASING.md`). Threat (1) of the security design: a push the
  maintainer did not intend — a leaked token, a phished login, a misled agent
  holding the push credential — used to reach every installed launcher at
  once. It now reaches none without the release key's signature.
- **Verified in the launcher's own Python** (`desktop/release_verify.py`,
  SSHSIG over the tag object with `cryptography`), not by `git verify-tag`:
  MinGit, the git the Windows installer carries, has no `ssh-keygen`.
  - Two key types: `ssh-ed25519`, and `sk-ssh-ed25519@openssh.com` (FIDO2).
  - For the FIDO2 type, PROTOCOL.u2f's signed data is checked: the
    application's hash, the flags, the counter, the message's hash. Both the
    user-presence and the user-verification flags are required, so a touch
    alone is refused. A real signature from the owner's security key is a
    fixture.
- **The installed tree's list decides** (`git show
  HEAD:desktop/release_signers`), never the fetched tree's. A release may
  rotate the list for the next one. A first install verifies against the
  installer's payload: the bootstraps install the payload's packages first,
  then run the payload's own updater on the runtime with `-B`
  (`python -m desktop.updater install-release`). The bootstraps stay
  stdlib-only, and nothing is written into a signed bundle.
  **Superseded 2026-11-14 by the chain walk** (below): the installed list
  decides the first step and the offer, not every release.
- **The chain walk (2026-11-14).** With the installed list alone, a
  rotation revoked nothing for a launcher below the rotating release: a thief
  of the dropped key signed a higher tag on top of the rotation, and every
  launcher still on the old list took it. Now `updater.walk_chain` goes up
  from HEAD (a first install: from the payload's stated version and its
  list), oldest version first, and verifies each release against the list of
  the newest release it descends from; the offer is the highest release so
  reached that the installed list verifies too, so a rotation takes two
  updates. `scripts/release.py` walks with the same function from its floor.
  - **A fork takes nothing above it.** The design's literal rule (a release
    off the newest one verified so far is refused) depends on the version
    order, and a thief picks the version: a tag one patch below the rotation,
    on the history before it, came first and made the owner's rotation the
    "fork". Two releases that verify on the same release and do not descend
    one from the other are therefore both left, and nothing above their
    common release is offered until one tag is gone — a denial of updates,
    which a push credential gives anyway, never a thief's release installed.
  - A release no list on the walk verifies is never fetched; one some list
    verifies is fetched before its history is read (a rotated-out key's tag
    costs a fetch at every check, its history downloaded again once git has
    pruned it).
  - **The installed release states its version** (review round 1's high): the
    first tag HEAD contains that the installed list verifies ended the read,
    so a stolen key's `v0.9.0` on the installed commit itself hid every
    release below it, the rotation included, and the thief's `v0.9.1` beside
    it was offered. Now a tag HEAD contains is the installed release only when
    its commit's `desktop/build_common.py` states its version (what
    `release.py` already required) and that version is not above the one
    HEAD's own tree states (round 2: a merged commit that once said 9.0.0
    let a stolen key's `v9.0.0` on it end the read); any other is held.
  - Launchers and `release.py` admit tag objects through one gate
    (`updater.admitted`: a tag object, at most 64 KiB; that it tags a commit
    is the verifier's) before the walk; a 70 KB signed tag was in the script's chain and refused by
    every launcher.
  - `release.py tag` refuses, before the signature, a key the last release's
    list or the release's own list does not hold (a rotation signed by the key
    it drops left every installer built from it unable to verify anything),
    and a forked chain; `tag --new-root` starts a new chain when every key is
    lost (confirmation typed, the floor moved, the public notice printed).
  - The installers' `SHA256SUMS.txt` is signed by the daily key under
    `sautium-file` (its line allows `git,sautium-file`; the recovery key's
    `git` alone; a tag counts only under `git`), and the person's one
    `ssh-keygen -Y verify` line is tested on Linux and Windows'
    `ssh-keygen.exe`.
- **A release is fetched only after its tag verifies** (review round 1 found
  that the first cut fetched every `v*` tag's whole history at once, and that
  one name the filesystem cannot store, or one that is not UTF-8, failed the
  fetch for every release beside it):
  - `ls-remote` lists origin's tags, and only names of the release form,
    matched as bytes, go further;
  - their tag objects are fetched into a probe repository inside the git dir
    (a partial clone, `--depth=1 --filter=tree:0`: the tag and its commit)
    and verified there;
  - only a verified release is fetched into the repository, with its history,
    forced, under `refs/sautium/releases/`. `refs/tags` is left to whoever
    works in the tree.

  A moved tag is judged as it now stands, and a pushed tag over a huge
  history costs a launcher a few hundred bytes. What a tag object names
  directly (a blob, a commit's own message) is still sent whole: once, kept
  in the probe. The 30-minute timeout lets a slow line finish it rather than
  fail every check. Every probe command names the probe by `--git-dir`, and
  a probe that is not a repository is made again (round 2: a folder holding
  only `HEAD` sent the probe's partial-clone settings and its shallow
  boundary into the launcher's own repository). Version parts have six
  digits at most, so every release name is one a filesystem stores.
- **Judged newest version first** (since 2026-11-14 only down to the installed
  release; above it the chain walk goes oldest first):
  - the walk stops at the first signed release HEAD contains (the installed
    one), so a version is never taken backwards and nothing below it is
    judged;
  - a newer signed release that does not descend from HEAD is a rewrite,
    refused and said;
  - the move goes to the verified commit by its id, re-surveyed at "Update
    Now", never to a ref name.
- **A reinstall moves, and only a newer installer does.** The bootstrap's
  worker also runs over a clone for a stale package marker, or for the
  relaunch after an update that changed `desktop/`. In round 2, running
  `install-release` there with the payload's list re-trusted a rotated-out
  key and took a signed rewrite without any reinstall.
  - Now a bundle reconciles a clone once (`<data root>/.payload_build`).
  - The payload's updater moves the clone only if the installer's stated
    version is above the clone's, and then only to a release above both.
  - The version is the one each tree states: no key is needed to read it, and
    at a release whose own list drops its signer nothing HEAD holds verifies.
  - The release a clone's own list no longer verifies is `held` ("up to
    date"), never a refusal, and is judged against one `rev-list` of HEAD
    (round 3: a `merge-base` per tag let a pusher's thousand tags cost a
    thousand git processes).
  - A reinstall that could not read origin exits 1 and is tried again at the
    next start; only "nothing newer" (exit 3) records the bundle (round 3:
    an offline reinstall was recorded as having found nothing, for good). A
    reinstall whose payload packages cannot be installed waits for the next
    start, and the clone launches meanwhile.
- **What went with the mirror:** `refs/sautium/mirrored`, the
  non-fast-forward move and the reflog expiry with its prune. Every rewrite
  is refused now, signed or not, and nothing is purged.
- **Unsigned history is the floor.** `v0.1.0` and `v0.1.1` were lightweight
  tags that `scripts/release-publish.sh` made GitHub create:
  - a GitHub release for a tag origin lacks creates that tag, lightweight, on
    `target_commitish`;
  - so the script now stops unless origin's tag is a signed release on the
    built commit;
  - nothing at or below 0.1.1 is ever a release (`updater.FLOOR`).
- **The transition.** Launchers on the previous code followed `origin/main`
  and reached this code that way; from then on they take signed tags only.
  The first signed release, `v0.2.0`, was tagged on 2026-11-15.

### The updater mirrored origin/main (2026-09-12 – 2026-11-12)

Superseded by signed releases (above). Kept for the rewrite lessons.

- **A node's checkout is a mirror, not a branch.** It never authors a
  commit, so "update" means "make my tree equal to origin/main": `git fetch`
  + `git reset --hard origin/main` (`desktop/updater.py`). The former
  `git pull` merged the remote into a local branch and died on the first
  rewritten history — `fatal: Need to specify how to reconcile divergent
  branches` (git ≥ 2.33 with no `pull.rebase`) — leaving the node with
  "Update failed" forever and a person running the reset by hand. Reproduced
  in a sandbox for both shapes of rewrite: `filter-repo` (early commits keep
  their SHA) and a single orphan "initial" commit. Purging files from history
  is now an ordinary update.
- **Only a tip origin handed us may be moved anywhere.** `refs/sautium/mirrored`
  records the tip the checkout last received (minted whenever HEAD is level
  with `origin/main` before a fetch — clones and hand pulls qualify — and
  after every reset). A fast-forward loses nothing and is always taken; any
  other move is taken only when HEAD equals that marker. The developer's tree
  runs the same launcher as a test stand, and its unpushed commits would
  otherwise be one click from a `reset --hard`. A tracked file edited by hand
  refuses the update before the fetch, as `git pull` did — in a working tree.
  The tree a carrier installed (`<data dir>/app`, `is_managed_install`) is
  nobody's work, and there the refusal stranded a node on "Update failed"
  until someone ran git by hand (2026-09-25: a hot-patch left from a test).
  Its edits are now written to `<data dir>/local-edits/<time>-<old HEAD>.patch`
  (`git apply` on the old commit restores them), the move goes ahead, the
  changelog names the patch, and the launcher relaunches — the edited code
  may still be loaded in it.
- **The purge reaches the node's disk last.** A move that was not a
  fast-forward ends with `reflog expire --expire=now --all` + `gc
  --prune=now`: without it the reflog keeps the old commits — and the blobs
  upstream just purged — for 90 days. It runs AFTER the tree diffs against
  the old commit (requirements, migrations, launcher code), which read that
  commit; the first draft compacted inside the reset and those diffs
  silently answered "nothing changed".
- **One update at a time — the button is the flow's state.** The first
  live rollout (2026-09-12, a macOS node 121 commits behind) produced
  "Update failed" for an update that had succeeded: stopping services took
  25 s (the P2P loop's 15 s join timeout, then the backend's 10 s graceful
  kill), the "Check for Updates" button had been re-enabled the moment the
  dialog opened, a second click opened a second dialog, and two `git pull`s
  ran at once — concurrent fetches each append to FETCH_HEAD, two merge
  heads are never a fast-forward, so one pull died with `Need to specify
  how to reconcile divergent branches` while the other fast-forwarded.
  `launcher.py` now has `_update_flow_busy/_update_flow_idle`: the button
  is taken from the start of a check until the flow ends (no update, Later,
  the dialog's close box, failure, services ready), the startup check's
  verdict is painted only while idle, the tray menu enters through
  `ui_call` (pystray fires on its own thread), and a check whose git call
  raises hands the button back instead of dying on "Checking...".
- **Order of a rewrite.** The mirror updater must be ON the nodes before the
  force-push — the old `git pull` is what runs otherwise. Ship it, confirm on
  the support desk that every live node's `node.started` report carries the
  commit, then rewrite. A node that skipped that window needs the manual
  reset. Moving the repository to another account is a second break on top:
  the remote URL sits in every clone's `.git/config`, in
  `desktop/macos/bootstrap.py`, `desktop/windows/bootstrap.py` and
  `desktop/updater.py` — that needs a bridge
  commit on the old remote that repoints `origin`, and the old repository
  left alive as a frozen redirect.

---

### Node backup and restore (2026-09-13)

Product A of `docs/design/BACKUP.md`: one encrypted `.sbk` per node — the
`pg_dump` of everything but the `mb_*` data plus the identity documents —
keyed by the account password through Argon2id in a salt domain of its own
(`sautium-backup:v1:<username>`, never the identity seed's). Since 2026-11-26
(SEC-S5, format v2) the key is an HKDF of the identity's seed instead: a
backup is made and restored with no password, by a node that holds the
identity (whoever holds the seed opens its backups — the disk that holds the
seed holds the database), and a v1 file is refused with its words. What
building it taught:

- **SecretBox has no associated data.** "Header authenticated as AAD" needs
  an AEAD; libsodium's XChaCha20-Poly1305 through `nacl.bindings` is in the
  stack already. Every chunk carries the header digest as AAD, so a header
  edit fails chunk 0 — and the KDF parameters are pinned, so a header cannot
  ask the reader for 16 GiB before the password is even tried.
- **A tar cannot stream an unknown-length member.** pg_dump's size is
  known when it exits; a tar header wants it first. Framed records inside
  the encrypted stream (`MEMBER_START / DATA / MEMBER_END / END`) write and
  read sequentially with no spool, and truncation is detected because `END`
  is authenticated plaintext.
- **Counts and dump from one snapshot.** `pg_export_snapshot()` in a
  `REPEATABLE READ` transaction + `pg_dump --snapshot=<id>`: the manifest's
  row counts match the restored tables exactly even while the node writes.
- **jammy's `postgresql-client` is PG 14** and refuses to dump an 18 server
  ("server version mismatch") — the image installs `postgresql-client-18`
  from PGDG and pins `PG_BIN`. The launcher passes its own `pgsql/bin`.
- **A non-superuser restore** (the launcher's `sautium`) needs the
  extensions pre-created by the admin role and `--no-comments`: `COMMENT ON
  EXTENSION` from the dump is owner-only and would abort
  `--exit-on-error`. `--no-owner --no-privileges` do the rest.
- **Stage, then swap.** Restore into `<db>__restore`, apply newer
  migrations there, terminate sessions, rename; a database with own data
  survives as `<db>__previous`. Nothing is dropped that was not confirmed.
- **The private seed never enters the file** — re-derived from username +
  password at restore and written only when it reproduces the recorded
  public key. The rotation archive's private keys are the accepted loss.
  (Since 2026-11-26 nothing is re-derived: the identity comes first — made
  anew, or brought by its identity file, which carries the retired keys too —
  and the backup opens by it.)
- **Launcher and CLI, not the Web UI (2026-09-14).** The first cut had a
  Backup card in Settings › Library with a job inside the backend. Removed
  the day after: a browser cannot receive the file and the password belongs
  where the file lands. The launcher button now runs the same
  `python -m backup create` the weekly task runs, so there is one
  implementation; the playback hold survived the move as a PostgreSQL
  session advisory lock the backend holds while playing and the job waits
  on — event-driven and self-releasing when the backend dies.
- **Share export = the sync payload in a file (2026-09-14).** Product B
  reuses the seed bundle's builders and the sync client's import gate; the
  only new thing is the container: gzip'd JSON lines with a signed trailer,
  because a single JSON document cannot carry a 1.7 GB "everything I own"
  export through memory. Two-pass import — verify the whole file, then
  apply — since a streamed import cannot take anything back. A record
  altered inside a re-signed file dies at the seal, exactly as designed.
  The first cut exported first-hand records only; Valerii: "what I know"
  is more than "what I analysed" — the file carries everything sealed the
  node holds, the seals keep authorship straight. Import offers "add new
  artists and albums" (phantoms, the default) or "enrich only what I have".
- **A launcher-spawned child must not spawn git (2026-09-14).** The
  first export from the Settings window hung forever: the CLI's manifest
  stamp called `updater.current_commit` → `subprocess.run(["git",
  "rev-parse", …], timeout=30)`, and on Windows git's own child kept the
  pipes open past the timeout, so `communicate()` waited on the reader
  threads for good (py-spy showed it). `current_commit` now reads
  `.git/HEAD` / refs / packed-refs itself — no process, no git needed.
  Same session, same lesson for the runner: the child's stderr rides the
  stdout pipe, because a second pipe nobody drains until the first closes
  is a 4 KB deadlock waiting for a chatty child.
- **Life-data merge = keyed union, and play stats are derived
  (2026-09-14).** Product C (`backend/life_merge.py`, `python -m backup
  merge`) unions one account's listens, sessions, friends, messages, chats,
  gear, allowlisted preferences and rotation records out of a backup made
  on another machine. The dump streams once through `pg_restore
  --data-only -t <life tables> -f -` (one pass over a non-seekable stream
  selects twenty tables in ~20 s for 3.3 GB) into a scratch schema inside
  the live database, so the union and its rollback are one transaction and
  nothing decrypted touches the disk. Two findings: sessions cannot be
  recomputed from history (no session column there) — they merge by uuid,
  closed ones with all tracks known; and the incrementally kept
  `local_play_stats` had drifted (567 of 2,205 tracks counted a skip's
  seconds as listening time), so the table is now derived from history by
  one shared statement (`backend/play_stats.py`) in the tracker and the
  merge alike, and a one-time `db_migrate` step (`play_stats_derived_v1`)
  re-derives what every node already holds — two histories merged in either
  order give one answer.
- **An identity member is a name the identity folder holds (2026-11-03).**
  The writer carried every file of the folder, and the restore and the
  merge took a member's name as a path once it had no `..` segment and no
  leading `/` — a check of POSIX names that Windows' path rules do not
  share. Now one rule (`node_backup.identity_member`) serves the writer and
  both readers on every platform: the folder's four files, and the four
  files of each retired identity's `previous/<rotated at>-<key prefix>/`,
  these exact strings. A reader leaves any other member unread (an older
  writer carried a stray file too) and writes nothing for it; both sinks
  check every name before they change anything (`identity_path`), and the
  merge takes a retired identity only under an archive's name.

### Notices: a toast is a signal, the row is the fact (2026-09-13)

The silent-events audit found background conditions that change what the
user sees with no word from the UI: a fresh node's slice fetch hit the
peer's per-IP window (60 requests/min, shared with the sync walk that had
just spent it), the batch was parked until the SIX-HOUR timer, and every
phantom artist stayed a bare card — "looks broken" for hours. Same shape
for a Last.fm cooldown (30 min doubling to 24 h) that reads as "Idle".

- **Three layers, not one.** A toast on the transition, a row on Sync & P2P
  lit by the guidance trail until visited, and the consequence explained
  where it shows (the bare card says the discography is on its way and
  why it waits). A toast that nobody saw costs nothing
  because the other two layers still hold the fact. (Since 2026-11-27 the
  rows hold the network's lines alone — "Each notice in its own domain".)
- **`pointer-events: none` for the passive toast.** A tap goes to what is
  beneath, so a toast never blocks a control and the second tap of a
  double-tap cannot be hijacked into "open Sync". The toast is narrower
  than the header so the corner buttons stay uncovered; only a toast with
  an action opts back in. Long-lived conditions never float: the
  reconnecting strip sat in flow and pushed the app down; since 2026-09-16
  it is fixed to the top of the viewport, the page starting beneath it.
- **Snapshots, not events.** The server publishes the whole active set on
  `/api/events` and the client diffs it; the connect-time copy paints state
  only. Conditions are DERIVED (cooldown ledger, the slice cycles' status
  rows), never stored as a list, so one ends the moment its source does.
  A condition's `since` is its ONSET, never its source's last write: the
  slice rows were stamped per run, so every wake of the cycle re-raised
  the same "looking for a node" toast — every few seconds while a Last.fm
  history import grew the MBID set. Since 2026-10-07 the row keeps the
  onset while artists stay unserved (`lb_slice_cycle.publish_status`, both
  families), and an unchanged row wakes nobody.
- **The honest number came from fixing the cause.** `Retry-After` on the
  peer surfaces' 429 and a one-minute wait-and-retry in the slice cycle
  turned "next attempt in six hours" into "about a minute"; the published
  `next_attempt_at` is the timed loop's real deadline. The copy names it
  only where a retry is all it takes (a rate limit, a node that did not
  answer): while no node holds the data, the timer says nothing about when
  it arrives, and "on schedule at 20:02" read as a promise (2026-10-07).
  Shipped since: the same 429 awareness in the pull (2026-09-13,
  `sync_client` re-asks after `Retry-After`), the remaining silent states
  as notices the same evening (`library.mount_missing`, `tools.missing`,
  `streaming.silent`), and the slice loop on dump-less Docker nodes
  (2026-09-24, `desktop/p2p/mb_slice_cycle.py`).

### Now Playing shows state only; a condition that lasts is a lasting toast (2026-11-14)

A box under the format badges on Now Playing had become the place a new
feature put its word: HQPlayer's build, a queue taken again, a renderer
being attached, the second Play resumes at, what another app did to the
output, a "Why didn't it play?" button. Each landed there for a good local
reason — it is beside the track it is about — and together they made a
pattern the next feature copied; the owner saw the messages only when that
sheet happened to be open, cut at a phone's edge. His rule (2026-11-11,
restated 2026-11-14): Now Playing shows the player alone — the track, its
badges, the bar, the controls — and what happened is a toast, wherever the
person is. The box went with its mechanism, and a test fails when Now
Playing's meta row gains an element or its status handler reads a key a
notice rides on.

What made the box attractive was that a line there *lasts*, where a toast
left after ten seconds. So the toast learned to last: `lasting` has no timer
and stays until its close or until the party that raised it says the
condition ended (`notices.resolve`); a phone shows one toast, so a lasting
one steps aside for news and returns. A toast that needs more than a
sentence has Why?; one that has a thing to do about it has one action after
it — two buttons at most, in that order. Lesson: when a rule keeps being
broken for a good reason, the reason names the missing primitive.

### A double-tap is one tap (2026-09-13)

The same audit listed twenty-odd handlers a double-tap could double:
queue `×` removed two tracks (index-based API plus an optimistic
re-render that put the next `×` under the finger), the chat trash
swapped in a Delete exactly where the trash was, album bars closed
before their request and brought Play back under the second tap, "+ New"
minted two chats, invite/send-code mailed twice, Enter bypassed disabled
buttons, dialogs stacked, back went two screens up, and settings toggles
either dropped or crossed their writes.

- **Make the second activation impossible, per flow.** One latch
  (`onceInFlight`) around the whole flow including its dialog; the unit
  is whatever the second tap would land on. Time-based "ignore taps for
  300 ms" was rejected: it hides the slow cases and breaks intentional
  repeats (volume nudges).
- **Order writes, drop stale reads.** `serialized(key)` chains writes so
  the last tap is the last write; `claimFresh(key)` lets only the newest
  refresh paint. Toggles read their own DOM, never the state captured at
  render (that is what silently dropped the second tap).
- **Geometry is part of the fix.** What appears under the finger after
  the first tap must be harmless: bars stay up (disabled) until settled,
  the inline confirm puts Cancel where the trigger was.
- **Idempotent creates on the server** where a duplicate is a real row:
  an empty chat is reused, radio start is single-flight, a fresh Last.fm
  flow is handed back, queue removal carries the slot's track identity
  and refuses (409) when the queue moved.
- The browser knows a double-click: `e.detail > 1` on open/close toggles.

### HTTP on the LAN (2026-09-17)

The Web UI served HTTPS with a self-signed certificate, and every phone met
the browser's interstitial first. Looking for a way around it ended in a
structural answer: a certificate a stock phone trusts **cannot** exist for
a LAN address. Public CAs may not issue for private addresses or `.local`
(CA/B Forum Baseline Requirements, since 2015 — such a cert would be a
skeleton key for every network on earth), a public name that resolves to
a private address is what DNS-rebinding protection blocks by default on
Fritz!Box, OpenWrt, pfSense/OPNsense and Unbound-with-Pi-hole setups
(Plex lives with exactly this and falls back to plain HTTP), a private CA
on the phone is a worse first run than the warning, and the phone has no
hosts file. The industry's answer for LAN appliances (Jellyfin, Navidrome,
Home Assistant, Volumio) is plain HTTP, with TLS only through a name the
user brings.

- **HTTPS was never a security requirement here.** It existed because
  `crypto.subtle`, which the request signer used for HMAC, is withheld
  from an http origin. The signer never needed the transport — the token
  never travels, only signatures with a 60 s life. `sha256.js` (plain-JS
  SHA-256 + HMAC, checked against hashlib) replaced the Web Crypto call
  and HTTPS became optional; then it went, because a self-signed listener
  adds a warning and no protection.
- **Credentials get their own envelope.** The exchanges that DO carry a
  secret — password or PIN in, the device token out, on login, pair,
  create-account, logout-all and change-identity — ride a NaCl box
  (tweetnacl in the browser, PyNaCl on the node) to a per-exchange X25519
  key that `GET /api/auth/handshake` mints and the credential request
  consumes: no replay, no key that outlives its exchange, and nothing a
  listener on the Wi-Fi can read. The handshake is signed by the node's
  identity key; the browser pins that identity on its first sign-in
  (`sautium.node_pubkey` in localStorage) and, when a different one
  answers later, the gate asks before going on — SSH's known_hosts as a
  dialog. What stays out of scope is an active attacker present at a
  browser's very first sign-in, exactly as with SSH. A pin is the node's
  key, 64 hex digits, or nothing (since 2026-11-05): an answer without an
  identity was taken as an empty pin, which checked nothing afterwards.
  Now it is refused at the password and pairing doors — a node with an
  account always signs — and met only when an account is being created,
  where a browser that knew another node asks first ("Set it up") and
  pins the new account's key. The dialog quotes nothing the answer says
  about itself.
- **What is accepted.** API and media traffic on the LAN is readable by a
  device on the same network; the threat model already drew the bar at
  "no random scanner", not "no targeted LAN attacker" (SECURITY.md).
  Secure-context APIs are gone on the http origin: `navigator.clipboard`
  got an `execCommand` fallback (`copyText`), `crypto.randomUUID` already
  had one, service workers were never available on the bypassed cert
  either. A microphone (`getUserMedia`), if one is ever needed, will need
  the TLS front below.
- **TLS is a deployment front with a real name**, never a `tls_gen` job:
  `tailscale serve` terminates with a real Let's Encrypt cert for the
  `.ts.net` name and proxies to the HTTP port (MagicDNS resolves it on
  the phone, no router in the chain — the one reliable path, and free);
  a reverse proxy does the same on a LAN. The name goes in
  `SAUTIUM_ALLOWED_HOSTS` for the Host guard. `tls_gen.py` shrank to the
  Docker peer-surface cert (pinned to the node key, static SAN), the
  launcher no longer mints a certificate, `~/.sautium/tls` of earlier
  installs is just a leftover.
- **The Host guard learns its addresses from the interfaces (2026-09-21).**
  Its own-address set is every IPv4 bound to the node's interfaces
  (`tls_gen.detect_own_ipv4s`, psutil), Tailscale's 100.64/10 included,
  and an IP literal it does not hold is re-checked against the interfaces
  once (a tunnel started after the backend, a new lease); names are never
  resolved. Before this the launcher node answered `Host: 100.x` with 421:
  own-interface detection went through the LAN-only predicate, and only
  `SAUTIUM_HOST_IPS` entries — which the launcher never sets — took the
  wider one, so "Tailscale works because its address is one of the node's
  own interfaces" held for a Docker node with the variable set and not for
  the launcher.
- **A request is judged on the scope uvicorn routes on (2026-11-03).**
  Whether a path needs a signature is decided on `scope["path"]`, the
  path the router routes; the signature covers the request-target as the
  client sent it (`serving.request_target`: the path's own bytes and the
  raw query); the Host guard takes a name or an IP literal with at most a
  port. All three used to read `request.url`, which Starlette builds again
  from the Host header — on some releases with a path other than the one
  routed. The peer surface's limiter and its diagnostics signature read
  the same scope. A percent-encoded path now verifies as the browser
  signs it: the old check compared the decoded form, which no signer
  produced. The peer surface refuses a path with a control character
  before any window: the router's match lets a trailing newline through
  (`$` in Python's re), and a window comparing the routed path whole
  counted such a spelling as another path. The peer routes are no longer
  mounted on the Web UI port, where they had none of the peer surface's
  bounds and nothing asked for them.
- **A signature is taken once (2026-11-03).** The node remembers each
  request signature it accepted while the window could still take it — until
  the wall clock is past the request's own time plus the window, and two
  windows on the monotonic clock at least: a step of either clock while it
  is remembered reopens nothing, a step back of the wall clock past its
  forgetting reopens it, as a restart does — and refuses it a second time
  (`X-Sautium-Auth-Error: replayed`). A signature is taken when its headers
  verify and given back when its client leaves before its body arrived: the
  request did not run, and a browser sends it again after a cut connection.
  One answered 413, 408 or 503 stays spent: that client signs its next try
  afresh. Every signer of the tree — the page, the launcher, both MCP
  servers — draws a nonce for each request (`X-Sautium-Nonce`, signed
  after the time), so the same press twice in a second is two requests. A
  signature without one is still taken, once: a page loaded before the
  change reaches the stale-tab reload only through its own signed status
  stream. The set is keyed on the signature itself and filled only once
  one verifies. The page signs a read again after `replayed` (the
  browser's own retry of a dropped connection); it never sends a change
  twice.
- **What a request may cost before it is judged (2026-11-03).** The port's
  door (`auth_hmac.HMACAuthMiddleware`, pure ASGI, the outermost) decides
  everything the headers decide before a byte of a body is read — the Host,
  the whitelist, the headers' shape and age, and the signature itself, over
  the body's digest every signer declares (`X-Sautium-Body-Sha256`, the
  digest the canonical string carries anyway) or the empty body's. Then the
  body is read whole (`serving.BodyBudget`): a signer's from a budget only a
  key holder reaches — 12 MiB, the largest the Web UI sends being a 10 MiB
  avatar, within 120 s, 48 MiB in flight — and every other body, a
  whitelisted route's or that of a page from before declared digests, from
  a small one (64 KiB, 20 s, 1 MiB in flight): bodies nobody signed, held
  open as long as their senders like, cannot fill the budget the owner's
  changes are read from (the small one and the sign-in doors it carries can
  be held; so could the doors' derivations before). A body that is not its
  declared one is a bad signature. A refusal the headers decided reads a
  body that fits the small cap first, dropping it as it comes and counting
  it in no budget, so the connection does not close over unread bytes —
  a reset can take the answer with it, and a woken tab must read
  `stale-ts` to sign again. A signature or a time of another shape
  than every signer writes is refused as such. The first cut read every
  body, up to 12 MiB, before it judged anything — a single shared budget
  anyone could hold.
  The Argon2id derivations are bounded in flight (`device_auth.DERIVE_QUEUE`,
  four, two running, the last place a signed caller's): past that the login
  is told 503, and the page says the node is busy; only a 401 is said as a
  wrong password or code, anything else as a sign-in that did not finish. A
  derivation whose caller went stays counted until its thread ends — a
  thread cannot be stopped — and a failure of it is logged. A password login
  on an anonymous account is refused before any derivation: its door is the
  PIN. A box the node could not open answers 400 marked `channel` (the
  handshake table keeps 64 and lets the oldest go), and the page seals it
  once more to a fresh handshake. The Host guard reads the interfaces at
  most once a second, whatever the literals.
- **Who the node is changes only with its password (2026-11-03).** A
  device token signs a browser in; it does not rotate the identity. On an
  account with a password, change-identity takes the current one in the
  same box and checks it under the rotation's lock, before anything else
  is derived — two rotations racing each need the password of the identity
  they change — the token is one value every paired browser shares, never
  expires, and travels in a page's storage, while the password is the
  identity's own key. An identity the environment configures is refused
  before any derivation. An account made on a Docker node says it has a
  password (`anonymous: false`), whatever its nickname looks like. An
  anonymous account has no password anyone has seen: its host vouches
  instead (since 2026-11-05) — the change carries the pairing code the page
  was opened with from the host, which the page keeps in memory for that
  load, and a wrong one costs one of the code's attempts. The code is the
  host's to read: `/api/auth/pin` answers only a request the server secret
  signed, never a browser's device token. A node whose host
  shows no pairing code (Docker) keeps a password: a change to none is
  refused, as creating an account without one always was.
- **A fresh node's account needs its setup code (2026-11-05).** While a
  node has no account, whoever reached its port first could create one
  and own the node — with no deadline, and `/api/auth/status` said so. Now
  a node with no account writes a one-time setup code at its start to its
  log (a warning, whatever the level) and to `setup_code.txt` in the
  identity folder (`./data/node_identity` under `docker-compose.yml`,
  `./backend/data/node_identity` under the wsl file — and the mac file's
  until 2026-11-09 —, readable by
  the node's user alone); create-account takes it out of whatever was
  pasted around it and
  carries in the box, checked under the creation's lock before anything
  is derived, and the code dies with the account; a 422 at these doors
  names the field, never what was in it. Not a loopback rule: in
  Docker every request comes from the bridge gateway. Starting over is
  stopping the node, emptying the identity folder and starting it again.
- **Wrong passwords shut the login door for a while (2026-11-05).** The
  password is the identity's only secret and the login had no count: past
  five wrong ones in a row the door stays shut for a second, then for a
  delay that doubles with each further wrong one, up to 15 min — a try
  meanwhile is answered 429 with the wait, before anything is derived, and
  the page says how long; past the free five a try is let in only when
  none is in flight, so tries at once do not pass together. The current
  password typed at an identity change passes a door of its own under the
  same rule — a signed browser's — which the login's crowd never shuts. Only a
  derivation that ran and did not match counts; one that failed answers
  "busy", never "wrong password". One count for the node (behind Docker every
  request has the bridge's address), so a crowd at the door delays a new
  sign-in, never a browser signed in already; a right password clears it,
  a restart opens it. The owner is told: the wrong passwords since the
  notice was last seen are a notice (`auth.login_failures`), a report gone
  once seen.
- **portmap maps the peer surface and nothing else (2026-11-03).** Its
  guard asked whether a port served the Web UI — by the inlined-secret
  marker of the 2026-08 page, later by the `sautium-webui` health type with
  `json` never imported — so a running Web UI ended the command with a
  traceback, while the media proxy, the DLNA event port and a port with
  nothing behind it yet were mapped. Now a TCP port is mapped only when it
  answers /health over TLS saying `sautium-peer` (start the node, then
  map), and a UDP mapping is never the LAN beacon's port.
- **A paired browser is the owner: changes are said and undone, not asked
  (2026-12-01, STEP-UP-PIN-1 §7, the owner's decision).** Since 2026-11-18
  (B-93) four changes that act outside the node and outlast "Sign out
  everywhere" — the AI key, an agent's sign-in, the account's email, an
  invite link with rights or widened — took the account's password, and on
  a node with no password the host's pairing code: a page opened from the
  host, or nothing. On the master (no password since 0.3.1) Claude's
  sign-in met a sheet that let nothing be typed. A four-digit PIN with a
  lockout was designed and declined: the friction blocks an inexperienced
  person, and the step-up guarded little the token does not open already.
  The pairing door is the boundary — a browser gets its token only by the
  host's code or the password — and the node cannot tell paired browsers
  apart (one token), so it can never give a guest less than the owner;
  WebAuthn, the one OS check a page could ask, needs a secure context the
  LAN Web UI never has. So the four ask for nothing more, and each is a
  report on every page until seen (`report_change`: what, when, how many,
  the address only where the node sees the real one), its action opening
  where it is undone; the page that made it names it (`act`) and, while the
  report holds its own changes alone, neither tells it again nor marks it
  seen (the report carries the name's SHA-256
  alone, so no page can pass its change off as another's). Accepted: a
  script running in the page, or whoever holds a paired browser, can make
  them — and can mark their report seen, as the owner's pages do; the time
  stays on the screen that holds the change. Still asked: a change of who the node is
  (`vouch_identity`) — on the master a key that is not the pin stops the
  node. Pairing now says what it gives, wherever a device is paired.

### Streaming is a demo channel (2026-09-17)

The core streaming provider (YouTube) streamed phantom albums without
limit, which makes the product a free substitute for a streaming service
— a legal exposure for its author. Decided: streaming from the core
channel is an acquaintance tool. A track streams from it in full at most
**once**; past that it plays as the catalog's own 30 s excerpt.

- **The ledger is a table, not a stats flag.** `demo_plays(track_id PK,
  provider, played_at)` — `local_play_stats` is re-derived wholesale from
  `listening_history` (`play_stats.py`), so nothing sticky can live
  there, and `listening_history` records no provider. Life data: in the
  backup, merged by earliest `played_at`, never synced (a node-local fact
  about this listener). No settings toggle: legal posture, not preference.
- **A listen is spent by position, not by the tracker's rule.** The
  status observer (`streaming/demo.py`, `manager.subscribe_status`)
  writes the row the tick playback passes 90 % — the tracker's
  `completed` (50 % or 4 min) is the scrobble rule and says nothing about
  having heard the track. A seek into the last tenth counts: the listener
  reached what they came for.
- **The ledger governs what is fetched, at both ends.** The resolve
  waterfall builds a spent track's chain from a provider order WITHOUT
  the demo channel — the cache key is that order, so spending the listen
  is a cache miss and the excerpt provider gives a real answer (a
  post-filter of a cached chain would have left a lazy link availability
  reports as streamable on a guess). The proxy asks `link_admissible`
  before every link it fetches, because a chain is a plan and the bytes
  are fetched later. When the spent listen ends, the demo channel's
  buffer is dropped (`MediaProxy.drop_audio`) and `_mint` adopts RAM
  audio only from a provider the new chain names — a replay refetches
  and cascades to the excerpt. What an output already buffered for
  itself (a browser blob, a renderer's cache) is beyond reach; documented,
  not chased.
- **An excerpt is not the recording, so it is nothing downstream.**
  `FetchedAudio.excerpt` + `seconds` ride through `preview_meta` into the
  queue item (`QueueItem.excerpt`, `duration_seconds` = the clip's length —
  DLNA's `res@duration` and track-end detection read it) and the status
  (`excerpt` → the `[30s]` badge). `PreviewEnricher.submit` refuses it
  before any decode or provenance row (every first-hand stream analysis
  signs and syncs now). The tracker opens no session for it: 25 s of a
  30 s clip would have read as `completed`, and a clip over 30 s would
  have opened the `ARTIST_ENGAGED` fan-out.
- **The queue item follows the buffer.** A stream's item is built once,
  when its buffer is first ready; a refetch (budget eviction, a spent
  buffer) can change the provider and the length. The proxy's
  `track_ready_hooks` now run BEFORE the entry is marked ready, and the
  first hook (`CanonicalQueue.refresh_proxy_items`) patches every slot on
  the token — so whoever wakes on `wait_ready` (DLNA, before it builds
  the DIDL) reads an item that is already true.
- **One catalog resolve for two providers.** The BYO lossless module and
  the core excerpt provider are the same recording on the same catalog, so
  its public-API resolve moved into core (`streaming/deezer_catalog.py`,
  `DeezerCatalogProvider`): one pacer, one album memo, one preview-URL
  memo per process; the closed module keeps only its config and the
  streamrip download. Providers naming one `cooldown_source` are demoted
  together under a cooldown and are one voice for the `streaming.silent`
  notice. `providers_preferred()` ranks `(excerpt, not lossless, id)` —
  the excerpt is always the last resort — and the excerpt provider is
  registered unconditionally, which is what makes a node without yt-dlp
  still preview.
- **A provider may step aside by its own word (2026-11-14, contract 2).**
  The ranking read only the static manifest, so a bring-your-own lossless
  provider whose account had lost its tier stayed first, and nothing said
  so: the resolve runs on the public catalog, which answers whatever the
  account is. `StreamProvider.stepped_aside()` (optional; a provider without
  it is always offered) is read by `providers_preferred()` and by the
  notices derivation — the state lives in the provider, core keeps no copy.
  Its notice is `streaming.aside.<provider id>`, never the shared upstream's
  health key: the catalog answering clears `streaming.silent.<key>`, and an
  account's state is not the catalog's. The provider calls `aside_changed()`
  and the host wakes the notices channel; "Check again" on the notice has it
  re-read (`POST /api/settings/streaming/providers/{id}/check`). No timer
  reads the state: a provider reads it on its own events.

### Stream providers are a registry, not an enum (2026-09-18)

`analysis_sources.origin` was `ENUM ('local', 'deezer', 'youtube')`: the
id of a closed bring-your-own module hardcoded in the public schema, and
the reason `create_stream_source` refused provenance for any provider it
did not know — a new plugin's analysis stayed unlinked and never signed.
The enum also conflated two things: WHAT was analysed (the node's own
file vs a stream — the only distinction any rule reads: the file CHECK,
the upsert's anti-downgrade, the sync's protected set, the signing gate)
and WHICH plugin fetched it, which only the overwrite rank read, in three
copies (`provenance.ORIGIN_RANK` and two SQL CASEs in `canon/`).

- **`provider_id` references `stream_providers`**, the persisted snapshot
  of every registered manifest (id, name, lossless, excerpt,
  demo_limited, version) that `streaming.service` upserts at every start
  — core writes it on the plugin's behalf, so the plugin contract stays
  v1 and a row outlives its plugin with the name and tier intact. NULL
  means the node's own file, or a row imported over P2P (the wire
  withholds file-vs-stream; `chk_asrc_imported_anonymous` keeps it so).
  Delta `017`: seeds the registry from the origins present, moves the
  column, drops the enum — one transaction, no seal or wire change
  (`origin` was in neither).
- **Rank the material, not the brand.** Overwrite precedence is
  `own file > lossless stream > lossy stream`, read from the row's
  `is_lossless` (the ACTUAL fetch tier — a lossless provider degrades
  to 320/128 where it has no lossless tier) — the same rule the sync
  applies to peers' sources, in ONE place (`MATERIAL_RANK_SQL` /
  `material_rank`). The one behavioural change: a lossy fetch from the
  lossless provider no longer outranks YouTube by name; both are lossy,
  the analysis loses nothing measurable at those rates, and the
  enricher never re-analyses an embedded track anyway. Provider trust
  ("catalog-resolved beats search-resolved") was considered and
  rejected: `same_recording` already gates both providers' audio
  before analysis, and a brand rank on top would be a second guard for
  the same risk.
- **Natural TEXT key, refused duplicates.** The manifest id is the
  provider's identity everywhere (provenance, `demo_plays`, cooldowns,
  notices) and never crosses the wire, so UUID v5 buys nothing and a
  serial is opaque. A key type cannot prevent two plugins declaring one
  id — `ProviderRegistry.register` now refuses the second (it was a
  silent last-wins by directory order). The UI reads provider names
  from the notice payload (`streaming.silent` carries `name`), not a
  literal map.

### Buy resolves through MusicBrainz (2026-09-17)

The phantom album's Buy button opened a Bandcamp search built from the
credits, which often landed on nothing. Measured before changing it:
Bandcamp's official API (bandcamp.com/developer) is Account / Sales /
Merch Orders for labels and fulfilment partners, OAuth by request, no
catalogue search; the site's own JSON search, the HTML search page and
the artist-subdomain album pages all answer a non-browser client with a
JS "Client Challenge" (HTTP 200 and 3 KB of HTML — for a real page and
a made-up one alike), so neither a lookup nor a URL existence check can
run from a backend, and working around a bot challenge is not something
a public product does. MusicBrainz has the exact pages as release-URL
relationships: ~800k Bandcamp urls of ~22M (Beatport ~270k, 7digital
~26k, HDtracks ~4.5k across three URL generations — MB's cleanup rules
and importer userscripts exist for Bandcamp, not for the hi-res shops).

- **Bandcamp only, by Valerii's call.** One store means one button
  state, no store ENUM, no allowlist order; the space an allowlist would
  have saved is under a percent of the dump either way — the saving
  that matters is filtering `url` at all (22M rows → 0.8M).
- **Filtered at COPY time, not after.** `mb_dump_load._ROW_FILTERS`
  admits a `url` row only for `*.bandcamp.com` (editorial
  `daily.bandcamp.com` excluded) and a link row only when its url
  survived. The core archive delivers `l_artist_url` and `l_release_url`
  BEFORE `url` (MB's `@CORE_TABLE_LIST` order), so those two members are
  spooled to disk and loaded once the surviving ids are known.
- **Tables added after a dump landed load alone.** `stats()` reports
  `missing_tables` (empty TABLES behind the in-DB completion marker —
  the marker, not the VERSION file, which a dev host shares with a
  dump-less launcher); `download_and_load` fetches the same version's
  archive and streams just those (`stream_load(tables=…)`), and the
  Settings block turns Update amber. A dump older than the mirror's
  newest takes the full path, which includes them.
- **Slice format v3** — the artist's url subtree in the blob, receipt
  context bumped, migration 016 empties both slice ledgers everywhere,
  serving gated on the full wire table set (P2P_NETWORK.md § E). A
  fetch row is what `_mb_source_covers` and the Buy resolver read as
  "facts complete and current", so `pending_slice_names` gained a last
  tier — every canonized artist without one — or an already-shelved
  artist would have stayed on its v2 facts for good (the macOS node
  after 016: 6 695 of 7 280 phantoms stuck on `unknown`).
- **Four button states** from one query in `routers/albums.py`
  (`_buy_link`): album page → artist page → disabled (`absent`: the
  local facts cover the record — a dump with the url tables, or a slice
  fetched after 016 — and name no page) → the old search fallback for
  `unknown` (a carried phantom whose artist's slice has not landed, a
  record newer than the dump). Deterministic pick — earliest-dated
  release, `/album/` over `/track/`, then url — so every node lands on
  the same page. The artist state links the shop's `/music` grid, not
  the root MB stores: a Bandcamp root redirects to the artist's
  featured release, which read as "Buy opened a different album" on the
  first live tap.

### Last.fm data is node-local (2026-09-19)

Last.fm's API terms do not allow redistributing what the API answers, and
until now Sautium did exactly that in four places: the five Last.fm-fetched
tables (`artist_bios`, `artist_tags`, `similar_artists`, `track_stats` —
gone since 2026-09-20, see the ListenBrainz section — and
`genre_descriptions`) were sealed and served over the P2P pull protocol,
counted into the holdings filter, written into every share export, and the
seed bundle shipped bios/tags/similars for the picks' artists as a public
GitHub release asset. All four stopped in one change; P2P_NETWORK.md §
"Last.fm data is node-local" has the protocol side.

- **Local-only, not source-filtered.** Every row in those tables IS
  Last.fm (36.8k bios, 285k tags, 73k similars, 36k stats, 2.3k genre
  descriptions on the master — all `source='lastfm'`), so a `source`
  filter in every pull SQL would have kept five categories alive for no
  data. The tables lose their seal columns, `fetched_at` and `imported`
  (migration 019, folded into 001) and join `album_descriptions` as the
  local-only layer; the seal grammar keeps the carry canon kinds only.
- **Imported copies go, first-hand rows stay.** The migration deletes
  rows that arrived over the network — those are the redistributed copies
  — and the node's own background enrichment re-fetches them by name,
  because its "no bio yet" precondition is true again. A cache of a
  public API is re-derivable in a day; the retention rule (a profile never
  deletes what the owner can see) guards the phantom layer, which no node
  can rebuild without the MB dump.
- **The share file and the seed bundle moved versions** (v2 and v3): a
  file or bundle that carried the layer is refused rather than half-read,
  and the seed's fresh-node path no longer needs a sealed bio per pick —
  the coverage gate lost those two fatal checks.
- **What did not change**: the `listeners` count as the local rarity proxy
  (announce tail, carry order, rare-key search), gender/vocalist
  classification from the node's own bios, scrobbling.

### Last.fm attribution in the UI (2026-09-20)

The companion to the node-local change above: that fixed what the node
**sends**, this fixes what it **shows**. Clause 2.7 of the Last.fm API terms
wants a credit AND a link from displayed catalog data back to the matching
Last.fm page; nothing in the UI credited Last.fm at all, and `trimLastFmTail`
was cutting Last.fm's own `Read more on Last.fm` tail out of every bio. The
Artist and Genre screens now end with `data from Last.fm`, linking to the
artist's `/music/…` page and the genre's `/tag/…` page.

- **Why not the literal phrase.** Clause 2.7 says to use one of the
  `powered by AudioScrobbler` buttons from `last.fm/resources`. That page is
  **404** — the asset the clause points at no longer exists, so the clause
  cannot be performed literally and what survives is its substance, which
  clause 4.2.2 states plainly: credit **Last.fm**. The archaic phrase never
  contains those words, so a reader learns nothing from it; naming Last.fm
  and linking to it performs the real obligation better, and adds credit
  rather than removing it. What would cross the line is the opposite
  direction — implying endorsement ("in partnership with"), dropping the
  link, or hiding the credit behind a tap.
- **The URLs were already in the database.** `artist_bios.url` (36 793 rows)
  and `genre_descriptions.url` (2 322 — every genre entity) are pylast's
  `get_url()` output, populated at enrichment time and selected by nothing
  until now. Lower-cased and double-encoded (`ac%252fdc`), which looks broken
  and resolves fine. No new API call, no schema change, no URL builder of our
  own — the credit links to what the node actually stored.
- **`lastfm_url` survives the namesake nulling.** The bio is nulled off a
  non-dominant namesake because it is the merged "more than one artist named
  X" blob; the URL is name-keyed, so it is the right page for every namesake.
  On the lean namesake page the credit is the second provenance line under
  the existing `metadata from MusicBrainz` end-cap, sharing its divider.
- **Credit what was stored, not what might exist.** No artist has Last.fm
  tags or similar-artist edges without a bio row, so every page showing
  Last.fm prose, chips or similars carries the credit. On 2026-09-20, 46 of
  3 899 artists (1.2 %) had Last.fm `track_stats` but no bio yet — featured
  artists the engagement-gated bio step
  (`background_enrichment._step_missing_artists`) had not reached. They
  show no credit until it does, which is self-healing and beats a second,
  hand-rolled URL source.
  (Since 2026-09-20 the numbers on those pages are ListenBrainz's, and the
  credit line names both sources — see the next section.)
- **The connected account links to its Last.fm page.** Clause 2.7 names the
  `/user/<name>` link specifically, so Profile › Account › Last.fm renders
  the username as a link to it.
- **Scope is otherwise Artist and Genre.** Deliberately uncredited: album
  genre chips that fall back to the artist's Last.fm tags, Discovery's
  bio-search scope, the 226 covers from `album.getInfo`, and assistant
  answers. No global footer credit.

### ListenBrainz replaces Last.fm track stats (2026-09-20)

Per-track listening statistics used to be one Last.fm `track.getInfo` call
per owned track (36k rows on the master), node-local by licence since 019.
They now come from ListenBrainz — CC0, so the layer travels — as a second
dump family built like the MusicBrainz one: an opt-in local dump on "dump
nodes", per-artist signed slices for everyone else. Migration 020 drops
`track_stats` and the Last.fm negative-cache rows behind it; the album
"Popularity" sort and the Popular tracks blocks read `track_mbids ⋈
lb_recording` (a track sums its recordings — 4 583 tracks bind to more
than one). The artist-level rarity proxy (`artist_bios.listeners`) is
untouched: Valerii's call, track level only.

- **What ListenBrainz actually publishes.** No public dump carries its
  `popularity` tables; the popularity API sums LB listens with MLHD+
  (non-commercial-only) and cannot seed a redistributed layer. The
  statistics dump (`listenbrainz-statistics-dump-<ts>.tar.zst`, ~22 GB,
  1st and 15th) holds one JSONL document per LB user per stat — the user's
  TOP 1000 recordings / artists. `lb_dump_load` streams the archive once
  (`zstandard` + `tarfile`), COPYs the items of `artists_all_time.jsonl`
  and `recordings_all_time.jsonl` into UNLOGGED staging, `GROUP BY`s them
  (SUM of listens, COUNT of users, `min(artist_mbids)` — a hash aggregate,
  never a Python dict) into `lb_recording_new` / `lb_artist_new`, indexes
  them and SWAPS them in: readers never block for the minutes the
  aggregation takes. Reading stops at the end of the recordings member —
  the tool writes artists first, recordings second, then releases and
  activity, which are never decompressed. The counts are LOWER BOUNDS by
  construction and every consumer treats them as a rank.
- **One completion marker**, `user_settings['listenbrainz.db_version']` —
  the only value signed into a slice and the only "loaded here" truth. The
  MB loader's VERSION-file + DB-key pair is what let its signed version
  and its serve gate disagree; the LB archive name carries the version for
  download resume instead. The `.sha256` is verified before anything reads
  the archive and fails closed (the MB archive took the same shape on
  2026-10-20 — see "A dump archive resumes only into its own version").
- **Versioned from the start.** The MB slice family has no staleness: a
  ledger row is never re-asked, a dump node keeps re-serving blobs cached
  from an older dump. Here `dump_version` rides in every ledger and data
  row, a request carries `min_version` (the newest version any reachable
  source advertised in `/health`: `lb_dump`, `lb_slices_version`), a cached
  blob older than that is `missing`, a dump node never serves a cache older
  than its own dump, imports move a row forward only (one recording is
  credited to two artists and arrives from two slices in any order), and
  `pending_slice_mbids` re-asks every row older than the newest — a signed
  zero-match included.
- **Owned + engaged in bulk, phantoms on demand.** The cycle asks for
  owned artists and completed-listen artists that have an MBID; a phantom
  artist is asked when its page is opened (`routers/artists.py` writes
  `lb_slice_requests` and NOTIFYs; the cycle serves that lane first; a
  `sautium_lb_done` NOTIFY reaches the tab as `{"t":"lb"}` on `/api/events`
  and the page patches its Popular tracks block in place). Popular tracks
  gained a phantom arm off `album_tracks.recording_mbid`, so a not-owned
  artist's hits render as phantom rows and stream like any other.
- **One cycle for both runtimes.** `desktop/p2p/lb_slice_cycle.py` runs
  in the launcher's P2PManager and in the Docker backend (the walk's
  `connect_peer` injected). The MB family got the same on 2026-09-24
  (`desktop/p2p/mb_slice_cycle.py`); until then a dump-less Docker node had
  no MB slice loop. `verified` and `missing`
  are two explicit sets: `mb_slice_client.py`'s `missing` expression has an
  `and`/`or` precedence hole that drops a name whose blob failed
  verification. Both families find their sources through one finder since
  2026-09-24 (`desktop/p2p/slice_sources.py`: every holder of the DHT
  capability key, the Worker directory and the master hint whenever no
  primary source is usable; the verified set kept between runs).
- **One dump-job runner** (`backend/dump_job.py`): the MB job's
  state/progress/budget/auto-update machinery generalised over a family,
  two instances, ONE worker thread — the wizard can tick both downloads
  and two bulk loads on one volume must never run at once (the second
  says "Queued…"). The Offline databases screen (`#more/databases`, its own
  section since 2026-09-21) renders both blocks from one
  `_dumpBlockHTML(family)`.
- **Automatic updates at night** (2026-11-30, DUMP-NIGHT-1, B-205). The
  check ran once, at the backend's start: a node up for weeks never updated
  (MetaBrainz publishes twice a week) and a restart by day loaded by day —
  hours of four cores and the disk beside the music. Now one window for
  both families, a start hour and a length in the person's zone (the
  browser's, saved with the window: a Docker node's clock is UTC and nothing
  on the node knew the person's zone), and a thread that sleeps to the
  window's start; a job it queues begins only before the window's end. The
  load waits for the music at its item boundaries, under its load lock past
  the first COPY: releasing it between tables would show readers a dump half
  one version and half the next, and they back off from it as for the whole
  load — so everything that needs no lock (both MB archives' downloads and
  checksums) is done before the lock is taken.
- **The Worker deploys first.** `DIRECTORY_CAPS` gains `lbdump` /
  `lbslices`, and the registration cap `capabilities.length > 4` becomes
  `> DIRECTORY_CAPS.size` — a node advertising six caps against the old
  Worker would lose its WHOLE registration, sync included.
- **Coverage trade, measured.** 84 % of owned tracks carry a recording
  MBID (31 365 of 37 115), and after the first master load **41 % (15 223)
  have a ListenBrainz count** — the rest of the MBID-bound tracks never
  reached any LB user's top 1000 and fall to the local-plays tier (Last.fm
  answered for 98 %; it counted every scrobble). 2 812 of 4 120 owned
  artists have an `lb_artist` row.
- **First master run (2026-09-20, dump 20260915-000002).** Download 21.8 GB
  in 17 min (~24 MB/s), checksum 3 min, stage + aggregate + swap 437 s:
  84 850 users, 29.6 M artist items (of 37.3 M — the rest unmapped) and
  39.1 M recording items (of 46.2 M) into 5.0 GB of staging, aggregated to
  4.9 M recordings + 0.67 M artists = 0.85 GB. Reading stopped at 22 % of
  the archive. Constants calibrated from it: ARCHIVE 22 + STAGING 6 +
  TABLES 2 + MARGIN 2 GB. A Vangelis slice builds in 0.3 s (635 recordings,
  16.8 KB gzipped).
- **Measured**: 276 tests green in the container, the DB-gated ones
  building the schema from 001 → 020 on a scratch database and running the
  aggregation through the real `GROUP BY`; 020 rehearsed against a real
  `track_stats` (dropped, negative-cache rows deleted, idempotent, the
  `artist_mbids` statement trigger fires one wake).

### Missing albums follow the albums sort (2026-09-21)

The artist page's Missing-albums shelf (phantom albums off the discography)
was always newest-first while the owned shelf took the user's pick. One
sort map now orders both (`discography.ALBUM_SORT_EXPR`, imported by the
router — one source of truth), and the phantom query computes the same
metrics over the tracklist: listening time from streamed plays
(`album_tracks ⋈ listening_history` — play tracking is keyed on the track,
so a phantom listen counts like an owned one) and popularity from the
ListenBrainz counts of the tracklist's recordings
(`album_tracks.recording_mbid ⋈ lb_recording`). "Recently added" has no
meaning for an album that was never added — its row appears when the
discography is minted, which says nothing the user did — so the shelf falls
back to release year (`PHANTOM_SORT_FALLBACK`), and the payload says which
sort the shelf actually took (`new_albums_sort`) so the tiles carry the
right glyph and metric. The fetch-on-view refresh passes the current sort,
so a reshuffled shelf keeps the order. Measured on Vangelis's 29 phantom
albums: every sort answers in a few ms.

### Last.fm authorization is callback-driven (2026-09-22)

The launcher's first-run dialog and the Profile sheet used to open the
Last.fm page and then ask the user to press "Complete" / "Finish" once they
had allowed access — the desktop flow, in which the app learns that the
browser step is over by asking a human. On the first launcher run of a
fresh install the click came ten seconds after the tab opened and Last.fm
answered `Unauthorized Token`; the second try, a minute later, answered the
same, and the dialog's only advice was "try again in Settings". Two things
were wrong, one hidden behind the other.

- **The completion event exists — Last.fm sends it.** The auth page takes a
  `cb` parameter and, once access is granted, redirects the browser to it
  with the authorised token (the web flow in Last.fm's own docs). The node
  now names itself as the callback, `<origin>/lastfm/auth/callback/<nonce>`,
  the origin being the one the CLIENT reached the node at — which only the
  client knows (127.0.0.1 for the launcher, the LAN or tunnel address for a
  phone, the front's name behind TLS) and which the Host guard vets. The
  callback exchanges the token, persists the session and wakes
  `/lastfm/auth/stream`; the dialog and the sheet read `/status` and close
  themselves. Nobody guesses. The route is unsigned by necessity (a redirect
  cannot carry HMAC headers) and admitted on the nonce: 128 bits, minted
  only for a signed caller, good for one connection, gone with the flow;
  the page it renders names the user and nothing else
  (`backend/lastfm_auth.py`).
- **The page carries the key and `cb`, nothing else (2026-10-07).** The
  first cut kept a desktop token as a manual fallback: it opened pylast's
  auth URL (`auth.getToken`'s token in it) and appended `cb`. On a real
  account — a fresh launcher node, the wizard's Last.fm box — the browser
  never came back: the backend saw `/start`, `/stream` and `/status` and no
  callback, and the dialog sat over a connection Last.fm had already
  granted, offering "Finish manually" with nothing to say it was the
  button. A `token` makes the page Last.fm's desktop flow, whose browser
  step ends on Last.fm's own "return to your application" page; `cb`
  belongs to the web flow, where Last.fm mints the token at the grant and
  hands it to the callback. The page now opens the web flow, and without a
  token of the node's own there is nothing to finish by hand: "Finish
  manually", "Finish without the redirect" and `/lastfm/auth/complete` are
  gone.
- **With the redirect as the only way in, the flow owns its failures
  (2026-10-07, after review).** The manual button had been covering for
  them. A live flow is handed back only to the address that started it —
  the callback IS that address, and a phone handed the page the launcher
  opened would have been sent back to 127.0.0.1; another address gets a
  flow of its own, and the newest wins. The exchange runs under the
  failure policy of every Last.fm call (`LastFmService.auth_session`): a
  source that does not answer leaves the flow open, and reloading the page
  asks again with the same token, which Last.fm keeps good for an hour;
  Last.fm's verdict about the token, or a failure of our own, ends the flow
  — logged, recorded for `/status`, and every waiting client woken. The
  flow stays registered while it exchanges, so a doubled redirect is
  refused and a start meanwhile gets the same page. The 30-minute deadline
  is an event: it ends the flow with "The Last.fm page expired" instead of
  leaving the window to wait on a page that can no longer finish.
- **Scrobbling never saw the in-app session.** `playback/tracker.py` built
  its network from `LASTFM_SESSION_KEY` in the environment, once, at the
  first scrobble — the session the flow had been persisting to
  `user_settings` since 2026-05-20 reached `/config` and nothing else. The
  Docker node never noticed because its key came from `.env` via the old
  CLI script. The scrobbler now follows `settings`, which the DB overlay
  fills at startup and the flow updates at runtime, and rebuilds its network
  when the session changes. The CLI script is gone (the file name now holds
  the flow), and the launcher no longer copies the session key into
  `config.json` and `backend.env`: it records the username, the credential
  stays in the database.

Open (2026-10-18): with the Scrobbling switch off, a play still tells
Last.fm what is playing — `playback/tracker.py` sends
`update_now_playing` at every new play whenever a Last.fm session exists;
only the scrobble asks the switch.

### The install-time AI pick reaches the database (2026-09-22)

A launcher installed with Claude Code as the assistant showed the AI button
and answered in chat, while More › AI assistant › Provider said "Not
selected" and the AI-canon tier stayed off. Since 2026-05-21 the
`ai.provider` row in `user_settings` is the single source for the pick —
the Web UI writes it, the AI screen and the canon tier read it — but the
wizard's choice never reached it: it went into `config.json`, from there
into the generated `backend.env` as `DEFAULT_PROVIDER`, and only the chat
router still consulted that environment as a fallback. Two readers, two
answers.

The row is now seeded ONCE, at the first backend boot that finds none, from
the environment the node was installed with (`DEFAULT_PROVIDER` plus the
matching `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`; the wizard's "none" seeds
nothing) — through the same switch the Web UI's PUT uses, so the
per-provider buckets, the credential overlay and the canon catch-up behave
identically (`routers/settings.py` `seed_ai_provider_from_env`). After that
the environment is not read for the pick again: the chat router lost its
`DEFAULT_PROVIDER` step, so the launcher rewriting `backend.env` from
`config.json` at every start cannot undo a pick made in the Web UI. A node
installed before this fix gets its row at the next start. For Docker the
compose default (`claude_code`) is the declared pick, so a fresh container
shows Claude Code with its sign-in state instead of "Not selected".

### The best rip plays (2026-09-23)

An album owned twice — Ghosts I–IV as a CD rip and as a 24/96 one — played
the CD while its page named the 24/96 rip. The variant pill showed
`variants[0]` (sorted best first), but the default tracklist picked one file
per track by `is_analysis_source`, and that flag prefers the 16-bit rip on
purpose (`fix-analysis-source`: CD > other lossless > lossy). Picking the
24/96 row in the sheet did nothing: the page believed it was already
showing it. The same borrowed preference chose the file wherever a caller
named the music rather than a file — the assistant's play tools, search
tiles, chat blocks, similar/radio, the artist and genre Popular rows,
session replay, the life-data merge — and `/play-album` (the assistant's
`play_album`) deduplicated nothing, queueing both rips of every track.

One rule now answers "which file plays": `sql_queries.best_rip_order` —
lossless, then sample rate, then bit depth, lowest id. Every track→file and
album→files path ranks with it, and the album page lists its variants in
the same order; `is_analysis_source` keeps its one job, choosing what the
analysers read. The album page stopped guessing which variant it shows: the
server says it (`selected_variant_id` — the pinned variant, the single
variant a default drew entirely on, or null when the default mixed several),
and the header, the tracklist and that answer come from one pick
(`albums._PICKED_FILES`). A mixed default — 36 of the 61 multi-variant
albums on the master, mostly a disc per folder — reads "All variants · best
per track", with that row in the sheet to come back to.

Since 2026-09-27 one term sorts ahead of it (`sql_queries.owned_rank`): a
copy at the HQPlayer that is the active output first, local files next,
copies at other HQPlayers last — those play only as streams.

### The Last.fm history makes a new node's Home (2026-09-24)

A new node's Home had nothing to go on. Connecting Last.fm now imports the
owner's scrobbles, so Favourite artists, Listening history and the seeds of
Recommendations start from the owner's own listening.

- **Strings first, entities born canonical.** The first idea — mint an
  artist, album and track from each scrobble's names and canonicalize them
  later — broke on today's canon: every canon entry point selects artists that
  own files, the content match needs durations a scrobble does not have,
  tracks converge only on exact normalized titles, the discography reconcile
  deleted file-less tracks (listens with them), and migration 007 had just
  made phantoms "born canonical". So scrobbles wait as raw strings; the canon
  resolves the artist from the heard titles and albums (the owned canon's
  anchor, with heard albums in place of owned ones), mints its discography,
  and binds a scrobble to a recording through every track and recording name
  credited to the artist — only then is there a listen, on a canonical track,
  with a length. Measured before any write: 235 of 247 verified owned artists
  resolved, 0 wrong; with one title and no album, 216 right, 0 wrong.
- **"The same listen" is time, not identity.** Sautium scrobbles what it
  plays, so the history hands its own listens back — a second off, possibly
  renamed by Last.fm's autocorrect. A start within 10 s of a completed record
  is that listen (a scrobble needs 30 s of listening), and the native record
  wins, in the import and in the life merge alike; two native records keep
  the exact key, since two machines can play at once. It needed a prior fix:
  the tracker stamped starts with naive local time under a UTC session, so a
  launcher's history sat hours off the scrobbles (54 of 54 rows on the stand).
- **Last.fm knows no duration.** A scrobble only says the scrobble rule was
  met; the listen takes the track's length. NULL would have hidden imported
  listens from every time-weighted consumer (Favourite artists filter on
  listening time; Home seeds weigh by it and sort NULL first).
- **No timer.** Last.fm pushes nothing, so the walk runs on events: the
  connection, the Sync button, a restart mid-walk. The canon's consumer wakes
  on the events that can place a waiting scrobble — new scrobbles for a name,
  a slice or a dump for it, a mint of its artist, a scan.
- **One pace per process.** The import made Last.fm's lack of a shared
  throttle visible: every service object had its own pylast limiter. Its
  first live run also showed that a bio cost seven requests (five getInfo),
  now three.
- **What the master's own history showed** (80,267 scrobbles back to 2009):
  a page with one nameless scrobble ended the first walk after 25,063 (the
  end is now read from what Last.fm sent, not from what parsed), and the
  canon lock — also the dump lock — held for a whole batch read to the shelf
  step as a dump reload. After both fixes: 69,568 listens placed; 4,314
  scrobbles wait on artists MusicBrainz cannot place (mostly `&` credits it
  holds no entity for), 2,724 on tracks no minted album carries (singles,
  compilations, live).
- **A listened song needs no album.** On the launcher stand — the same
  account, 430 owned tracks instead of 37,138 — 14.5k scrobbles (18 %)
  still waited once the canon was done: on the master the owner's files had
  been carrying what the phantom layer never mints. `python -m
  canon.scrobbles --gap` split them: 6.3k titles naming no recording of the
  artist, then compilations 3.2k, bonus tracks 2.0k, albums never fully
  timed 1.1k, singles 0.8k, remixes 0.7k, live 0.2k. Titles are now
  compared by a folded key (lowered, unaccented, typography folded, a
  store's "(as originally performed by …)" or "-1956" dropped) — artist
  resolution went 235 → 239 of 247 right, none wrong — and a recording no
  album here carries gets its own canonical track (MB's name and length,
  primary to the resolved artist). Minting its album instead would have put
  4.2k singles and compilations on artist pages, the release types the
  discography keeps out on purpose. On the stand that places ~9.6k of the
  14.3k; what waits is a title MB does not know (4.2k), a recording MB never
  timed (0.4k), a guest spot.
- **MB slices for Docker too.** The resolver needs MB data for names a node
  has never seen, and only the launcher asked for slices; the cycle is now
  shared (`desktop/p2p/mb_slice_cycle.py`) with a tier for the names imported
  scrobbles wait on.
- **A favourite fades.** Fifteen years of imported scrobbles turned the
  all-time Favourite artists row into the owner of 2010. A listen now weighs
  its duration × exp(−age / 90 days) — the Recommendations' recency weight on
  a slower clock: their seeds follow the week (τ = 7 days), a favourite the
  season. Age runs from the newest listen, not from now: an exponential orders
  the same from any anchor, so the anchor only places the two-year window,
  and an account that went quiet keeps its last era instead of the seed
  picks. The rewrite also resolves ownership after the cut — the planner had
  hashed the ownership of every artist in the catalogue: 552 → 118 ms on the
  master.
- **Home is the Home the listener left.** Recommendations counted their
  60-day seed window, their decay and their "forgotten" threshold from now,
  so two months without a listen sent a node with history to the cold start
  — an imported account that went quiet never got past it. All three now
  run from the newest listen, like the favourites: nothing moves for an
  active listener (the master's shelf came out identical), and a returning
  one finds the shelf of their last day, the records heard just before the
  break still counted as heard.

### Credit keys the planner can price; statistics that survive a crash (2026-09-24)

Two faults under the Home rewrite, neither in its code.

- **Role goes second in the credit keys.** Readers probe a credit by its
  track or album and its role (`ta.track_id = … AND ta.role = 'primary'`,
  ~120 sites). With role last, behind artist_id, PostgreSQL 18 prices the
  probe as a skip scan over artist_id whenever the sampled distinct-artist
  estimate stays under the index's page count — 28,732 estimated against
  301,879 real on the master, and no ANALYZE raises it — so one probe cost
  55,720 instead of 8 and the planner read all 3.8M rows instead. Migration
  022 reorders both keys, `(track_id, role, artist_id)` and
  `(album_id, role, artist_id)` (album_artists was 2.6× growth from the same
  cliff); a probe by (track, artist) now skips over role's three values.
  New in my collection went 285 → 74 ms, an album page 19 → 5 ms, and
  Favourite artists 116 → 32 ms once its anchor went in as a value — from a
  subquery the planner guessed a third of all history and hashed the table.
- **A crash recovery took autovacuum's memory.** PostgreSQL discards its
  cumulative statistics after one, and autovacuum schedules from exactly
  those counters, so a large table waits for another 10-20 % of churn from
  zero. The master had three recoveries on 2026-09-23 (the WSL VM went away
  under the container); a day later 98 of 113 tables had no analysis on
  record and the four churned life tables were 8-23 % all-visible with
  ~1.15M dead rows between them. A launcher lost the same on every Windows
  shutdown: Windows ends a session by terminating its processes, and the
  stand's PostgreSQL came back in crash recovery the morning after a
  restart. Now the backend ANALYZEs, at start, every table with no analysis
  on record (`db_migrate.analyze_unrecorded` — PostgreSQL's remedy after a
  statistics reset, which also re-estimates the dead rows vacuum waits on;
  96 tables in 18 s on the master), and the launcher stops the database
  inside WM_ENDSESSION from a hidden window on its own thread
  (`utils.watch_session_end`; Tk surfaces only the query, which another app
  can still veto). One VACUUM brought the master back to 100 % visible.
- **The lesson** is in the diagnosis: "stale statistics" read well for the
  10× distinct-artist gap and was wrong — an ANALYZE inside a rolled-back
  transaction left it unchanged, because the gap is the sampling estimator's,
  and the planner cost with it. The lost counters did their damage on the
  vacuum side instead.

### Recommendations rebuilt on a listen; no JIT (2026-09-26)

Home's Recommendations took 1.1 s per visit on the master, and that was the
warm case.

- **JIT was most of it.** The work was 0.2 s; 0.86 s was LLVM compiling the
  query. The Last.fm history import (listening history 4k → 75k rows) had
  pushed the planner's cost estimate past the inline/optimize thresholds —
  the estimate follows the data, not the work. The discovery engine and the
  assistant's MCP server had each switched JIT off for themselves before, so
  `jit=off` now sits with the appliance's other server settings
  (docker-compose `command`, the launcher's `postgresql.conf` through
  `db_init`) and the per-site switches are gone. A Docker node takes it on
  `docker compose up -d postgres`, a launcher on its next PostgreSQL start.
- **The "played" check read the whole history.** Telling a candidate album
  never-played from forgotten mapped every played track to its albums —
  14.5k tracks after the import — to label ~800 candidates. It starts from
  the candidates' member tracks now (set joins, ~11k rows): 210 → 113 ms,
  and it no longer grows with the history.
- **Rebuilt when listening changes, read by the visit.** Every clock of the
  ranking runs from the newest listen, so only `listening_history` moves it.
  A statement trigger (migration 025) NOTIFYs `sautium_listens` on every
  write — the tracker, the scrobble canon, a Last.fm removal, a life merge
  from the CLI — and a backend thread rebuilds the ranking (one at a time,
  a burst folded, again on every reconnect); Home reads the stored album ids
  and renders their tiles live, 13 ms. Per visit, eight HNSW walks ran each
  time Home opened, and a background pass (the sync walk alone reads more of
  `tracks` and `album_tracks` than `shared_buffers` holds) evicted the
  vector index between visits: the first visit after one paid ~1 s of cold
  reads.
- **"It never rebuilds" was the ranking, not a cache.** There was none; the
  shelf changed with every completed listen. A day of one artist's records
  filled five of the eight seed slots, and 45 minutes of another record
  then moved 1 of the 20 tiles.
- **Index drift.** The master lacked `idx_album_variants_album_id`, which
  001 has declared since the canonical-tracks schema (its database is older
  than the unified 001): every album tile's artist, cover and first file
  scanned `album_variants`. Migration 024.

### Next is the server's to place (2026-09-29)

An owned album's "+ Queue → Next" landed at the end of the queue. The page
did what it had done since HQPlayer owned the playlist: append, read the
queue back, send the whole new order to `/reorder`. That endpoint has been
keyed on track UUIDs since 2026-07-23 (a streamed slot has no file id); the
single-track handler was moved to them, the album handler kept sending
media-file ids, the server refused the permutation and nobody read the
answer. The answer was never the client's to compute: three round trips,
and any change to the queue between them — a radio refill, another device —
took the block with it.

`POST /api/player/queue-tracks` takes `position` (`next` | `end`) like the
phantom, entity and session endpoints already did, and `manager.append`
places the block behind the playing slot in one step. A block that rolled in
track by track (a CUE image, an m4a set) extended its own run, each track
anchored on the one before it — before that only the first track went Next
and the rest to the end, on every endpoint that offered Next for owned
music. Since 2026-11-22 nothing rolls in ("A streamed track takes its place at the tap", below): every block,
owned or streamed, is committed whole at the tap. The Queue sheet's drag is
the one caller `/reorder` has left.

### A queued file that leaves the library (2026-09-30)

An album moved from one folder to another; the Rescan imported the new
path as a new `media_files` row and pruned the old one. The queue — one
slot of that album, restored at boot from `player.queue` — still named the
old row, and nothing told it otherwise. Now Playing asked for the file's
detail and got a 404 (no key, BPM or quality, though the analysis was
intact), the path no longer opened, and every Play from anywhere answered
500: a destructive play archives the old queue first, and `session_tracks`
refused the gone id on its foreign key. A restart would not have helped —
the persisted queue carried the same id.

A statement trigger on `media_files` DELETE NOTIFYs `sautium_files_removed`
whenever rows went (migration 032), so every deleter announces itself — the
prune, the CUE reconcile, a cascade, the CLI in another process — and the
playback manager's listener re-binds (`PlaybackManager.rebind_files`, one
SQL pass over the queue, `playback.queue.rebind_origins`): a slot whose row
is gone takes the best live copy of its track, the album it was queued from
first; with none left it becomes the track itself (`source` kind `track`,
resolved per output like a copy held elsewhere — streamed, or unplayable on
HQPlayer); a track that went with its file leaves the slot an inert foreign
entry. A slot whose way in (`play`) named a gone file is re-read. The
restore of a persisted queue runs the same pass, and so does every
(re)connect of the listener. The output converges through
`queue_changed("rebind")`: the engine, the browser and DLNA re-read their
tail; HQPlayer re-appends the entries past the playing slot, and — until
2026-11-24 — rebuilt around the position when a changed entry lay at or
before it (the protocol has no insert). Since 2026-11-24 it rebuilds
nothing while it plays or pauses an entry of the queue's: that entry keeps
its own end of the file, what lies before it is the past, and its playlist
is the queue's from behind that entry on (a tail mirror) — the rebuild cut
the track that sounded whenever the music folder went or came back, and
with every slot a stream to come it stopped the music and started nothing
(`HqpBackend._converge_mirror`, `_follow_behind`). The two writers of the queue's file id —
the session snapshot and the listen — write each reference as its foreign
key keeps it, which covers the moment between the delete's commit and the
re-bind. The missing length was the view's: a stopped HQPlayer Desktop
reports track 0 and length 0, so Now Playing shows the queue head
(`withQueueFallback`, player.js), which carried every field of it but the
length; it carries the length and the track id now.

Lesson: a queue that persists bindings to rows must hear when those rows
go. `source` "never changes" was right for an output switch and wrong for
the library under it.

### The peak meter rebuilds the source HQPlayer streams (2026-10-07)

The question was whether HQPlayer's meter port (4322) could drive a VU meter
that shows clipping, and by how many dB. The SDK says what the port sends,
not what it means, so passive captures on Desktop 6.2.3 were compared with
the FLAC being played (`docs/HQPLAYER_INTEGRATION.md`, § The meter stream).
HQPlayer's own levels are exact below 0 dB — after adaptive gain and volume,
before upsampling, and `peak` a true peak — but they are taken after its
limiter: at volume 0 dB a master with +2.5 dBTP read +0.00 while the limiter
count climbed. The answer to "by how much" was in the same frames: their
spectra are the source itself, untouched by gain, volume or limiter, and an
inverse FFT with an overlap-add gives it back to float32 precision. So the
node rebuilds the source, takes its true peak and adds the volume and the
track's adaptive gain from the status poller: the peak before the limiter,
which agrees with HQPlayer's own burst for burst wherever nothing is limited
(MAD 0.013 dB) and reads the over in dB where HQPlayer's stops at zero.
HQPlayer's limiter count (`<Status clips>`) starts again at every volume
step, which makes it the gain stager's other half: step down until it stays
still.

Decisions: a classic VU would hide exactly the over — 300 ms of integration
averages peaks away — so the needle is a peak needle on a VU face
(deflection proportional to amplitude spends a third of the arc on
−3…+3 dBTP). It is a gain tool, so it lives on the HQPlayer screen beside
the volume, in a sheet with its own ±1 dB, and not on Now Playing. HQPlayer
streams ~0.7 MB/s per 44.1 kHz of source and computes an FFT per frame for
every connected meter, so the socket exists only while a page shows the
sheet: the page's wish is bound to the `/api/events` stream it holds (a page
id per load, a reconnect takes the wish over, `hello` is the cue to re-state
it), never a lease that needs renewing. The socket's thread connects on
edges only; a port that refuses while the control port answers is reported
in place. A quiet socket is not a dead one (a stopped HQPlayer sends
nothing), so liveness is TCP keepalive, not a read deadline. While the
meter is open no DSP sample is written: a sample must describe the setting
alone.

Lesson: a meter's numbers are only as good as the point they are read at —
measure where a stream's levels sit against something known (here, the
file) before building on what they seem to say.

**The SDM arc follows the published table (2026-10-22).** The amber arc
marked −3…0 dBTP in every SDM play, the manual's general advice (§2.15).
The atlas measures each modulator near full scale per rate at HQPlayer's
volume 0 dB, and some at −3 dB too, so where its published table speaks
for the modulator and the rate playing the arc follows it: it stays, with
"−3 dB or lower recommended", where the modulator was not stable to full
scale at 0 dB and was at −3 dB, and goes where it was stable at 0 dB;
anywhere else it is the manual's, as before. The advice keeps the manual's
soft word and never gives a reason. Only the shipped file's dated SDM
release speaks — the node's own copy publishes nothing — read for an
HQPlayer of the major it was measured on, so another major's HQPlayer keeps
the manual's arc.

### HQPlayer settings are described, not ranked (2026-10-09)

`docs/HQPLAYER_KNOWLEDGE_BASE.md` had grown advice no source gave: quality
tiers read off the n/5 in HQPlayer's descriptions, per-genre filter picks,
per-DAC recipes, a "sweet spot" rate, and an algorithm that chose settings
from a DAC type and a CPU class. The n/5 is Signalyst's technical rating
relative to the other filters, not a listening score — a 4/5 filter can be
the one a listener prefers. So the file names what HQPlayer lists at runtime
(one build's names, 6.2.3 here — names belong to a build), the manual's
advice by version and section, and the author's dated posts, attributed.
Where neither speaks it says nothing, and it recommends nothing of Sautium's
own. HQPlayer's own line for each filter and modulator (the n/5, the focus
words, the ratio class, the generation) is Signalyst's text: it is read
live from the running HQPlayer (Sautium shows each filter's), and the file
quotes a few lines only, to show how one reads. The rule for anything
Sautium shows about filters and modulators: a label names its source, a list
keeps HQPlayer's own order, and "which is best" is answered with what
differs, never with a pick.

### An agent's sign-in is the CLI's verdict (2026-10-09)

- **A credentials file is not a sign-in.** When a token refresh fails the
  CLI keeps `.credentials.json` with its tokens blanked, so "the file parses"
  read as signed in. On 2026-10-09 the Docker node — recreated by the Windows
  docker CLI, which mounts `%USERPROFILE%\.claude` instead of the WSL home —
  showed Claude Code ready in Settings and hid Sign in, while gear research
  (Meze ARTA) was refused in two seconds, put back as an "infra pause" every
  15 minutes and logged as "unknown error": CLI 2.1.x exits 1 with the cause
  in the stdout JSON, and the runner read only stderr. On macOS the store is
  a Keychain item whose existence says nothing of its contents either.
- **Two voices of the CLI decide, one verdict per agent holds them.**
  `claude auth status --json` reads the CLI's own store wherever it lives
  (file or Keychain; the same JSON on Windows 2.1.278, macOS 2.1.281 and the
  image's 2.1.295, ~150 ms), and every call reports itself refused or
  authenticated (the runners → `claude_code.auth`, `codex_cli.auth` — one
  `AgentAuth` class, so the two cannot drift). Readers take the held
  verdict; only the first read, an explicit look (opening the AI screen, its
  Refresh — not its re-renders, which ran a CLI per canon batch) and a
  finished sign-in ask the CLI again. A look takes the store's word in both
  directions: a sign-in made in a terminal ends a refusal (the first cut let
  only a call or a backend-driven sign-in end it, and research parked for
  good behind a terminal re-login), dead tokens left in place read "logged
  in" until the next call refuses again. A look that a call or a sign-in
  overtook applies nothing — what it read is older (`_observed`).
- **Signed out is not unavailable.** A CLI agent is registered when it is
  installed: signed out, it answers with the sign-in instruction. The first
  cut registered on the verdict, so one refusal dropped a provider without
  an env flag and `chat._resolve_provider` fell through to another one — a
  pay-as-you-go key, without a word; and the async chat handlers spawned
  the status CLI on a first read.
- **Codex's status reads presence, so its turns decide.** `codex login
  status` (exit 0/1, its words on stderr) calls an auth.json of `{}` logged
  in (codex-cli 0.162): it catches a missing or garbled file, and a refused
  turn (`turn.failed` with a 401) catches a dead one. No auth.json with
  OPENAI_API_KEY at hand stays signed in — the runner mints the file. `codex
  login` deletes auth.json before it authorizes anything, so every exit of a
  sign-in the backend drove looks at the store again: a cancelled one reads
  as signed out at once.
- **A flip is an event, never a retry timer.** The research drain claims
  nothing while it waits for the sign-in and wakes on it; the notices
  channel, the guidance trail (woken with it) and the AI screen's streams
  wake on both directions. A lost sign-in is not billed to the API key
  instead — the key is used where the owner chose it: no CLI, or the
  Anthropic API as the node's agent (the image ships the CLI to every Docker
  node, and such a node waited forever for a subscription it never had;
  `waits_for_claude` is the one rule for the gate, a refused call and the
  notice). Nor is it an "infra pause": a usage limit, an overload, a dead
  connection reopen with time, a sign-in only with a human — and a failure
  that belongs to the model (max turns spent, a prompt too long) is neither:
  requeued, it came back first on every pass and held the queue, so it ends
  `failed` with its Retry. The pause reads only the CLI's own errors
  (`is_error`), never the model's prose. The human is told where it bites —
  `claude_code.signed_out` / `codex.signed_out` (only while the assistant
  runs on that agent, or research waits for Claude Code), the gear chips and
  sheet, the Sign in panel with the CLI's own words — and led to the fix by
  the `ai_signin` trail: More tab → AI assistant → the Sign in button (a
  dark mark on that amber button), done when the sign-in is back. Research
  runs on Claude Code whichever agent answers the chat, so the AI screen
  shows Claude's sign-in too while the queue waits for it. Measured live the
  same day: the sign-in from the Web UI woke the drain within 80 ms, and
  Meze ARTA was researched in 59 s.
- **"Reauthorize" became "Switch account", and a sign-in says how it
  ended.** Two successful re-authorizations (the Mac and Windows launchers)
  read as "nothing happened": the button sat in the signed-in state, looked
  like a request, and a sign-in from there changes nothing on screen — on the
  launcher the tab the CLI opens itself can even finish it before the link's
  page shows a code. With the state truthful a lost sign-in reads "Sign in",
  so what is left for the button is switching accounts (and, on a Codex key,
  moving onto the ChatGPT subscription — "Sign in with ChatGPT"); it is named
  for that. The row names the account the CLI reports (`claude auth status`
  email and plan — a switch shows), a sign-in the screen saw running ends in
  a toast — the account, or the CLI's words when it failed, and "the browser
  tab Sautium opened finished it — there is no code to paste" when no code
  went in — and a failed switch shows under a row that still reads "Signed
  in" (Claude keeps the old credential when a switch fails).

### The pickers say what HQPlayer says, and what was measured (2026-10-17)

The HQPlayer screen's filter and modulator pickers show each row's facts in
place of HQPlayer's raw line. Without an atlas file — none ships in the
tree yet — a row shows HQPlayer's own line, read: the ratio class as
HQPlayer writes it ("2^x up"), the focus words in HQPlayer's order, and the
rating as a neutral tag, "Signalyst 4/5", whose title says it is Signalyst's
technical rating relative to the other filters, not a listening score. With
an atlas file (`backend/hqp_atlas.py`: the shipped one, else the node's own
copy, which never leaves the node) a row adds what Sautium measured — the
phase, the impulse before and after its peak at −100 dB, a response that
moves with the impulse's position, HQPlayer's apodizing label and the
manual's mark each with its source, a twin's line — a name not measured
says "not measured on engine …", and ⓘ opens a card per name. The rules:
the node words every fact and the browser draws what it is given, a number
as the token the file wrote; the facts are those of HQPlayer's own major
engine version only, since a label does not undo a wrong number shown as
measured; nothing sorts by a measured value; the measuring host's speed is
never shown — the pickers' only CPU fact stays this host's headroom; a
link to a page waits for its release's date. The Modulator knob opens a
sheet like the filter picker's, by family (DSD5, ASDM5, DSD7, ASDM7, AMSDM,
AHM); a PCM dither keeps the plain picker. A DSD rate is named as the
atlas's pages name it — "DSD256", "DSD512 (48k)" — wherever the app words a
rate itself: the Rate row and its picker, the rate playing, the Benchmark's
results, a cut-short run's line and the notice of a run that stayed in
another mode; and wherever the node words one, through one namer
(`hqp_atlas.rate_name`): the benchmark's progress, a verdict's DSP line, the
assistant's lists of rates, which call rate 0 "Auto" as the Rate knob does,
and, since 2026-10-21, a modulator's rates on its card and its row
("DSD128 · from 44.1k" there before), as the tools name them.

A twin's line, since 2026-10-23, says in one short line where the two were
compared: "Same output as sinc-Mx (bit for bit, compared into 705.6k and
768k)" — the relation and the output rates the group's comparisons went
into, as the site's index words them ("into" alone would read as every
conversion into those rates), on every twin's row, in SDM mode too; the
group's say, the curation's whole sentence, stands on its card. A twin
compared sample by sample with no comparison in the file gets no line, and a
card names any group without a say by its members alone, a magnitude
group's too. Before, the line was the relation's word alone ("Same output as
sinc-Mx (bit for bit)"), as was the card's lead without a say, which said
more than any comparison the atlas made.

What HQPlayer did across the rate families a card says in the past and of
the one conversion the atlas tried, as the site's box does (since
2026-10-23; "plays" before, a rule from one try): "Across rate families, in
the one conversion the atlas tried: sinc-Lh: refused; sinc-long-h: played."
A member the file holds no word for reads "not tried", and the file may hold
words for some members only, as the export writes them.

Open (2026-10-18): a row of either sheet takes the second click of a
double-click on the knob that opened it as a pick — the sheet covers the
knob at once, so that click lands on whatever row is under it — as the
plain picker's rows did.

### A rate HQPlayer refuses is said as such (2026-10-18)

HQPlayer takes a Play and stops at once on a track whose rate the filter that
runs it, or in SDM mode its modulator, does not convert to the chosen output
rate. Such a stop read "HQPlayer could not play it"; since 2026-10-18 it is
the verdict `rate_refused`, judged at HQPlayer's first stop (since
2026-10-19 a claim without a hedge only: one where the adaptive output
rate is not known waits for the window, as HQPlayer may yet pick a rate
the filter reaches): the filter
HQPlayer ran, by the ratio class HQPlayer describes it with ("HQPlayer
describes … as 2^x: 768 kHz is no power-of-two multiple of 44.1 kHz"), or in
SDM mode first the modulator, at a rate the published atlas measured it
refused for that track's family — with HQPlayer's log line once its log is
read, or that line alone. The next step names a filter HQPlayer describes as
Any, the adaptive output rate in HQPlayer's own settings, or a rate of
HQPlayer's list the tracks reach; for a modulator, another modulator or
rate (since 2026-10-21 also, below, a filter described without "up", or the
track's own rate or a power-of-two multiple of it — a DSD track's, twice the
rate HQPlayer converted it to or more — and another filter or rate after a
1:1 refusal). The adaptive output rate is read in its three states, by the manual's
names — not checked, grayed, checked (`settings.xml`'s `adaptive_rate` and
`auto_family`); grayed took a lower rate the filter reaches, as the manual
says, so the rule says nothing there, as in checked (2026-10-18). The rule
and every word it says are `backend/hqp_rate_check.py`, one place; the
verdict reads it, and since the same day the HQPlayer screen too, before a
play: a line under the row it names, the node's own atlas copy speaking
there as on every screen of the node's; while a track of such a queue that
can play plays or is paused, a notice says it, its toast once per onset in
a tab — the onset new whenever the HQPlayer backend serves the notice for
a queue and setting other than the last it served it for, or first since
HQPlayer was attached (and since 2026-10-22 a "cannot play" while its onset
is a "may not play" one, once); since 2026-10-19
the tab remembers the onsets it has met, toasted or painted at connect, so
neither a gap in the notice nor (while sessionStorage keeps them) a reload
toasts one again — its Why? leading to that screen, from the toast and
(since 2026-10-21) from its row on Sync & P2P, whose text names the reason
too. A verdict reads the atlas only as
the site published it: the shipped file, and of it only an entry whose
release has a date — a trace and the log travel in a support warrant, and
neither the node's own copy nor a file put at the shipped path before its
release may. The verdict's log line says the cause's
kind alone. A new queue's start is one Play since the same
day: its first track used to be probed and skipped past when HQPlayer
stopped on it, which hid such a refusal behind the track that played. And
HQPlayer's own advance onto an entry of another rate is an attempt of its
own since then: HQPlayer stops on no entry first, its `track_serial` one
more, and decides only after its tail, so the attempt is judged at the first
stopped tick plus twice the output delay plus 11 s (the longest build
measured), or at once on HQPlayer's refusal line where its log is read here;
a start on the same take after that withdraws the verdict.

**HQPlayer's "up": measured 2026-10-19, the rule since 2026-10-21, "will
stop" only of a filter measured stopping since 2026-10-22.** The rule said
nothing of an output rate under the source's — "HQPlayer's own stop for
every class" was wrong. Measured on engine 6.2.4 (Desktop, PCM mode, each
filter in both slots, the adaptive output rate off): FFT, FIR and
poly-sinc-ext2 converted 88.2 → 44.1 kHz and 352.8 → 176.4 kHz; of the four
filters tried that HQPlayer describes "up", closed-form, sinc-medium and
poly-sinc-ext2-short played 1:1 and upward and were stopped in every
downward cell, a DSD64 track's included (converted to 176.4 kHz first) — ×½
the one downward ratio tried — and sinc-M converted downward and was never
stopped; FFT and FIR were refused at 1:1. The rule drawn from it speaks on
an HQPlayer of that major alone, naming the engine (another major may change
what a name does, as the atlas keeps its modulators to theirs). Under the
source's rate, at any downward ratio, the three HQPlayer stopped will stop,
and a filter described "up" that was not tried may: under the source's rate
"HQPlayer will stop" is said only of a filter measured stopping (until
2026-10-22 the untried were said to stop by their class). A queue whose
findings are all such filters "may not play" in the notice's title, and an
attempt with one waits for the window instead of closing at HQPlayer's first
stop; once it stopped, the verdict says so as for the measured. While the
take of the slot a "may" names starts — under a second past where its first
status read it (a start at a spot, as a resume after a rebuild is, reads the
spot at once; a Seek sent after that status was asked starts the take anew,
since it moves the position with nothing heard; and a filter HQPlayer builds
before it refuses shows one playing status) — what the tick before served for that queue and setting
stands, and none is served otherwise — as on any tick whose slot is not yet
the one the check was judged for (a skip, a row tapped); past it the take
plays, and the notice leaves its rate out, heard or not — a stop is the
verdict's, and a rate said there would be withdrawn as soon as a status
heard it (after one slow status, or a pause), a toast for nothing. A "may"
HQPlayer disproves by playing — that take, HQPlayer's own Status naming that
source rate, the output rate checked and the filter the "may" names, with
the DSP keeping up — is said no more at that setting and engine while
HQPlayer stays attached (what was heard is the backend's, not the
database's), on the screen, in the notice and by the assistant, while the
other tracks' findings still stand. A "cannot play" while the onset is a
"may not play" one is a notice anew, once per queue and setting, and only
that. A later measurement moves a name from "may" to "will". sinc-M gets the
class's words ("made for upsampling, not for decimation") and its one
measured conversion, 352.8 → 176.4 kHz, without a stop, where the check's
lines are said (the screen, the assistant), never as a notice or a verdict,
and for a source of its family only (nothing was measured across the
families, so nothing is said there of it). sinc-Mx, never tried downward,
is an "up" filter not tried, and may stop (since 2026-10-23): the atlas
compared it with sinc-M only into 705.6 and 768 kHz, so sinc-M's
conversion says nothing of it under the source's rate — until then it got
the class's words and sinc-M's conversion, without a stop, as sinc-M's
twin. FFT and FIR stop at 1:1, by name, the other 2^x and Int filters not
having been tried there. "For upsampling, not decimation" is the plain
sense of what was measured, said as Sautium's beside HQPlayer's
description, never inside it.
A rate the fix would name is dropped where a measured refusal stops (FFT or
FIR at 1:1). sinc-medium's refusal comes after its filter built ("lInRate >
lOutRate", one playing status at 0 s between): the refused-rate log cause
too, and an advance closed on it is judged by it even when that status came
last. A refused rate is a play's, so where the first cause from the file's
add on is one, the log read after a close takes the newest refusal from
there — a queue handed over at once logged every add before any play, and
the first one after the add was another track's — while another cause found
first still answers as before (an earlier track's decode error can); an
advance keeps the refusal its follower heard since the stop, as the sheet's
cause too. A DSD track reaches the filter at a PCM rate HQPlayer names only
in its log, so it is never judged by its DSD rate and never by an assumed
ratio: unchecked before a play, judged after one by the rate the log names
for that play, in PCM mode; a file of one bit a sample counts as DSD
whatever its format (WavPack holds DSD too, its tags a PCM-looking rate, so
a verdict calls it a DSD track). That closes 2026-10-19's open item of a DSD
track judged as a PCM rate: the trace keeps `sdm`, and the facts say whether
the source is DSD.

Open (2026-10-19), not yet fixed: the facts keep the Nx slot's filter alone,
so with no filter reported in the ticks a base-rate source is judged by it;
a log line
naming another cause (a file not opened) does not take `rate_refused` back,
an "up" filter not tried included;
nothing wakes the notices channel on an output switch, so the rate check's
notice stays until another wake, and while HQPlayer answers nothing it
stays as last judged, served at every wake until the poller judges it
again; the
diagnosis toast is keyed by its attempt, so a verdict HQPlayer's log turns
into `rate_refused` after the toast keeps the toast's first title (older
than the rate check); and an advance HQPlayer refuses inside a watched
intent's window is judged as that intent's own slot, not as an advance.

Open too (2026-10-19): a State HQPlayer refuses in its own words is read as
its defaults — the client reads no result there — and judged by the held
rate check as such; the check's questions are guarded once, before up to
five go one at a time, so those still to go pass between the commands of a
press, a mutation or an intent that begins meanwhile — between a replace and
its owed Play too; a database error in its judgement drops it until another
event — the next tick raises one itself while the slot HQPlayer reads is not
the one judged last, a warning each time — and what was served before is
served meanwhile while the queue generation holds; and the verdict's queue
rates read the slot and the queue in two looks, so a track removed or added
before that slot between them shifts them by one. Open too (2026-10-22): the
HQPlayer screen's rate-check lines are as read when it opened or was last
refreshed — a "may" heard since, like the queue moved to another slot, shows
at Refresh; nothing wakes the screen when the check's words change. And
while a refused list parks the check, a slot moved to is not judged: the
notice keeps what the tick before served until the park ends, as it does
while a judgement fails.

### The assistant speaks of filters and modulators from what was published (2026-10-20)

The assistant has six tools for HQPlayer's filters and modulators since
2026-10-20: `hqplayer_filter_facts` (what HQPlayer says of one and what
Sautium published of its measurements), `hqplayer_compare` (two of one
kind side by side), `hqplayer_differs_only_in` (the approved pairs that
differ from it in one property, with the size of the difference),
`hqplayer_ab_pair` (pairs on one axis for a blind comparison by listening,
with how to run it), `hqplayer_host_fit` (how one runs on this HQPlayer's
own host, as measured here) and `hqplayer_atlas_link`. One table holds
their names, descriptions and parameters (`backend/hqp_assistant.py`), and
both tool surfaces register from it; both call one route, `GET
/api/hqplayer/assistant/{tool}` — the in-process tools its function, the
MCP server over HTTP — so the two say one thing. The route refuses while
another output is chosen, the output is lent or HQPlayer builds; otherwise
it asks HQPlayer one block of questions on its link, which a silence or a
build HQPlayer did not finish does not stop, and reads the atlas as the
site published it: the file shipped beside `hqp_atlas`, and of it only an
entry whose release has a date. The node's own copy never reaches the
assistant — what a tool says goes to the model's provider and back into
the chat's replies, which a backup, a life merge and a support warrant's
`chat` scope carry. Before publication a tool gives HQPlayer's own facts,
this host's speeds and "Sautium has published no measurement of it".
Nothing ranks: lists keep HQPlayer's order, the file's or their labels',
two values stand side by side, and "the same output" comes only from the
file's own groups — in a group's lead with its say, where the members were
compared, and in the tools' descriptions "where the atlas compared them"
(since 2026-10-23). A number is the token the file wrote; a rate that
stands alone is named as the HQPlayer screen names it, and a filter's
measured context as the site names it. This host's speeds are the
Benchmark's and the listens' own, grouped by the source they were measured
from — never another machine's. The prompt tells the model to call them
first, to rank nothing, to give each number as the tool writes it, to say
a sameness only with the scope the tool gives it (its precision, where it
was compared) and that beyond it nothing measured says whether it holds
(since 2026-10-23), and that Sautium holds no rules that tie a DAC to these
settings yet; the
chat's pip says "looking up filters and modulators…" while one runs, not
"controlling playback…".

### A dump archive resumes only into its own version (2026-10-20)

The MB loader kept its archive under one fixed name, `mbdump.tar.bz2`, and
resumed whatever partial sat there with a Range request for the newest
version. On 2026-10-20 that partial was 2.3 GB of the 2026-10-07 dump, left
by an interrupted update; the 2026-10-17 download continued it, lbzip2 met
"bad block header magic" at the seam, and the COPY reported only
`ReadError unexpected end of data` 13.8 M rows into `mb_recording`. Every
retry would have failed the same way: a full-size file answers the Range
request with 416, which the download takes for "complete". The MB archive
now has the LB loader's shape: the version in the file name
(`mbdump-<version>.tar.bz2`), so a resume only ever continues the same
archive; any other version's file deleted before the download; the
mirror's `SHA256SUMS` fetched before the download and checked after it,
failing closed — a mismatch deletes the file and the next attempt starts
over. The never-called `verify_md5`, which failed open, is gone.

The failed load also left the live `mb_recording` without its primary key
and index: they were dropped in autocommit before the TRUNCATE+COPY
transaction, so the rollback restored the rows but not the indexes, and only
a later load that got past the table would have rebuilt them from the DDL
snapshot. The drop now runs inside that transaction, and a spooled member is
removed when its pass ends, failed or not.

### A DLNA renderer that stops answering leaves its spot (2026-10-24)

A phone renderer whose listener stopped (its app's bug, with Wi-Fi coming
back over a tunnel) played on through the NextURI the node had armed, and
went on sending its events. The node marked it gone after three missed
polls, but its events still moved this instance on — the next slot by URL,
a poll restarted that missed three more — the position was dropped, and the
play press attached the renderer again and loaded the slot it was left at
from 0:00: the second track played again after the phone had finished the
third, which read as the queue gaining a track. The queue itself never
changed (no output path adds a slot); reproduced on a fake renderer in
`tests/test_dlna_backend.py`. Now losing a renderer freezes its spot — the
slot, and the second by the clock when it played — and its status says
"stopped" with `resume` (Now Playing's bar at that second; a line "Play resumes at …" beside the track until 2026-11-14, worded "Stopped at … — Play resumes here" until 2026-11-11);
nothing it still says moves it. The play gate reads that spot
(`PlaybackManager.spot`) before it detaches the lost instance and hands it to
the attach (`activate(spot=)`, `resume_at(slot, position)`): an Opus stream
reloads from the second (`?ss=`), any other format is sought there once the
renderer plays our load (a Seek in STOPPED is refused). A person's Stop lets
the spot go, as a renderer's own Stop does. What it was doing when lost is
what the instance last SAID (`_said`), never the renderer's transport state,
stale by then: a Stop it never answered left a spot rebuilt from a clock
still running (the review, 2026-10-24), and a tap it never took paired the
new slot with the old track's second. Lesson: a device the node has lost has
no word on the queue — what it does meanwhile is unknowable, and the place
it was lost at is the only one the person saw.

### One picker row per renderer, and Play where it answers now (2026-10-24)

A phone pinned by its LAN address and found by a scan through a tunnel was
two rows in the Output picker (a UDN is a UUID, which reads the same in
either case — the rows were keyed by the string), and the first taps chose
the one that no longer answered. Back on the LAN a day later, the output
chosen through the tunnel answered "output unavailable" to Play although
that session's scans had found the phone at its LAN address: a scan
updated only its own snapshot, never the pin nor the chosen record, and an
attached instance's probe looked at the addresses it was attached with.
Now the rows merge by `udn_key` (`_dlna_rows`): the scan's address first,
every address the renderer was pinned or chosen at kept behind it as a
fallback. Every address a scan reaches a remembered renderer at joins its
pin and the chosen record (`note_renderer_location`), and the play gate's
probe of an attached renderer asks both where it is attached and where it
is known now — one that answers only elsewhere is let go and attached again
there, its spot carried (`DlnaBackend.reachable`). Lesson: what a scan
learns about a device is the device's, not the scan's.

### An output switch keeps the place in the queue (2026-10-24)

Moving the music from a phone to the Mac's speakers and back restarted the
track from 0:00, stopped: a switch kept the slot only. The switch route now
reads where the output it leaves stands — the slot, the second, playing or
not (`PlaybackManager.spot`, from its latest word: a stopped HQPlayer's or a
lost renderer's resume spot included) — before the detach, whose
"disconnected" wipes it, and hands it to the attach (`activate(spot=)`):
every output's `resume_at(slot, position)` takes the second. A renderer
holds it paused with nothing loaded and starts there at Play (Opus by
`?ss=`, any other by a Seek once it plays); the browser primes the tab
that claims the output there; the built-in engine is seeded in its own
command order and opens nothing until Play; HQPlayer, found stopped at the
attach, keeps it as its resume spot (the bar at its second) —
one found playing keeps its own place, as the attach always had it. When the
old output played, the route then presses Play as the person would, through
the play gate and once its locks are let go — never inside `activate`,
which an HQPlayer start may outlast — and a press the new output does not
take is said with the switch (`resume_refused`); onto the browser it waits
for the tab that chose it (`play_on`), no "no playback device" meanwhile. A
slot only a stream can serve there (an HQPlayer's own copy) is `pending` while
its stream comes: the renderer and the built-in engine walked past it, and
the switch's press met that at once — now they wait on it as the browser did
(`slot_ready`), told also when it turns out unplayable, so the wait walks on.
Lesson: a switch moves the listening, not just the list.

### The page says what it may load (2026-10-25)

Since every outside cover comes through the node (`artSrc`, `covers.ART_SOURCES`)
the browser asks no third party for anything — but only the code kept it so,
and a later hotlink would have loaded without a sign. Every HTML document the
Web UI sends now carries a Content-Security-Policy (`backend/csp.py`, one
middleware: the shell at `/`, the same file under `/static/`, the Last.fm
callback page, any page added later) that names the node's own origin and
nothing else, and `X-DNS-Prefetch-Control: off`: an http page has the hosts
of its links looked up ahead of any click otherwise.

- **What it allows is what the pages hold.** `blob:` and `data:` for media
  only (the browser output's prefetched track and its silent unlock clip; no
  image is either); no form the browser sends (`form-action 'none'`: every
  submit is the page's script); no frame around a page, no `<base>`, no
  plugin. Inline script and style stay allowed, for 23 `on*` handlers in
  `app-shell.js`'s templates (14 hide a cover that failed, 3 remove one, one
  falls back to an album cover, 5 are Back buttons), about 190 `style`
  attributes, the build stamp `root()` writes as an inline script and the
  callback page's `<style>`. Dropping `'unsafe-inline'` takes the handlers as
  listeners, the stamp as a `<meta>` and the attributes as classes.
- **`report-uri`, not `report-to`.** The Reporting API delivers only to a
  potentially trustworthy endpoint, which a plain-HTTP LAN address is not,
  and a policy naming `report-to` has its `report-uri` ignored. The route
  takes no signature (the browser posts on its own), so it takes only what a
  browser sends about a page of the node's: a report's media type, which a
  script on another site cannot post without a CORS preflight, and a page on
  one of the node's own hosts — another site's policy may name the route for
  its own pages' reports. It reads 16 KiB at most and logs each kind — the
  directive and the origin or keyword it refused — once, 32 kinds at most; a
  browser extension's own resources are not the page's and count for nothing.
- **Report-only first, then enforced** (report-only from 2026-10-25,
  enforced since 2026-11-03) — the header's name (`csp.HEADER`)
  is all that differs: a load the inventory missed showed in the log instead
  of breaking a screen. The report-only stage logged no violation at all.
  `X-Frame-Options: DENY` rides beside it on every page, the frame refusal
  a browser older than `frame-ancestors` knows. `scripts/ui-shots.mjs` records the violations
  each screen meets (`csp.log`); `scripts/csp-probe.mjs` plants eight kinds of
  load from another origin (an image, a CSS background, a fetch, a script, a
  stylesheet, a font, a sound, a frame) and checks the browser did what the
  header says, against a control with the policy bypassed.
- FastAPI's interactive `/docs` went: their pages load their scripts from a
  CDN, and only a signed caller could open them.

### A renderer let go sends nothing; one picked again stays (2026-11-02)

The phone, paused, moved from the LAN to a tunnel; Play attached it again
there (the play gate), and the person, hearing nothing for nine seconds,
picked it again in the Output picker: the track started twice. The re-pick
let the gate's new instance go — its Stop and UNSUBSCRIBE went out — and
attached a third. But the play press had already begun a load on the
second, waiting for its stream (an Opus transcode from the second it was
left at), and once the stream was ready that load went on — Stop,
SetAVTransportURI, Play, SetNextAVTransportURI — from an instance that had
unsubscribed; the switch's own play press then loaded the same second on
the third. Nothing ended an instance's coroutines at its detach.

Now every SOAP request an instance makes — its commands, the library's
reads, an attach's description — goes through the instance's own requester
(`dlna_backend._Requester`), which refuses all once the manager has let it
go (`release`, `shutdown`): a load, a seek or an advance still on its way
ends at its next request, logged, never said as a failure; its GENA
subscriptions end with it, one made while it was let go included. A switch
away lets the instance go first and sends its Stop as the instance's last
word, once every request already on its way has its answer — a load in
flight used to go on past that Stop, and a Play answered after it started
the renderer switched away from beside the new one. And the renderer already driven,
picked again, stays the output as it is, as HQPlayer does
(`PlaybackManager.answering`): attached again only where it no longer
answers, so a play press made on it goes on there. Lesson: an intent
belongs to the instance it was made on — letting the instance go must end
what it was doing, at the one place every request passes.

### The play gate goes where the renderer answers, and says so (2026-11-02)

Off Wi-Fi onto a tunnel, the phone's first Play reached it after 9 s, and
back on the LAN after 11 s, with nothing on screen meanwhile. A scan had
already reached the phone through the tunnel, but the output stayed attached
at the LAN address until a press found it lost there, and each re-attach
waited out the address left three times: the gate probed it first
(`reachable`, 5 s), the lost instance's UNSUBSCRIBE went to it (3 s), and
the attach probed every known address together and waited for the slowest
(5 s). An address a device has left swallows what is sent to it: any wait
on it costs its whole timeout.

Now a scan that reaches the active renderer elsewhere moves the output there
at once when its own address no longer answers — lost, or a probe it fails,
which loses it there by the clock's second — at the spot, nothing started
(`PlaybackManager.renderer_reached`): the first Play then goes at once. The
gate asks every address the renderer is known at together
(`DlnaBackend.reachable`): a LAN address that answers is taken over the
tunnel's at once, so a renderer the node still believes on a tunnel that
went down is found on the LAN without a wait; otherwise the attached
address decides first while nothing has failed there — a renderer
answering at two addresses about as fast is never moved between them press
after press — and the wait for it, once another has answered, is said.
The attach describes the first address that answers and is that renderer
(its UDN, `_create_device`) — an address where another device answers now
is forgotten for it, else it drew the renderer off its tunnel at every
press — and a lost instance's UNSUBSCRIBE is not waited for. An attach
that fails keeps the spot it was to resume at, said with the output
disconnected, for the next Play. While the output attaches again every status says so (`connecting`,
the renderer's name) and never "disconnected", which hid the mini player:
a toast says "Connecting to ‹renderer›…" while it lasts (beside the track on
Now Playing until 2026-11-14), and both transport buttons spin as for a start
in flight. Lesson: never wait on one
address while another can answer, and say what is being waited for.

### A renderer that seeks an Opus stream itself is asked to (2026-11-02)

Every seek in an Opus stream loaded it again from the second (`?ss=`, the
rest re-encoded), because a DAP reports 0:00:00 throughout VBR Opus and
plays on where it was at a Seek (2026-07-24). But the reload restarts the
renderer's own player: on the phone, after `ss=309` in a 7:22 track, its
scale read 2:13 from 0:00, and the Stop the reload begins with made a
locked phone's renderer withdraw. The phone seeks an Opus stream itself in
57–74 ms.

Now a seek in an Opus stream is the renderer's own Seek where it is known
to land, or — never seen either way — where the renderer reports its
position on this load (two readings taken as its word; one may be a DAP's
stray), so the landing can be seen. It falls back to the reload on UPnP
710 (no such seek mode) or 711 (no such target), or when the Seek is not
seen landing by the pending-play deadline: the stream then loads again from
where the clock stands. A landing is a reading the renderer's staying where
it was cannot explain — one that ignores the Seek and plays on enters the
Seek's window once it has played the distance — and a seek within both
readings' tolerance is not judged at all; paused, the wait counts once the
renderer plays again, never starting it; and it ends with the play-through
it was made in — one into the last track's end, never seen landing, used to
reload that track's next start and teach the opposite. What a Seek showed
is kept per renderer, by UDN
(`output.dlna_opus_seek`): a stored fact, never a guess from its name — 710
and a Seek that did not land as "does not seek one", a landing as "does";
711 is the target's, not the renderer's. A renderer known to seek one starts
a spot from the top and is sought there, as in any other format, instead of
an offset stream; forgetting a renderer forgets what it showed. Lesson: ask
the device, keep its answer — not its make.

### A start that did not land is said, and its listen goes on (2026-11-05)

A switch to a renderer at 84 s played the track from 0:00. The node's clock
ran on from 84 s while the renderer played from its top; past the Seek's
deadline the stray rule held the renderer's reading back for one more and
then named the node's own lost Seek the renderer's move ("moved slot 1 from
105 s to 19 s by itself"); and a correction found under 5 s, paused, would
have made the next play a second listen, the first cut off there. Now a
Seek of the node's — a start's or the person's — not seen landing by the
pending-play deadline is said, naming where the renderer is ("'‹renderer›'
started the track from the top: not at 01:24 — it is at 00:19"); the clock
takes that reading at once, and the status marks the fall as a correction
(`corrected`). A start's Seek the renderer refuses says it plays from the
top, marked alike; one that gets no answer is waited for as sent, its wait
from when it went — a renderer acts on a Seek as it receives it. The words
are an event (`seek_missed`, an id each tab toasts once as it arrives), kept
only while the load they were said on plays — a standing `error` greeted
every tab opened later with a moment long past; and a start's Seek answered
after its load was replaced says nothing of the load that replaced it. The play tracker reads a restart on the output's
timeline since its last correction: a correction never splits a listen — a
restart is a play from the top the node asked for, or the output's own. A
start's Seek waits from when it goes, not from the Play the renderer took
long to act on. The verdict stays at the deadline: a renderer may answer a
Seek and act on it seconds later, reading where it was meanwhile, so any
earlier one would guess its latency — and the lost start's own cause was not
reproduced in 14 switches. Lesson: what the node failed to do is the node's
to say, not the device's.

### What a LAN listener of the node holds for a device it does not know (2026-11-03)

The GENA callback server, the media proxy and the Output scan answer any
device on the network; none of them may hold for it more than a bound.

- **GENA keeps an early event only while it waits for one.** A renderer can
  send its first event before the answer to the SUBSCRIBE that named it,
  and async_upnp_client keeps every event of a SID it does not know, for
  good. `dlna_backend._EventHandler` keeps one only while a SUBSCRIBE or a
  renewal of the node's is in flight or answered less than 30 s ago — 16 at
  most, each for 30 s — and plays it to its subscription when the answer
  names the SID — not when it waited past its 30 s; any other, and one
  without a SID, is refused with 412, as UPnP says. A body past 64 KiB is
  refused (413). The first event lost to that bound costs nothing: the
  attach reads the renderer's state itself after subscribing.
- **The media proxy serves 64 connections at once,** a thread each, 32 of
  them from one address (behind Docker Desktop's bridge every consumer
  shows one, and 32 is what they have together); one past either is
  closed as it arrives. A request line and its headers wait 10 s per read
  and 15 s in all at most; the answer, once it begins, waits for its reader
  as long as it takes — a paused HQPlayer stops reading for as long as it
  likes, and its stream must survive that — so a reader gone for good keeps
  its place until the system's TCP gives up on it (minutes). A connection
  that ends under its request is said at debug, not as a traceback on
  stderr. A span of a buffer goes out as
  a view of it, never a copy. Requests for a token the proxy does not
  hold are remembered apart (32 tokens, 4 requests each), so none of them
  pushes a live token's record — what the HQPlayer trace reads — out; a
  record keeps 64 characters of a token and 128 of a range. Encodes come in
  three families, each with its own locks and its own cap of two at once
  (`transcode.ENCODES`), whatever the keys: Opus from an offset a request
  names (`ss`), a whole file's lossless copy a request names (`q=flac`), and
  a CUE track's cut — so the cut, what HQPlayer waits for before it may
  play, never waits behind an encode a request named. A key's lock is one of
  64 of its family's: a request for any number of distinct keys adds none. ffmpeg is let go after 30 minutes (a
  source on a stalled share). A log
  line names a token by its first six characters (`proxy.shown`): a token
  is a bearer credential for its file.
- **The Output scan takes a device's word within bounds.** A multicast
  answer's LOCATION is taken only as plain HTTP, and described at the
  address the answer came from — as the unicast sweep already made it
  (`_rehost`); a LOCATION that is no URL is that answer's failure alone,
  in the sweep as in the multicast search. A scan, and an address added by
  hand, reads a device's description alone (`_fetch_description`,
  `_described_devices` with defusedxml): what it needs of a device is
  there, and the service documents are the attach's — the library's device
  builder fetched every one of them. It reads the description as the
  attach does, so a renderer the attach would not find there is
  not listed: decoded in the charset the answer names when Python knows it,
  else as UTF-8 (the XML declaration is not read) — and only in a text
  encoding: the device picks the codec, and punycode decodes in quadratic
  time on the event loop, so any other is refused; the root device and one
  device of each type it embeds directly, the last, in the UPnP device
  namespace; each word from the first element of its name. A device's
  name, model and maker are kept without control or line-separating
  characters, 200 characters at most; a UDN carrying one, or past 128
  characters, is refused (a UDN is an identity, kept whole or not at all).
  The description is read to its end, as many pieces as it comes in, with
  no redirect followed and nothing compressed taken, 256 KiB at most (a
  declared length past that refused before a byte). The attach reads every
  answer of a renderer by the same rule (`dlna_backend.read_answer`, through
  its own requester since 2026-11-05): the description, each service's
  document, every SOAP and GENA answer — the library's requester followed
  redirects and read whatever arrived, decompressed. Four addresses per host
  and 64 in all are described, those of hosts a renderer is remembered at — the chosen output's among them — first, all at once in
  a loop of a worker thread's own — never parsed on the server's loop —
  within 20 s. Whatever one HQPlayer answers is that box's failure alone:
  before, one answer the resolve could not take ended the whole scan and
  kept the old list. A box's name and product are stored without control
  or line-separating characters and cut at 200; a library hash is a token of plain ASCII, or
  empty for a box without a library — which nothing is then known by; the
  answers to GetInfo and LibraryGetHash are taken up to 64 KiB, any other
  up to 16 MiB (`hqplayer_client.ANSWER_LIMIT`; the whole library's
  LibraryGet asks for a gigabyte).
- **A renderer the node holds takes no new address while it answers where
  it is known.** UPnP authenticates no device, and a renderer's UDN is in
  its own announcements: a scan used to take whichever address claimed the
  UDN of the chosen or a pinned renderer, first in its records, and the
  next attach — which takes the first address to answer with that UDN —
  could land there. Now an address the scan finds for such a renderer is
  taken only when none it is known at answered the same scan — and every
  address an answer names is described: the scan kept one address per USN,
  the last multicast answer's, so a device answering under the same USN
  put its address in the renderer's place before any check. The attach
  already refuses an address where another UDN answers (since 2026-11-02).
  So an address that does not answer holds nothing either: a play press
  that finds the chosen renderer at none of its known addresses runs the
  Output scan once — one scan at a time, whoever asks, the picker or a
  press (`routers.player.scan_once`) — and goes through the gate again,
  playing where the scan found it; the probe, the scan and the attach are
  one "connecting" (since 2026-11-05). A renderer the scan reaches at a new
  address — a phone back on the LAN, or on its tunnel where the launcher's
  sweep asks the tailnet's peers — plays from the first press instead of
  answering "offline" until the Output picker is opened; one it reaches
  nowhere is said offline after the scan. The scan runs with no lock held:
  a press that replaces the queue passes the gate before it takes the
  queue lock, which the scan's move of the output needs.
  Left: a renderer absent when a claimant answers — a phone asleep — moves
  to it.

### What a string or a picture from outside makes the node open (2026-11-03)

- **The built-in output opens a rip here or the proxy's stream, nothing
  else.** A queue slot can hold a URI the node did not make — an entry of
  the HQPlayer playlist adopted at attach, a file the library let go —
  and the local engine handed it to ffprobe and ffmpeg as it stood: any
  path, any protocol the build carries. The DLNA and browser outputs
  never opened one; the local engine skips such a slot as unplayable
  now, as they do. ffprobe takes its source after `-i`.
- **A cover is decoded as a raster picture, within Pillow's own bound.**
  `covers.open_cover` — the one opener of the covers pipeline and of the
  DLNA output's JPEG — opens JPEG, PNG, WebP, GIF, BMP or TIFF only: an
  embedded picture or a folder image is no file the node vouches for, and
  every other Pillow plugin read it before (EPS through Ghostscript where
  installed, WMF and EMF through Windows). Ghostscript is off for the
  process. The size is read from the header and judged before a pixel is
  decoded: past Pillow's ~89 MP bound — no longer raised to 200 MP for
  booklets, which are ~50 — a picture is refused undecoded, never a
  multi-gigabyte decode that ends in a crash and repeats on the next
  view. A file Pillow cannot read — whatever it raises: damage makes it
  raise near anything — is no cover, and leaves the DLNA track it was for
  without art, not without a load.

### The fingerprinter is part of the format (2026-11-09)

- **The arm64 image sits on the release's own base.** The fingerprint is
  the content address, and fpcalc fingerprints FFmpeg's decode: Debian
  trixie's FFmpeg 7.1 moved the prints of 17 of 90 synthetic test files
  from the release's FFmpeg 4.4 (by one bit or so — the same material, but
  another address), bookworm's fpcalc exits 3 on every file shorter than
  its 120 s window, and the CPU architecture moved none. So
  `Dockerfile.mac`, the one image for Docker on an Apple Silicon Mac and on
  a Linux arm64 host (a Pi 5, `docker-compose.pi.yml`), is `ubuntu:22.04`,
  as the release image is. Moving the release's base off FFmpeg 4.4 is a
  design question first, never a routine bump.
- **The interpreter is built from python.org's source** (since 2026-11-26,
  IMAGE-BUILD-1). Both images had taken Python 3.11 from the deadsnakes PPA,
  which nothing pinned and nothing backed up: two of five builds on a Pi
  failed on its 503. Now a stage both Dockerfiles share word for word builds
  CPython at a pinned version and digest with PGO + LTO, both bases are
  named by digest, and the CUDA base's own NVIDIA list is removed (apt's
  three retries were already jammy's default). python-build-standalone,
  which needs no compile, was measured and refused: its interpreter ran
  bytecode 30–45 % slower than deadsnakes' on amd64, where python.org's
  source at Debian's optimisation matched it. The price is the compile —
  about 7 min on four desktop cores, 1.6 GB at the LTO link — paid once per
  pin, the stage's layer being kept across releases. A machine with under
  2.5 GB of memory is refused the build: the setup (before it asks for any
  root step) and the host agent's update say so before any build
  (`machine_tier.image_build_refusal`),
  until a prebuilt image, named by digest in the signed release, takes the
  build off the boxes.
- **The interpreter has the distributions' own shape** (since 2026-11-30,
  IMAGE-PREBUILT). The stage above ran bytecode as fast as deadsnakes' on
  amd64 and, measured later on a Raspberry Pi 5, 7–13 % slower on arm64
  (loops and floats; sorting 22 %). Ubuntu's own build rules, read and
  then rebuilt piece by piece on the Pi, gave the cause in three parts,
  each seen apart: GCC's default LTO partitioning and the modules Debian
  builds INTO the interpreter (`math`, `_struct`, `array`, `_datetime`,
  `itertools`, `zlib` …) bring the loops level; the floats' 10 % is
  position independence — a static interpreter that is still
  position-independent is no faster than the shared one, the same build
  made NOT position-independent (dpkg's spec files, which leave shared
  objects alone) is within 0–3 % of deadsnakes' package on nine cases of
  ten. Sorting stays 13 % behind, in deadsnakes' own recipe built here
  too. The stage is that build: static, not position-independent, default
  partitioning, Debian's built-in list. It has a price: the interpreter's
  own code and data — its type objects, its runtime's state — and the
  modules built into it sit at a fixed address in every process; the
  shared libraries', the modules' that stay shared objects, the heap's and
  the stack's stay random. That is what deadsnakes' interpreter is (read
  off its binary: `EXEC`, partial RELRO), so what every node ran until
  2026-11-26; this one's relocations are all read-only once it has
  started (`-z relro -z now`), where that one's were so only in part (its
  PLT's table stayed writable). And the build got
  lighter, not heavier: CPython's `--with-lto` asks for one whole-program
  unit, which took 1.75 GB at the link; partitioned, the whole build takes
  about 1 GB (a static whole-unit build had left a 4 GB board 257 MB).
- **A box pulls the image its release names** (since 2026-11-30,
  IMAGE-PREBUILT). A Linux Docker node compiled CPython and resolved PyPI
  at its setup and whenever a release moved the pin: 26 minutes and ~7 GB
  of writes on a 4 GB Raspberry Pi 5's card, impossible under ~2.5 GB of
  memory. Now `desktop/release_images.json` of the signed tree names one
  multi-arch index per install variant by digest, and the setup and the
  host agent's update pull it (`desktop/release_images.py`): by digest
  only, under nobody's sign-in, taken only when Docker lists that digest
  among the image's own — a registry is asked for bytes and never believed
  about them. What decided the shape:
  - *The image is the node's runtime and none of its code.* The CPU file's
    `COPY . .` is gone (every compose file mounts the checkout over
    `/app`), so the image is five paths of the tree, three arguments and
    an architecture — and a release that moves only code names the same
    image: nothing to download.
  - *The key and its list.* The file states a key over git's object ids of
    exactly those inputs at the commit the images were built from; a tree
    that no longer matches names no image (the box builds), so a forgotten
    rebuild cannot put a stale runtime under new code. The LIST is data in
    the file, not code: an update is run by the installed agent, older
    than the release it reads, and a list in code would make the first
    release with a new input unreadable to every node.
  - *Layers that do not rest on each other.* Measured: a layer gets a new
    digest whenever any layer under it was built again, its bytes
    unchanged — an edit of the entrypoint would have been 290 MB of a Nano
    box's 506. Each piece is laid in with `COPY --link` from a stage of its
    own, which the publishing builder (buildx, `docker-container`) takes
    from its cache whatever moved below; Docker's own builder accepts the
    flag and gains nothing, so a box's fallback build is as before.
  - *The fallback and the small board.* Where a release names no image for
    the install, or no registry serves it, the node builds as before and
    says why — except on a machine that cannot build, which is refused
    only there: after the survey, before anything dear, with no day's try
    spent (a registry that does not answer is asked again ten minutes
    later). The memory refusal is asked on every road into a build and
    never before a pull.
  - *The builder is the single point, and its cache part of the release*
    (`docs/RELEASING.md`): the maintainer's machines, BuildKit pinned by
    digest with its garbage collection off, the cache never taken from a
    registry (an imported cache would let the registry choose a layer of
    an image the tag signs); `release.py tag` refuses a release whose list
    is not its tree's or whose digests do not answer an anonymous request.
  Sizes (amd64, compressed): 506 MB without the models and the assistant,
  1.39 GB with everything.
- **Every process tests its fpcalc before it analyses.** It fingerprints a
  12 s synthetic signal shipped in the tree (`backend/fingerprint_probe/`,
  made by `scripts/make_fingerprint_probe.py`) and compares the print with
  the release image's (`provenance.fingerprinter`): a failed fpcalc or
  another print raises the `tools.fingerprint` notice, and the analysis
  passes and the stream enrichment refuse while it lasts. Equality until
  2026-11-10; since then the material rule's probe bound (`material.matches_probe`: the
  same item count, offset 0, at most one bit in a hundred). The probe is not
  a canary of every FFmpeg move — 7.1 prints it as 4.4 does, as it does most
  files — and catches a fingerprinter that is broken or another, not one
  that differs a bit in one file of five.
- **The node's user takes the host user's uid.** Native Docker keeps uids
  across a bind, so the image's fixed uid 1000 was a Pi's first account,
  and the user running the node lost its own folders to it. At start the
  entrypoint gives the node's user the uid of `/app/data`'s owner — the
  checkout's `backend/data`, which the clone ships — when that is not
  root (a folder Docker made, a mount Docker Desktop shows as root's): one
  image fits every host whose binds keep the host's uids or show root's, with
  no build argument (a rootless or user-namespaced Docker, which shows the
  host user as root, keeps uid 1000 as before).

### New music appears by itself (2026-11-17)

A new album cost a tap, and a tag fixed in a tag editor never reached the
catalogue: the scan compared paths only, Rescan included
(LIBRARY-WATCH-DESIGN.md in the private docs, the owner's answers there).

- **A watcher where the mount delivers events, over the OS's own calls.**
  `library_watch.py` arms inotify, ReadDirectoryChangesW or FSEvents where
  the library's mount carries other programs' writes — known by the mount
  (fstype, drive type), never by writing into the library. Measured: Docker
  Desktop's bind of a Windows path gives a container no event for anything
  Windows or WSL writes; a Linux bind of a local disk gives every one, also
  for writes a file server makes for another machine (a Pi's share). Not
  `watchdog`: it drops the OS's "events were lost" on all three platforms,
  and "no lost event" rests on it — an overflow queues the whole library.
- **Completeness by event, never a quiet timer.** Every read records the
  stat it took before reading, and a later change of it (or a write event)
  brings the file back: a read during a copy is undone by the copy's end.
  Linux reads on close-write; Windows reads only when an open that denies
  writers succeeds — every copier measured is notified again after its
  close. What is signed is gated on the content: a FLAC caught mid-copy
  declares its whole length, reads every tag and decodes 40 % with exit
  code 0, and the analysis made of it was sealed; the decode must now reach
  the declared length, the file unchanged under it.
- **One scan queue.** Every scan is a request merged into the pending one;
  one worker scans until nothing is pending, so a change during a scan is
  scanned after; a request while a job runs is queued, never refused. The
  canon runs once the queue drains.
- **The folder is the unit of album identity.** A canon move of an album's
  first files (an edition renamed or split, a twin folded) sent the later
  ones to a second album the edition rules never folded; a compilation's
  first file stayed an album of its own. A file now joins the copy its
  folder (or its sibling disc folder) holds for its raw group, and a
  folder's shape is re-applied to its files as they arrive.
- **A re-read is in place.** `media_files.id` is kept (listens, sessions,
  the queue and analysis links name it); a changed title or artist moves
  the file to the track its tags name — the track follows its last file —
  and a changed album by the folder rule, a copy whose files all move going
  whole. The change time catches an editor that keeps the mtime (POSIX
  ctime, NTFS ChangeTime).
- **No irreversible canon decision on a partial album.** An album whose
  own files declare positions that are not all here waits for an explicit
  scan or its missing files — measured in the SQL: a title track alone
  bound to the same-titled single and folded into the owned single for
  good. Few tracks is no incomplete album: only the album's own words make
  it wait.
- **Arrival is the file's birth here.** A copy keeps its source's mtime, so
  a file's arrival is its birth time on this disk (statx, CreationTime,
  st_birthtime), else the first read — never the mtime. Through WSL's drvfs
  and Docker Desktop's 9p there is no birth time. Since 2026-11-24 it
  orders "New in my collection" inside one scan only; between scans the
  entry into the library decides (below, "New is what entered last").

### The identity worker belongs to the process, not to a file (2026-11-18)

An account made in a Docker node's Web UI never got a proof: the backend
skipped its miner when `node_info.json` sat in the identity folder ("the
launcher owns the miner", 2026-08-19), and since the Web UI's setup that file
is how every account lies on disk. The lab Pi's Support stayed offline; its
handshakes went to the master with no certificate at all, ten times, then
parked for a proof nothing mined (B-110).

- **Who runs it is who serves the peer surface** (`settings.
  serves_peer_surface`: P2P on and a peer port of its own) — the one
  predicate the chat client's start reads too. A launcher-mode backend runs
  neither; the launcher's P2P manager does.
- **One worker per identity folder, by the OS.** The worker holds an
  exclusive lock on `identity_worker.lock` for its whole run (flock,
  `msvcrt.locking`); a second one over the folder — another process, or this
  one — stands down having published nothing. The lock dies with its process.
  This, not a file's presence, is what keeps the Mac stand's two miners of
  2026-08-19 (two processes on one machine) impossible. It binds one kernel's
  processes: between a host and a container on a Docker Desktop bind mount the
  process rule alone keeps them apart.
- **The account, a new key and a new certificate are events.** The account's
  creation starts the worker, an identity change restarts it (the old thread
  ended first — it holds the lock, and a proof or a state it wrote after the
  new one's would be the old key's), an email verified here or on another
  device of the key restarts it on the `email` certificate, which is `ready`
  at once; `NOTIFY sautium_identity_cert` tells a launcher's own worker. The
  worker's `ready` wakes the chat client.
- **A handshake refused for what our own identity lacks waits for it to
  change** — the certificate as well as the proof — instead of asking every
  15 s for the same answer; and an issuer says an absent certificate is
  *required*, not *invalid* (the Pi's log pointed at a bad certificate that
  was never sent).

### A streamed track takes its place at the tap (2026-11-22)

"Add to end" of a streamed album, then of an owned one: the owned album
landed inside the streamed one (B-124). Every path that queued a stream put
its slot in only once the fetch landed (`_phantom_filler`, ~8 s a track),
so the queue's order was the fetches' timing whenever anything was tapped
meanwhile — and on HQPlayer an m4a or a CUE album rolled in the same way,
one transcode or cut at a time. Now a streamed track is the track itself
(`source` kind `track`), committed by the tap in one mutation with every
other slot, before any provider is asked: a tap that resolved first would
let a later tap commit first, the same bug with the resolve's timing.
QUEUE-STREAM-DESIGN (private) holds the reading and the answers.

- **The fetch lane follows the queue.** The media proxy keeps no list of its
  own: its one serial worker asks the queue side (`playback/substitute.Lane`)
  what it wants next, in the queue's order from the playing slot through
  `LEAD` = 4 slots after it — one number for what is fetched ahead and what
  the RAM budget never evicts. A slot moved nearer is fetched sooner; a
  removed one cancels its own fetch at the source (provider contract 3:
  `fetching()` gives a provider its cancel and a progress to report — yt-dlp
  and ffmpeg run as children killed on it; a provider that reads neither is
  waited out and its bytes discarded, never run beside another fetch).
- **HQPlayer holds the queue up to its horizon** — the first slot after the
  one it was handed the queue from whose stream (or an owned file's
  preparation) is still on its way. It probes an http entry when it is added,
  so a stream it has not got cannot sit in its playlist; a gap (handed later
  by a tail repair) would be skipped by its own advance when late — the
  option QUEUE-1 turned down. A landing at the horizon is a PlaylistAdd at
  the playlist's end, gapless while it plays; an HQPlayer that plays out the
  last slot it holds waits on the horizon in the node, said as loading.
- **What a streamed row shows is a message of its own** (`slots` on
  `/api/events`): waiting, buffering with its progress, ready, failed with
  why — never a queue version, which repaints the queue sheet. "Found in the
  catalog" is waiting, never buffering; a failure no longer reads as success.
- **A refusal with a reason is remembered** beside the resolve's answers
  (`_refusals`, a day, in memory): a provider that said "not available in
  this region" for a track is left out of that track's next chain, and an
  album none of whose tracks streams here says so before Play. A plain
  failure (a cut connection) says nothing of the track and is not kept.
- **The demo ledger reads the way in** (`QueueItem.stream_token`), never how
  a slot was queued: a demo-channel listen through a slot that streams for a
  copy this output cannot reach was never spent before (since 2026-11-01).

### A tracklist slot says who wrote it (2026-11-24)

After "Remove albums that are away" a box held 18 copies, 436 albums and
4 161 tracks with no file (PI-NODE-2D, F21): `album_tracks` has three
writers — the MusicBrainz mint, the materialiser that writes an owned
album's tracklist from its files' tags for the seal, and the seed's and a
share's rows — and no column said which wrote a row. The removal keeps an
album while a slot holds it, so a removed copy left its album and tracks
behind as a phantom built from the person's own tags, which nothing would
ever fill on a node with the streaming library off.

- **`album_tracks.source`** (`tracklist_source`: `mb` | `tag`, default
  `mb`). The materialiser is the only writer of `tag`; the mint's upsert
  sets `mb` — a slot MusicBrainz confirms is MusicBrainz's from then on; the
  seed's and a share's rows keep the default (`imported` tells them apart).
  Local: no payload column of the seal, never exported.
- **A removal of files takes the `tag` slots they alone held** — of the
  albums and tracks of the files it took, where no file here or at an
  HQPlayer is left of that album for that track (`scanner.drop_tag_slots`) —
  then the tracks, the copies and the album by the rules that stood. Three
  removals do: the scanner's (a Rescan's yes, the Away row), the CUE
  supersede, and an HQPlayer library's forget — whose files write no slot
  but may be the last to hold one a removed local copy wrote. The plan is
  the removal rolled back, so the question's counts name what goes.
- **An album the seed picked keeps its slots.** On the node that builds the
  seed the picks are its own albums and their slots the materialiser's, so
  the removal of a pick's copy would have taken the album and, by cascade,
  the pick — and the next seed export would have missed it. Every other
  deleter spares a pick (the mint, the album merges, the reconcile), and
  `seed_picks` is emptied only by "Remove phantom layer". The rule is one
  definition, in what "a slot that is its copy's own" means
  (`scanner.OWN_SLOT`: the files' tags wrote it, not a peer's, in an album
  the seed did not pick), read by `drop_tag_slots` and by the re-tag's
  "alone": a pick's album stays behind its copy, held by its sealed slots,
  as every album did before this — still exportable — and the question says
  a copy. In the album deletes it would have left a pick with no tracklist.
  The CUE supersede's album delete asked only for copies and now asks for
  slots as the others do: an album MusicBrainz wrote a tracklist for, or a
  pick, no longer goes with its slots when a sheet's removal empties its
  copy. The re-read's split of a merged work re-derives the slots the
  merged track's files made, and no longer deletes MusicBrainz's and a
  peer's with them.
- **The backfill is conservative** (in the column's delta): `tag` where the
  slot is the node's own, a file of the album names it whole — track, disc,
  position, length — and it is no older than the album's first copy. In
  doubt a slot is MusicBrainz's and stays: a wrong `mb` costs what F21
  cost, a wrong `tag` would cost a phantom its slot until the artist's next
  reconcile. On the reference library the design's SELECT classed about
  40 200 of 41 700 owned slots as the files'; the backfill itself was run
  on seeded rows only.
- **A re-tag left the same shape.** `scanner.move_albums` let an album
  follow its re-tagged copy only when no slot held it — and every album a
  signing pass had met holds its own files' slots, so a title fixed in all
  an album's files left the old album behind with no file. The slots its
  own files' tags wrote no longer count as a tracklist the album holds apart
  from its copy; from an album that stays (MusicBrainz's slots, another
  copy), the moved files' `tag` slots go with them. So does the slot of a
  track one file was re-titled off while another copy still holds the track.
- **The rows already left are removed once**, at the owner's yes for the
  one named step (`db_migrate`'s `tracklist_leftovers_v1`): the albums with
  no copy, no release group, not imported and with no imported slot — a
  shape only a copy that went leaves; the mint always has a release group,
  the seed and a share write `imported`. A leftover that has a release
  group cannot be told from a phantom and stays one; an album the seed
  picked is spared here as everywhere. The step takes what the yes named —
  the slots, their tracks nothing else refers to, the albums — and no
  artist: one left credited by nothing stays, as a minted similar does,
  with its bio, tags and similars.

### New is what entered last (2026-11-24)

"New in my collection" ordered albums by their files' birth time alone
(LIBRARY-WATCH, 2026-11-17). On a box with two sticks it put the later one
below: an exFAT stick keeps the day its files were copied onto it, ntfs-3g
keeps none (the arrival is then the first read) — the stick scanned sixteen
minutes after the other sorted two days before it (PI-NODE-2D, F15). The
owner's rule: by entry into the database.

- **`album_variants.entered_at`: the start of the scan round that made the
  copy's row** — one instant for every copy one round makes (one run of the
  scan queue's worker over one merged request is one call of
  `scan_and_import`, which takes it at its entry; an HQPlayer library's sync
  is a round of its own). Written at the copy's insert and never after: a
  re-read in place, a canon move of the album, files joining the copy later
  do not make it new; a copy split off by a re-tag takes its source's. Not
  `created_at`, which inside a long scan runs in walk order — the alphabet.
- **Inside one round the files' birth time decides.** A first scan of a
  whole library is one round, and the only evidence of what came to the disk
  last is the files' own. So the shelf's key is `(entered_at,
  COALESCE(arrived_at, entered_at), album_id)`, of the album's newest copy
  here, else of its newest at an HQPlayer; the cursor is that whole key, and
  the index is that key (`idx_album_variants_entered_desc`), so a page reads
  a page of it. The query before grouped every copy on every request and no
  index could order it.
- **No shelf reshuffled at the update**: the backfill gives a copy made
  before this its arrival (else its row's creation); the rule governs what
  enters from then on. A scan cut short and resumed is two rounds — what the
  second made sorts above the first's.
- The cold-start Recommendations and the assistant's "recently added"
  recipes follow the same order; the album page's date of a copy stays its
  files' arrival.

### "From here", Previous to the start, a listen resumed (2026-11-25)

Three playback acts every player has and Sautium did not (B-156, B-157,
B-158; PLAYBACK-UI-1-PROPOSAL, private, holds the mock-ups and the owner's
answers).

- **One start for every new queue.** `replace_queue(items, play=True,
  start=(item, second))` — the output starts there in the step it started
  slot 1 in before: the browser's `_start_at(slot, position=…)`, DLNA's
  `_load_and_play(slot, start_at=…)` (its own Seek once the renderer plays),
  the built-in engine's `select` at a second, HQPlayer handed the whole
  queue and started at that entry like a rebuild's resume (`_start_item`).
  The look at a file, the none-opens refusal and the stream lane's anchor
  read the queue from the start on. The routes find the start by identity
  — the request's own track at its place (`_start_item`), or a session
  slot's `position` — never by a page's index; a start left out (nothing
  streams it) is the next kept slot, none after it a 404 in words.
- **"▶ From here" is the album page's Play all, started at the row**: the
  same request (`playAllRequest`: the shown variant's files, or the album by
  its uuid), plus `start_track_id`; a not-owned album's `play-phantom-album`
  the same way. The session is the album's, its seed the start track. The
  row's tap still plays that one track alone; other screens' bars keep Next
  / End — no ordered context to start in.
- **Previous is one rule, decided once** (`PlaybackManager.previous`): past
  the first 3 s of the track the status shows, a Seek to 0 (paused stays
  paused, a held spot moves without sound); within them, a start under way
  or another app's stream, the step as before. The Now Playing button, the
  lock screen's `previoustrack` and the assistant all go through `/previous`.
- **Where a listen stopped is the tracker's, kept by the archive.** The
  tracker remembers the last queue item that sounded and its second
  (`_last_heard`, nothing written per tick); `stop_in` reads it against a
  list of slots by identity — within a track's last 10 s the stop is the
  next slot's start, past the last none. The archive writes it on its slot
  (`session_tracks.stop_seconds`, one per session, delta 078) — not when
  the queue played out, never played, or was swapped for the origin's
  tracks; a stopped status says it of the live queue (`heard`).
- **Listening history draws one dot at a time** (`sessionDotView`): while
  the session plays — the live queue is its slots and the output plays,
  pauses or loads — the amber dot on the slot playing, and a tap jumps
  there; otherwise the blue dot at the stop (the live one while the queue
  rests on it, else the kept one) or where a tap put it, and a tap only
  moves it. Resume (at the stop) or Play replays the session from it
  (`play-session` with `start`); a streamed slot whose demo listen is spent
  starts at 0:00. A replay that left a slot out is another list: the page
  shows the blue dot then. The moved dot is the page's, never stored.

### A library of several folders (2026-11-26)

The library was ONE folder — the setup's `MUSIC_LIBRARY_PATH`, or the folder
picked under the roots — and everything outside it was "away": on the box a
second stick's albums read away while it was in, and the same disk at a new
mount point did it to its own (PI-NODE-2C F14). The owner's rule: the folder
is where the search starts, never the library's boundary; the library is
every folder the person has given it, several at once
(LIBRARY-FOLDERS-1, the design page and its answers in the private docs).

- **`library_folders`, a folder a row**, its `path` as `media_files.file_path`
  spells it: the prefix of every file it holds and its identity — under the
  disks' folder the path carries the filesystem's UUID, so a disk keeps its
  folder whoever mounts it. No folder inside another: the inner is refused
  ("already in your library, as part of …"), the outer takes them in, the
  disks' folder itself is no folder of music (adding it would join every
  stick by itself). The backend is the one writer; its rows are kept in
  memory and dropped at each write, so the play path asks the database
  nothing.
- **Each folder answers or not by its own look** — the look state and worker
  that were the module's (`scanner`), now one per folder: a dead share stalls
  its own look, never another's; `gone_prefixes` lists one entry a folder,
  and every reader of it (HERE, `album_away`, `not_here_why`, the reach key)
  is unchanged. A folder whose path is not there is not connected, whatever
  it held; an empty one the catalogue holds nothing of is new.
- **The judges judge only what was walked.** A scan walks the folders of its
  scope that answer and names the others in its outcome; the Rescan's plan,
  "Scan for new"'s set-aside and the yes's check take the walked folders'
  prefixes. So **away** is one thing — a file a Rescan did not find where its
  folder answers — and a folder that does not answer is **not connected**:
  its albums play as a phantom does (PI-NODE-2D's rule), a warning toast at
  its onset, its row dimmed in Settings › Library — never a red row that
  stays for a friend's stick (the owner, Q9).
- **A folder leaves by one confirmed removal, connected or not** ("Forget
  this disk and its albums"): the plan of a Rescan's removal over the
  folder's files, its row in the yes's transaction. "Stop reading it" with
  its albums kept was rejected: it is the "outside the music folder" state
  again.
- **A disk the library never had joins by one tap** (the owner, Q1): the
  mount watch counts its audio once a mount (bounded) and offers it — the
  toast's "Add to library" takes the whole disk, the list's row also
  "Choose a folder…"; a disk with no music is not offered, and nothing of
  one passed over is kept (Q8). A disk holding a folder of the library
  comes back with no tap. Joined by itself, a backup disk of duplicates
  would double every album and a disk of audiobooks would be analysed and
  offered to peers as music.
- **The one folder of before became the first rows once**
  (`library_folders_v1`): a roots node's choices, newest first — the newest,
  and an earlier one holding copies that lies neither in nor around a kept
  one (a narrowing is not undone: the outer's other copies are
  "Elsewhere", forgotten by the owner); a launcher's `MUSIC_LIBRARY_PATH`
  (the launcher then forgets its `music_path`); a Docker node's `.env`
  folder, made sure of at every start. The launcher adds folders in its
  window (the OS's dialog; the route takes the host's own signed call
  alone); the Web UI lists, counts and forgets.

### Two positions of one tracklist are two tracks; one performance in two copies is one track (2026-11-26)

The box *Works 1965–1995*'s Disc 4 titles its first and its last movement
"Pulses" (326 s and 371 s): one track, 14 files and 13 tracks, the page a
row short and the closing Pulses played as the opening one (B-135). Beside
it the album's own copy titles the same fourteen sections "Music for 18
Musicians: …": 27 rows for 14 positions (B-134). CANON-TRACKS-1-PROPOSAL
(private) holds the counts and the design session's answers.

- **A title's place among a tracklist's positions is part of a track's
  id.** `song:{artist}:{title}` is album-free, so two positions of one copy
  or of one MusicBrainz release titled alike were one track — on the
  master 150 owned tracks in 82 copies (eleven "[untitled]" on one Thomas
  Köner album) and 25 195 groups of the phantom layer's tracklists (a disc
  of three concertos, each with an "I. Allegro"). The k-th position of a
  title is now `song:{artist}:{title}#k` (`uuid_utils.track_uuid`'s
  `occurrence`, stored as `tracks.occurrence`, delta 080); the first keeps
  the plain key, so every id minted before stays. Always two, never by
  length: a length tolerance would have kept Köner's two untitled pieces
  0.4 s apart and every mono/stereo pair as one track. `canon.occurrence`
  is the rule and its callers. A copy is a folder, or the sibling disc
  folders the folder rule makes one album of (a release is all its media);
  a position is (disc, track, cue start), so a CUE image's slices each take
  their own. The scanner's import mints each file at its place among the
  batch's files of its copy, and its re-read re-homes a retagged file
  straight to its place — never through the first movement's track, where
  a merge would leave the second's lyrics and analysis behind.
  `settle_copies` puts right what a batch could not see, from the last
  position down until nothing moves (a track a later position leaves is
  free for the earlier one taking its place): a file on its own title's
  track moves when its place grew, and to a smaller place only in a copy
  held whole. With `complete` (the canon's pass, the release's step) a copy
  held in part reads the positions it lacks off the MusicBrainz release its
  files are bound to, so a node without track 1 gives track 14 the id a
  node with the whole copy gives it. A file leaving a track two positions
  shared leaves no binding behind: that track's bindings and stamps go and
  the canon binds each movement on its own evidence, as the re-read's split
  does; a file whose place alone changed takes this node's binding of its
  recording along (a peer's is replaced by the canon's next binding). The
  phantom mint takes the rule, and `settle_slots` the slots minted or
  imported before (the seed's and a share's import run it; an owned copy's
  slots are its files'). Every rule that recomputes an id from
  a row takes the occurrence (the identity re-normalization, an artist's
  rename, the clean pass, the collaboration split) — without it an
  `IDENTITY_RULE` bump would fold every `#k` back. Not the recording's id:
  a recording is the canon's choice, which can be wrong (below), and an id
  made from it would differ between a node that binds and one that does
  not. Residue: an unbound copy held in part gives a later "Pulses" the
  first place; `#k` ids are album-free as the first occurrence's are.
- **One performance in two copies is one track — by a word, never by the
  print alone.** The chromaprint is the material's address, not a
  performance test: Morcheeba's *Charango* and its instrumental edition
  are one material at two of their positions, and an instrumental, a clean
  mix or a mono mix of one recording are near-alike prints at one length.
  `content.fold_copy_twins` folds two owned tracks when a file of each is
  within 2 s of the other's length, their own prints are one material
  (`material.same_material`), and a word says they are the same thing:
  MusicBrainz's — a file of each bound to one recording, on any albums
  (`track_mbids` keys the recording: two tracks of one recording could
  never both hold it) — or the album's — one position of two copies of one
  album, their titles alike once folded (accents, and a classical work
  prefix on one side: "Section I" / "Music for 18 Musicians: Section I").
  A remaster whose print differs stays apart though MusicBrainz keeps one
  recording (14 such pairs in copies of one album on the master); a track
  with no print of its own waits, and the sonic pass that gives it one
  folds it; a group that would put two positions of one copy on one track,
  or one title at two places (an album's second "Pulses" and a
  compilation's first), is left as it is — the occurrence would undo it. The keeper (`content._keeper`, shared with the credit
  fold): the title the recording's MusicBrainz name is, else the smallest
  uuid. The release's step on a copy of the master (2026-11-26): 116
  tracks folded (348 pairs, 231 kept apart), the box's closing Pulses after
  its split is analysed and bound again. The whole start took 181.5 s
  there — 197 files of 80 copies moved to their places, 46 481 slots of
  8 567 albums onto 40 956 new tracks, 49 comma tracks derived again — and
  a second start changed nothing. The case that showed it was a binding error too: the album's
  copy had five positions bound outside its own release (two concerts'
  recordings, an educational excerpt) — BACKLOG B-165.
  Retired 2026-12-02 (CANON-SYNC-1), with the keeper: a file's track id
  is a function of the file and MusicBrainz alone, so two copies are one
  track where they read one identity (`canon.occurrence.file_identity`,
  its title the bound recording's name where the words agree — since
  2026-12-04), never by a fold a node holding one copy could not make.
- **Nothing new travels.** The pull and carry match a record on its uuid
  and its recording; a split or folded track's records travel under its
  new uuid, which a node that has not updated does not hold, and the
  recording round refuses the closing Pulses' material under the first's
  uuid. `MATCHER_VERSION` stays 2: the matcher's choices do not change; a
  binding follows a renamed or folded track by `ON UPDATE CASCADE`, and a
  moved file's as above.

### Each notice in its own domain (2026-11-27)

The rows of 2026-09-13 were never filtered: every domain's notice since —
a disk plugged in, "Updated to 0.2.20", HQPlayer's refusals, the
providers, wrong passwords — stood among Sync & P2P's rows, a second
channel beside the toasts (the owner's shots on the box, 2026-11-26). And
the timed toast of a lasting condition was the gap the rows filled: the
evening's "not connected" toast stood 9 s, unseen from the other room.

- **The domain is one field, named where the notice is derived**
  (`_notice_items`); the page keeps the domain → screen map, never a key
  list. MusicBrainz's cooldown is the network's (it confirms other nodes'
  slices); Last.fm's and Deezer's are the background enrichment's.
- **A state lives on its own screen; its toast lasts while it does.**
  Fifteen states already had their screen; eight gained one (the
  enrichment line's pauses in place of "Idle", an unread disk in Settings ›
  Library, the media tools under Analyse library, the stream providers on
  the Streaming library, the Benchmark's marks with their Leave), each
  drawn from the channel itself, not derived again.
- **A report's seen moved from the visit to its toast.** With the rows gone
  the visit could no longer be the seen; the close is, on every page, and an
  unseen report is the one thing the connect-time snapshot toasts. One
  statement merges the seen map, so two pages closing two reports keep both.
- **The trail lights for two states alone** (`update`, `support_request`):
  the ones a page opened after their onset would never tell. Network lines
  need no attention, so they light nothing.
- **The other surfaces against the one design**: dialogs for what merely
  happened became toasts (a sign-out everywhere, a scan refused, a send or
  delete that failed, an agent's install), form results moved under their
  button (Add device, a pasted sign-in code), a chip that cannot act is drawn
  disabled instead of a dialog at the tap, and Friends' hint line lost the
  timer that put its text back.

### A model stays as long as its work (2026-11-28)

The owner's idea for the Pi master, which analyses nothing and rarely
searches by sound: "AI models on this machine" gains a second choice, kept
in memory or loaded when needed (`compute.models_kept`, Settings › This
node › "Models in memory"; MODELS-ON-DEMAND-1, measured on the development
machine, a laptop with an RTX 4090).

- **A model is held by the work that uses it, and its last hold's end gives
  it back** (`model_cache.Hold`, `held`): a query from before its SQL's
  assembly to its rows; a page's search session from its word (an AI scope
  on a page the person sees) to the next word or its connection's end; the
  assistant's turns to the last one's end; the analysis run's halves; the
  background text half's drain, up to a seam it waits at while HQPlayer
  plays here (LISTEN-YIELD-1: the wait is as long as the listening, and the
  next text half takes the encoder again — once per listening, a pause
  and a play again included, its give-back in HQPlayer's first seconds: the
  trade taken over an evening's 2 GB); the stream enrichers' queues. A
  person's analysis run waits at the same seams (since LISTEN-YIELD-1); until
  2026-12-01 it kept its models through the wait, its generators holding
  their own references (MODELS-ON-DEMAND-1 §10; parted since MODELS-RUN-1,
  below). Every end is
  an event the work already has — no idle bound, and the stream enricher's
  600 s timer went for its queue's drain. A literal "no query in flight"
  would have given the model back between two keystrokes.
- **Given back means the memory too.** The wrappers and the module cache
  dropped under the factory lock, the accelerator's free blocks and the C
  library's free heap returned (`malloc_trim`): without the trim a
  given-back MADLAD kept 3.3 of its 6.2 GB and the tagger on a CPU all of
  its 1 GB. The same trim after every load returns the 2.3 GiB MADLAD's
  load leaves, so full's kept set fell from 6.9 to 4.6 GB. Five
  load/give-back cycles left nothing behind (expandable_segments): the old
  fear of fragmentation that kept every model for the process's life no
  longer held.
- **The load lock is a construction's alone** (since 2026-12-05,
  ANALYSIS-LANE-1, B-22). `model_cache._factory_lock` keeps two
  transformers loads from running together; it was held for a search
  wrapper's whole factory — MADLAD's 3 GB download on a node's first
  search, its conversion as the fallback, its warm-up at every start — and
  a pass whose load came meanwhile waited for all of it holding the
  accelerator's lane. What a load reads is now fetched first —
  `model_cache.fetch` and the PaSST checkpoint one fetch of a name at a time
  (a second caller waits for its event), `translation.ensure_ct2_model`
  inside the translator's own single-flight load —, the translator warms up
  after, and the lock is held around the construction alone (in a
  conversion, around the source's load). A wrapper's load holds
  its model instead, so no give-back meets it before its wrapper is in.
- **The default is the profile's**: kept on full and standard, whose card is
  the models'; when needed on lite. The choice applies at once and removes
  nothing stored. A warming Discovery search runs again by itself when its
  model is in (B-173), and the assistant's search waits for its load.

### The Output scan says itself (2026-12-01)

The owner, on the master's first day on the Pi, opened Audio output to play
to a phone and saw no renderer: the KANN was off and the phone, its screen
off, answered no search. The scan the opening started said nothing, and "No
renderers found yet" read the same before it, during it and after it found
nothing (B-222, OUTPUT-SCAN-1).

- **The scan is a state the node says, its course events.** `scan_said()`
  (`routers/player.py`) is the whole state — the scan under way (its phase,
  the addresses asked of the total, how many answered, the /24s and the
  tailnet's peers it covers) and the last one's end (when, what it covered,
  what it found, or that it failed) — replaced at each change and told on
  the Library's words by name (`outputs`): a screen's word rides the page's
  stream, never one of its own (B-218, B-224). The count is told at each step of
  `_SCAN_STEPS` and at each answer — coalesced by count, no timer. GET
  `/outputs` carries the same, so a page opened mid-scan or woken draws it;
  the page keeps the newest by `(boot, seq)`.
- **A device appears at the scan's end, not as it is described.** The
  descriptions are read together after the sweep, so drawing them as they
  come would gain a second or two, and rows drawn then could be taken back
  at the end: the UDN-claim rule decides an address only once every answer
  for that UDN is in, and an HQPlayer's own renderer is dropped only once
  the sweep has heard every HQPlayer. The count says "N answered" while the
  list waits.
- **A known device the last scan did not reach stays, dimmed, "not
  answering now"** — a renderer an earlier scan in this process found,
  pinned or chosen; a registered HQPlayer. The discovered set keeps the
  `_UNREACHED_KEPT` (32) most lately reached of those the last scan missed
  (Forget or a restart takes one out sooner: a renderer whose UDN changes
  must not add a row at every scan); `_dlna_reached` and `_hqp_scanned` say
  what the last scan reached, an address added by hand counting as reached.
  For that to be true on a node behind the docker bridge — which passes no
  SSDP reply from an ephemeral port — the scan also asks every address it
  remembers a renderer at directly (its description, as the attach would):
  a renderer there is answering whether or not its search answer arrived.
  One the node holds (pinned, or the output) within the whole 5 s — a KANN
  in Wi-Fi power-save wakes its radio seconds after the first packet; one an
  earlier scan alone found within 2 s, so a sleeping phone holds no scan.
  Within the bounds the answers on known hosts and each known renderer's
  last address go first, the older addresses last: neither a flood of
  answers nor a pile of old addresses pushes the other out.

## Known Gotchas

- **The Docker image took the node's secrets.** `./backend` is the build
  context of both backend Dockerfiles and, bind-mounted, the running
  container's `/app`, and both copy the whole context (`COPY . .`); the
  `.dockerignore` at the repository root named `data/`, but no build read
  it. So every `docker compose build` put into an image layer what the node
  keeps under `backend/`: in `data/` the backend's node key, the API secret
  (at its old place, and in the identity directory wherever compose mounts
  nothing over it) and, likewise, the peer surface's TLS key; the MCP
  configs with the database password; a `.env` where one existed. Since
  2026-10-17 `backend/.dockerignore` keeps them out; the container never
  ran the image's copy (compose mounts `./backend` over `/app`), so nothing
  at runtime changed. An image or build cache from before still holds them:
  rebuild, then `docker image prune` and `docker builder prune`.

- **A Docker stop never reached the backend's shutdown.** Two things,
  measured 2026-10-03: uvicorn waits for open connections before the
  lifespan's shutdown, with no limit unless given one, and the Web UI's
  event streams never close on their own; and Docker 29 sends SIGKILL ~3 s
  after SIGTERM to a container without a stop timeout (`docker stop`,
  `docker restart` alike — not the 10 s the code assumed). So every stop
  ended in exit 137 with the shutdown unrun — a benchmark run's
  put-back of the owner's HQPlayer was left to the next start's recovery.
  The launcher already passed `--timeout-graceful-shutdown 5`; the Docker
  entrypoint now gives open requests 2 s, the peer surface 1 s
  (`main._PEER_GRACE_S` — uvicorn hands SIGTERM to the server that captured
  it last, the peer surface started inside the main app's lifespan, which
  passes it on only once stopped: a launcher's wake stream to the master
  held it forever), and the compose files give the stop 10 s
  (`stop_grace_period`, after `docker compose up -d`). Measured 2026-10-04:
  the shutdown now starts 2–3 s in; the benchmark's put-back, first in it,
  is done in a second, and the steps after it (DHT, walks, models — none
  of them logs) still ran past 10 s. Since 2026-12-05 (B-155) nothing
  after the lifespan waits on the network: the process's exit joins every
  worker thread, and the LISTEN waits (a 5 s select each), a peer exchange
  in flight (up to a pull's five minutes, its connect unwatched) and the
  DHT stop's save each held it — now each ends with the stop (a wake of its
  own, `api_client.end_peer_exchanges`, a daemon thread), and the mailbox's
  close waits for no answer. A stop with nothing in flight takes 1.3 s from
  SIGTERM (2.6–2.9 s before, on a lab node); the bounds sum to about
  thirteen — the lifespan's longest wait a router that never answers the
  removal of the node's mapping (miniupnpc's own 3 s connect and 5 s
  answer), beside the DHT's save and the other stops, after steps that end
  within a second — and the compose files give fifteen. A LAN warm-up probe
  is a peer exchange the stop ends too.
- **A signal is said before the end** (2026-10-21). The launcher had no
  handler at all, so SIGTERM and SIGHUP ended it at Python's default —
  nothing in launcher.log, the backend and PostgreSQL left running — and
  the backend's uvicorn handles SIGINT and SIGTERM without naming either
  and no SIGHUP, so a closed terminal ended it with no word and no lifespan
  shutdown. A stop found later only in the OS's own log (a SIGKILL, which
  nothing can log) looked the same. Now the launcher says SIGTERM, SIGHUP
  or SIGINT and quits as Quit does (`utils.watch_signals`); the same
  interrupt or termination again ends it at once, the backend left to the
  next start to clear. A hangup never does — a closed terminal sends two,
  its shell's and the kernel's — nor does another signal meanwhile:
  systemd's SIGTERM and SIGHUP arrive together, and the one CPython runs
  first, by number SIGHUP, is the one said. On Windows the console's
  Ctrl+C, Ctrl+Break and close do the same when it has a console, the
  close stopping the services at once as a session's end does. The
  backend's servers (`serving.Server`: the Docker entrypoint's, the
  launcher's, the peer surface; not the development reload mode) say the
  signal that stops them, a hangup stops them as SIGTERM does, and a
  signal while they stop changes nothing — a session's end signals each of
  its processes, and the launcher's own SIGINT, sent once its goodbyes
  were said, made uvicorn force its exit and skip the lifespan's shutdown;
  the launcher also takes the stop for its own the moment it begins to
  quit, or to relaunch after an update, so the backend's earlier end is no
  crash to report and restart. The launcher's backend and its backup jobs
  run in sessions of their own: a terminal's signal no longer reaches them,
  and one ignored at the launcher's start, nohup's hangup, stays ignored.
  The Docker entrypoint
  hears a stop once its imports are done (PID 1 has no default action for
  SIGTERM, so the wait for the database ignored one until the SIGKILL; the
  shell entrypoint before Python, the imports' first tenth of a second and
  the two milliseconds between the wait and the server's own handlers still
  drop one) and builds its server itself: `uvicorn.run` imported the app
  before the server held the signals. Tested on Linux with real processes
  and signals — the launcher's watch, the server, the entrypoint's and the
  launcher's backend's own `main()` with a fake app, and the service
  manager taking a backend's end once the quit began for none; the
  launcher's Tk paths (its quit, a relaunch's) hold by construction, macOS
  takes the same POSIX path, and the Windows console path is untested.
- **The orphan sweep never fails a start** (2026-10-25). Before each
  backend start the launcher stops what a previous session left on the
  web port, reading every process's sockets
  (`service_manager._kill_orphan_on_port`). On a Mac every start failed
  with `RuntimeError: proc_pidinfo(PROC_PIDLISTFDS) 2/2 syscall failed`:
  psutil 7.2.2 on macOS 27 raises it, on every read, for Xcode's
  DTServiceHub — a live process of the user's whose descriptors the kernel
  will not list — and the sweep passed over only NoSuchProcess and
  AccessDenied. Read on that Mac the same day: a zombie raises
  ZombieProcess (a NoSuchProcess), a process exiting under the read
  NoSuchProcess and then ZombieProcess, the user's setuid `login`
  processes AccessDenied. Now whatever psutil raises for one process — a
  RuntimeError and an OSError among it, and a Process that cannot be made
  — means "not this one" (on Linux a zombie raises AccessDenied: its
  `/proc/<pid>/fd` is root's once it has no memory); the orphan's name is
  read for the log line alone; an orphan backend is given the stop's whole
  time; an orphan that cannot be stopped (another user's service, which
  Windows lists with the rest because its sockets come from the system's
  table, not the process; one that outlives its kill; an errno psutil
  passes on) is said and left to the backend's bind; one killed is waited
  for; a process table that cannot be read, or a sweep that read no
  process but pid 0 and the launcher itself, says so once.
- **The backend's stop fits the launcher's wait** (2026-10-25). On that
  Mac the stop before the failed start took the launcher's whole 10 s and
  ended in its kill: uvicorn waited out its 5 s grace on the Web UI's two
  open event streams, then cancelled them (a traceback each in
  backend.log), and the lifespan's shutdown took five more — four LISTEN
  threads, joined one after another, each saw its stop flag only at its
  1–5 s select timeout. The launcher's backend command and its own stop,
  run on Linux with two streams open: 8.9–10.0 s in five runs, every
  stream cut short. Now the event streams end as a server's stop begins
  (`serving.EventStream`, ended by `serving.Server.shutdown`), each a
  completed response the client reconnects to — a chat generation's
  stream too, whose queue was waited on in a worker thread for up to its
  15 s keepalive; the seven LISTEN loops are one `db_pool.Listener`,
  blocked on its connection and on a wake socket its stop closes; and the
  lifespan's waits run side by side (a benchmark putting HQPlayer back,
  the notary's stamp, a gear research call). The same five runs: 0.72–0.83
  s, every stream complete within 0.1 s. The launcher's backend gives open
  requests 2 s, as Docker does, and the launcher still waits 10 s: the
  backend's shutdown is bounded below it, its longest wait the
  benchmark's 6 s. Not bounded is the process's exit after it, which
  waits for work still on its threads (a model a restart caught loading;
  on a Docker node, the walk's and the slice cycles' LISTEN selects, up to
  5 s): there the kill stays the bound. After the backend has ended, the
  launcher stops what it left running — a decode, an agent's call, which
  held the old wait for the whole tree — and waits for each process it
  kills, the macOS sleep hold's caffeinate included. A client that knows a
  stream's end by its own words takes a close before them for a drop: the
  chat's reply ends at its `done`, and a reply a stop cut short goes to
  the reattach (the run gone, the messages say whether it was kept). The
  listener's handlers fail on their own — a database error in one is said
  with its traceback, its connection kept; the reconnect's sweep, which
  makes the connect whole, is made again on a new connection — and it
  waits through the selectors module, as every wait on HQPlayer does:
  `select.select` refuses a descriptor past 1023.

- **A range past the end is 416, never the whole file.** HQPlayer resumes
  a stream cut short with `Range: bytes=<offset>-` and appends what comes
  back. The media proxy answered an offset at the file's end with 200 and
  the whole file, so HQPlayer took it again and again — "Stream of size
  168968256 terminated at 12067029", "End of track at 1722.32/120" — and
  its output engine did not start again until a restart (Embedded 6.2.3,
  2026-10-03; the benchmark recorded a 10-minute "unstarted" for a light
  filter). One `parse_byte_range` (`streaming/proxy.py`) answers the media
  proxy's files and preview buffers and the browser output's media route:
  416 with `Content-Range: bytes */<size>` past the end, `bytes=-N` the
  last N.

- **Docker restores containers in no order, and a failed restore is final.**
  After a WSL restart Docker Desktop brings `restart: unless-stopped`
  containers back within seconds, before the distro's bind mounts exist and
  without the `depends_on` ordering `compose up` honours. On 2026-09-22
  postgres failed to start on its `001_initial.sql` mount and stayed down —
  the restart manager retries only a container that died after running —
  while the backend came up on its own, swallowed the failed DB check, timed
  out four more DB steps and died 25 s later on the first unguarded query,
  five times, until a human pressed start; `mb_backend` meanwhile had bound
  the HTTP API at import because its connection failed, and stayed there
  until a slice import called `refresh()`. Two rules came out of it: the
  process that launches uvicorn waits for postgres first (`entrypoint.py` in
  Docker, `service_manager._wait_for_postgres` in the launcher) and the
  lifespan treats the database as a precondition, never a step to log
  around — a connection failure propagates, only a missing table means
  "fresh install"; and the postgres container owns no bind mount from the
  checkout — the runner builds the schema on an empty database (rehearsed:
  20 files, 110 tables, 0.5 s), so `docker-entrypoint-initdb.d` did the same
  work a second time and was the only thing tying postgres to the distro's
  filesystem.
- **Loopback targets are addresses, never `localhost`.** Windows resolves the
  name to `::1` first, and every listener the launcher runs is IPv4-only (the
  bundled PostgreSQL on 127.0.0.1, uvicorn on 0.0.0.0, the media proxy), so a
  fresh connection first waits out a REFUSED IPv6 attempt — measured 2.05 s
  per connect on the launcher stand, 15 ms by address (2026-09-17). Three
  things turned that into the Web UI stalling in 2-second steps on every
  screen load: the psycopg2 pool keeps only `minconn` idle connections and
  closes the rest on `putconn`, so a burst opened a fresh server backend per
  request; the HMAC middleware read the token epoch from the DB on the event
  loop for EVERY request, so one slow connect froze the whole server, in-memory
  endpoints included; and `/health` opened its own connection inline. Docker
  never saw it — `sautium-postgres` resolves to one IPv4 address. The rules
  that came out of it: the launcher names loopback by
  `config_manager.LOOPBACK` (env, DSN, MCP config, db_init); nothing on the
  event loop touches psycopg2 (the epoch is a process cache primed at startup,
  health goes through the pool in a thread); the pool keeps eight idle
  connections. Chrome's own `localhost` handling was not measured.
- **A dead SSE socket is silent, and painting its death is a UI lie.** Two
  distinct failure modes, both hit by phones: (1) a socket that dies without
  a FIN leaves `reader.read()` pending forever — every backend generator
  keepalives at 15-20s, so `sseStream` (auth.js) cancels the reader after
  45s of byte-level silence and reconnects. That check alone left a page
  back from a short trip away on its old state, with nothing said, for what
  remained of the 45 s counted from its last byte before it left (B-81,
  measured 2026-11-15: 20–30 s after a 20 s trip). Since 2026-11-15 the
  page's return is an event (`sautium:wake`, auth.js — hidden, frozen or
  bfcached, then shown): every stream re-opens on it with a fresh
  signature (but the renderer's channel, below), and its connect-time
  snapshot is the re-read; the grace below is counted from the return. A status chain waiting on a playlist read
  that a dead socket never answers is let go by the next connection's
  `hello`. A read the browser held past the replay window is signed again
  once; a change is never sent again (a transport tap is said to have come
  too late). The browser renderer's command channel is a claim on the
  output, not a read, so it does not re-open on a return: its dead socket is
  still found by the idle check (a channel that resumes instead of claiming
  is a design still to make). (2) A
  transport error says nothing about playback — the music keeps playing on
  the renderer — so player.js holds the last known state for a 10s grace
  before dispatching `disconnected` (mp.update treats that state as
  "nothing playing" and hides the bar). A successful reconnect always
  delivers a status message (the stream pushes current status on connect),
  which cancels the pending paint — so the paint fires only when the link
  has genuinely been down the whole window.
- **`SetThreadExecutionState` is per-thread and dies with its thread.** The
  Windows sleep inhibition (`utils.keep_awake`) therefore parks a dedicated
  thread for the length of the hold; firing it from whichever worker called
  `start_all` would have evaporated the moment that worker returned —
  measured: after a thread that set ES_SYSTEM_REQUIRED exits, the flag is gone
  from the caller's state. macOS has the opposite shape: `caffeinate -w <pid>`
  outlives us on purpose and lifts on a hard kill. Use `-i`, never `-s`: `-s`
  is scoped to AC power by macOS, and a charge limiter (AlDente and friends)
  discharges the battery while the charger is plugged in — the system then
  reports battery power and the assertion silently stops applying, which is
  the worst possible failure direction. Neither API blocks deliberate sleep,
  and neither takes a display assertion.
- **A browser plays what a gesture allowed, not what the server asked for.**
  Media elements are activated by a `play()` inside a user gesture; ours
  arrives seconds later over SSE, after the provider fetch. So the first
  track of a fresh browser profile is refused, the renderer reports paused,
  and the tracker files a 0% skip for a track nobody heard — then a manual
  tap fixes it permanently (the element stays activated, and the browser's
  per-origin engagement score keeps growing). It is a first-impression bug by
  construction: it cannot be reproduced once it has been hit, only on a fresh
  profile. `maybeClaimRenderer()` therefore spends the gesture on a 45-byte
  silent clip; transport handlers ignore events while that clip is the src.
- **An `Image()` preload cannot be cancelled; an `<img>` src assignment
  cancels itself.** The mini-player preloads covers through a detached
  `Image()` so a 404 leaves the gradient placeholder standing — but nothing
  aborts that probe when the track changes, so a slow one (phantom art comes
  from an outside host, and a CAA 404 sends the chain on to a second URL)
  lands later and paints the previous cover over the new track. It carries a
  generation now. The Now Playing sheet paints into a real `<img>`, where
  assigning `src` aborts the load in flight — same task, no race, and the
  difference is the reason one of them needed fixing.
- **Closing a response another thread is reading waits for that read.**
  `ApiClient.close_streams()` closed each SSE response from the Tk thread
  while its reader sat in `readline()`; `BufferedReader.close()` takes the
  buffer lock the blocked read holds, so the close returned only with the
  server's next keepalive — 1.6 to 15.5 s of a frozen launcher window
  (macOS logged "slow hid response") on every Quit and before every update
  relaunch (2026-09-25). The reader now takes a duplicate of its socket when
  it connects (`_read_breaker`) and `close_streams()` only `shutdown()`s
  that: the read ends at once and the reader closes its own response.
- **Quit is final, for the window and for the services.** The launcher starts
  services from several threads — a scan's backend restart, settings being
  applied, a restore, an update, the start sequence, P2P's own start — and a
  quit that merely stopped them could be followed by one of those starting
  them again, leaving a backend analysing the library and holding its port
  behind a closed window; the window also stayed clickable through the stop
  (2026-09-25). `ServiceManager.close()` sets a flag under the lock every
  start spawns under, so a start caught mid-spawn is stopped by it and none
  begins after (`reopen()` only for a failed update relaunch); P2P's start
  and the quit's P2P stop share a lock the same way. The window goes under a
  cover, its dialogs close, the tray icon goes, a second Quit is the same
  quit, and a Quit during an update beats the update's relaunch.
- **iOS 27 WebKit reloads a fragment navigation on an IP-addressed http
  origin (2026-09-25).** On `http://192.168.x.x:<port>` — how a phone
  reaches a node — `location.hash = '#x'` commits the same-document
  navigation and then loads the same URL again as a new document in a new
  process: `history.length` grows by two and the old page gets no
  `pagehide`. Back lands on the old document's entry of the same URL, so it
  reloads the screen instead of leaving it: More › Profile could not be left
  in Chrome on an iPhone. Measured in the iOS 27 simulator's Safari on a bare
  page from `python -m http.server`: the same server under its `.local`
  name, `127.0.0.1`, `localhost` and https pages were unaffected, and
  `pushState`, `replaceState` and traversals between pushed entries stayed
  same-document. The router pushes with `pushState` and renders on
  `popstate` (`navigate()` in `app-shell.js`); nothing in the app assigns
  `location.hash` or navigates through an `<a href="#…">`.
- **A name is not an identity — Deezer ranks namesakes by nothing useful.**
  `search/artist?q=vangelis` returns three artists called exactly "Vangelis",
  and the one it puts FIRST has one album and 20 followers while the composer
  has 68 and 209k — so `limit=1` put a stranger's face on the artist page.
  Artist-photo lookup now sends the album titles we credit to the artist and
  keeps the candidate whose catalogue matches most of them; followers only
  break a tie nothing else could. The titles must be CANONICAL to be worth
  sending: our rows are editions, and seven of them are one record ("Blade
  Runner (Esper Edition MK2)", "(Trilogy, 25th Anniversary)", "(Deck Art-765
  Limited Edition)"…) under names no catalogue carries — so the context
  collapses to the release group (`albums.musicbrainz_id` IS the RG id) and
  sends the group's shortest title. Matching still strips edition baggage
  from BOTH sides: Deezer has its own ("Blade Runner (Music From The Original
  Soundtrack)"), so plain containment fails in both directions. Deezer's advanced query
  `artist:"X" album:"Y"` looks like the shortcut and is a trap: it answers
  with other artists' COVERS of that album (John Beal for "Vangelis / Blade
  Runner"), trading a wrong namesake for an outright wrong artist. Photos are
  pinned once and never re-resolved, so anything resolved before this stays
  wrong until its `artists.photo_cover_id` is cleared.
- **Content hashing dedups files, not refetches.** `covers` keys on a BLAKE2
  of the bytes, which is exact for a file on disk and useless for anything
  pulled over a CDN: Deezer re-encodes on the fly, so the same artist photo
  arrived at 194,650 bytes and then 196,274 — a new row per refetch, the
  previous one orphaned, and nothing collects orphans. One pass over the
  library left 1,560 of them (153 MB). The perceptual hash is identical
  across that re-encode (the column and its index already existed; nothing
  queried them), so ingest now dedups on `(perceptual_hash, source_path)` —
  scoped to one asset so a refetch collapses while two different images that
  happen to hash alike, as album editions differing by a sticker can, stay
  apart.
- **A credential has to name what it grants access to.** The device token was
  `HMAC(secret, "sautium-device:v1:{epoch}")` — and neither input belonged to
  the node. The secret lived in `backend/data/` INSIDE the checkout (on the
  mac test node it was dated May 3 while the node's data dir was minted that
  morning), and the epoch lives in the node's own database, so a fresh node
  reset it. Delete a node, create another — new account, new identity, new
  database — and every browser paired with the old one authenticated against
  the new one on a page refresh. The same file also served BOTH nodes on this
  machine, since compose bind-mounts `./backend` into the container; only
  mismatched epochs kept their tokens apart, by luck. Now the node's public
  key is part of the derivation and the secret sits beside the identity
  (`<p2p_identity_dir>/.api_secret`), which every runtime already treats as
  node state and every uninstall already deletes. Readers: `main`,
  `media_urls`, `desktop/api_client`, `mcp/assistant_server` — the MCP one is
  easy to miss and breaks the AI assistant silently.
- **libtorrent 2.1+ `peers()`** returns `(ip, port)` tuples, not objects with
  `.address()/.port()`. Compat handling in `dht_service.py`.
- **libtorrent DHT alerts** require `alert_mask += dht_operation_notification`
  — without this flag `dht_get_peers_alert` is silently not generated.
- **libtorrent `dht_announce()`** in 2.0.11 Python bindings takes 3 args
  (sha1, port, flags=0) — flags parameter is required.
- **libtorrent on Windows** carries its own OpenSSL from the 2.0.13 wheel on;
  2.0.11's wanted OpenSSL 1.1 DLLs from the system, which the launcher used to
  copy in from whatever folder held a file of that name. Since 2026-11-02 the
  floor is past it (`desktop/requirements.txt`) and nothing is copied: the
  launcher installs no package and no DLL of its own at run time — every one
  comes from the requirements the bootstrap installs.
- **`regexp_count`** needs double-escaped word boundaries in Python strings
  (`\\yword\\y`) but single-escape in raw SQL files (`\yword\y`).
- **Bulk COPY into indexed tables is the slow path.** The MB dump loader
  drops every index + PK/UNIQUE constraint before each table's COPY and
  rebuilds after (sorted build ≫ per-row maintenance; the trigram GINs are
  the worst offenders). The drop, TRUNCATE and COPY share one transaction,
  so `wal_level=minimal` (set in docker-compose + launcher db_init) skips
  WAL for the bulk write and a failed COPY rolls back with the indexes; a
  DDL snapshot next to the archive makes a crash during the rebuild
  recoverable. Rebuild sets `maintenance_work_mem=1GB` +
  `max_parallel_maintenance_workers=4` per statement via SET LOCAL.
- **PostgreSQL ENUM type changes** require drop default → drop constraint →
  `ALTER TYPE USING col::new_type` → set default. Straight `ALTER TYPE` fails.
- **yt-dlp is a perishable dependency.** YouTube changes its side every few
  weeks; upstream's *stable* channel lags at times (2026-08-18: every
  download 403'd on stable 2026.07.04 — the android_vr client was killed —
  while nightly already carried the fix). Every runtime refreshes it from ONE
  place — `streaming/service.py:ytdlp_refresh_loop`, which every runtime gets
  because every runtime runs this backend: at start, once a day after that,
  and on demand when a download fails the way a stale build fails (403 /
  signature — narrow on purpose, one pass per 6 h while a build works or a
  release's install has failed, a request inside that gap answered as it
  ends).
  Start-only refreshes were not enough: a node runs `restart: unless-stopped`
  for weeks. Until 2026-11-02 a pass ran `pip install -U --pre
  "yt-dlp[default]"` — the NIGHTLY channel, unpinned and unchecked — into the
  backend's own interpreter, which also let pip move requests, urllib3,
  certifi and the rest under the running backend. Since then a pass installs
  yt-dlp's latest STABLE release as upstream builds it for the platform (the
  ONEDIR zip: its own Python, its dependencies and yt-dlp-ejs inside, no
  unpacking per run), only once the release's SHA2-256SUMS verifies against
  yt-dlp's release key (pinned in `streaming/ytdlp_release.py`) and the zip
  against those sums, into the node's cache, and only once the new build
  runs and names its own release; a release older than a working build is
  refused (old releases are validly signed too), and one whose install failed
  — a build that will not start where the node keeps it — is fetched again
  after a day or when a newer one is out, not at every pass. The provider runs it with
  `--ignore-config --no-plugin-dirs --encoding utf-8` in an environment
  without the node's credentials, as the node's user. Stable over nightly is the trade for a
  signed build: a YouTube change can take days to reach stable. The ONEDIR
  zip reports variant `win_exe`, so its own updater (`-U`, never run here)
  would replace it with the onefile, whose 0.95 s unpack per run is why the
  Windows exe was dropped once. **deno** ships as the sandboxed JS runtime for
  the player-challenge solver — the runtime-less extraction path is
  deprecated upstream and is the one that breaks. A node with a working
  lossless plugin masks a dead YouTube provider: grep the log for `preview
  fetch failed … via youtube`.
- **Time to first sound is not dominated by the network.** Measured on the
  Windows launcher, 4.5-min YouTube track: 6.1 s before, 2.6 s after, and only
  ~1.5 s of that was ever transfer. The rest was a resolve pass repeated
  because the album page threw its result away (see `_chain_cache`), a
  PyInstaller onefile unpacking itself on every yt-dlp invocation, and a
  single YouTube connection shaped well below the link (`formats=dashy` +
  concurrent fragments, byte-identical output). What remains is structural:
  the provider downloads and transcodes a whole track before the proxy serves
  a byte. Below ~2.5 s means a progressive pipeline (yt-dlp → ffmpeg → proxy
  with a growing buffer), which the HTTP layer, the pre-buffer policy and the
  CLAP hook are all written against. HQPlayer's side of it is known since
  2026-11-29: told no `Content-Length` it reads a stream in one request to
  the connection's end, and cannot seek in it — and since 2026-12-01 a stream
  shorter than its buffer for the format (5 s of a FLAC's PCM) is told its
  length: a progressive pipeline must know its stream's size, or have read
  that far, before it answers (docs/HQPLAYER_INTEGRATION.md, "Streams go
  under the stream contract").
- **A BYO plugin's fetch tool writes its tracebacks to STDOUT.** Every failure
  on the Windows launcher surfaced as a bare `rc=1`; the lossless plugin now
  runs its tool with a per-process config and reads stdout for the real error.

---

### The node waits while HQPlayer plays on its machine (2026-11-28)

The master, started again beside HQPlayer Desktop after three days down, took
the listening machine's headroom: the backend at ~74 % CPU, PostgreSQL at
~125 %, the WSL VM at 16.3 GB (~11 GB of it the database's page cache) and
Windows with 0.7 GB free (B-175). The reading behind it (LISTEN-YIELD-1 §1):
485 GB of block reads in six hours, the walk planning over 3.4 M tracks every
few minutes for a network of one, the bio step's backlog, the canon. Turning
Background enrichment off took the node to ~1 %.

- **One switch, set by the party that knows.** `load_meter.listening` is
  whether HQPlayer plays on this machine: the PlaybackManager sets it on every
  status it says (`_push_status`, `_listening_here`) — HQPlayer here playing,
  starting a track or building its filters (it says neither as a state), or
  lent to a job that plays through it; paused, stopped, gone, an HQPlayer on
  another machine (its DSP on its own CPU), the browser, DLNA and the built-in
  player are not (the owner, 2026-11-28: the built-in player joins at a
  reported glitch or with a native output on small boards — one condition).
  "This machine" is `_stream_mode`'s own-address test, the one
  `has_own_library` reads. It replaced the load meter's 2 s probe of "any
  output playing" and the 30 s lease: every reader of "playing" — the text
  half, the miner, the DHT pace, the gate's headroom, the backup — reads the
  one definition.
- **A pass waits at its item boundary, never inside one.** `hold()` (a
  thread) and `hold_async()` (a task) return at once while nothing plays and
  otherwise wait on the switch's condition with no timeout; the falling edge
  wakes them. A boundary is between two items with no transaction open and no
  lock another party needs: the canon holds before `algo_canon` (inside it the
  wait would hold the canon's lock and the dump's across the listen), the
  scrobble canon before its pass lock (an import session waits on it), a dump
  job before it begins (its load lock is the one the slice server reads — and,
  since DUMP-NIGHT-1, between its items too: past the first COPY under that
  lock, which a half-loaded dump needs held; the downloads before it), the
  analysis run at its batch seam (it keeps the accelerator lane; whatever else
  takes the lane waits the same). An item in flight when the play begins runs
  to its end — the latency from Play to a quiet node is the longest item.
- **No resume delay.** A pause between two albums resumes the passes for its
  seconds, each at most one item into the next play; a delay would be a timer
  guessing the person's next press.
- **What never waits.** The music (the status poller, the queue, the tracker
  and scrobbles, the media proxy), the Web UI and the assistant, a person's
  Scan (`request_scan(by_person=True)`: the watcher's and the start's wait),
  an artist page's ListenBrainz request, serving peers — a peer's carry push
  included —, chat and Support, the DHT's key re-announce (how peers find the
  node).
- **Across processes: the lock that already was.** A launcher's walk and
  slice cycles run in its own process: the backend holds `PLAYBACK_LOCK_KEY`
  while the switch is on (`backup.PlaybackSignal`, moved at the edge on its own
  thread, the take blocking in the server so a waiter's moment never loses
  it) and says each move on `sautium_listening`; the launcher's
  `PlaybackLockFollower` reads it at each LISTEN (re)connect and notification
  and waits in `pg_advisory_lock_shared` for the release — or the backend's
  death, whose session takes the lock with it. Backups wait shared, none on
  another.
- **Memory.** On Docker Desktop for Windows the page cache a pass fills sits
  in the WSL VM, Windows' only when WSL hands it back, and `autoMemoryReclaim`
  does that only while the VM idles — the yield is also that precondition. A
  Linux node's cache is free memory to the kernel; what competes there is CPU
  and I/O. The cache's sources (the walk's plan, the bio step's phantom
  backlog, sequential scans of `mb_recording`) are B-176, B-178–B-180; a
  memory limit on PostgreSQL's container (a cgroup bounds its page cache) is
  measured before it is proposed.
- Said on the Sync screen's Background enrichment line, and on the analysis
  run's, a dump's and a waiting scan's progress: "Waiting while HQPlayer
  plays · resumes when it stops" (the owner's words).
- **Whoever plays through it** (2026-12-02, HQP-HERE-1, B-233). The master on
  the Pi, its output the person's phone, met a lab node's DSD256 play through
  its HQPlayer with its whole load (load 5.3, the play behind real time):
  with the output elsewhere nothing of the node read HQPlayer. Now, while the
  node drives an HQPlayer on this machine and does not play to it, that
  HQPlayer's link keeps one connection that sends `<Status subscribe="1"/>`
  and nothing after it; HQPlayer pushes a line at each change of its
  transport and about every half second while it plays (read in the lab on
  2026-10-21), and its PLAYING is the switch's second source
  (`hqplayer_here`, the switch their OR). One observer at a time: while the
  node plays to it, the output's own status says another app's play
  (`hqplayer_plays`) and no watch is held. Its word ends with a push that is
  not PLAYING, the connection's end, the DAC's leaving, or a push stream
  silent for 15 s while it said playing (a wedge the DAC's event does not
  see). A failed dial or a subscribe left unanswered is never followed by a
  dial at once (B-231's 189 connections an hour): the next comes at an event
  — the host agent's answer, the DAC's return, a pick, the link reaching
  HQPlayer — or after a pause from 15 s doubling to 5 min. A known limit:
  HQPlayer pushes nothing while it builds the filters for another app's start
  (14 s in the lab), so that build meets the load. Only the HQPlayer the
  node drives (`hqp_here.here()`): a person who wants the yield for Roon's
  plays picks that HQPlayer once.
- **No connection to an HQPlayer the node does not play to but the watch**
  (2026-12-02, HQP-HERE-1 Q10): switched away from, the link lets its request
  connection go once the Stop it owed is answered or given up (the master
  held its connection a whole evening after its output moved, HQP-STREAM-
  END-1); a look at the HQPlayer screen dials and lets go.

---

### The music's wait gives the models back on every road (2026-12-01)

LISTEN-YIELD-1 left two roads that held memory or the card through a
listening (MODELS-RUN-1: B-195, B-183): a person's "Analyse library" run kept
CLAP and AST/PaSST (or BGE-M3) through its waits, and a stream's analysis did
not wait at all — on the development machine, a laptop with an RTX 4090, it
shared the card HQPlayer's CUDA offload uses.

- **No generator keeps a model of its own.** `AudioEmbeddingGenerator`
  (`clap()`), `AudioAnalyzer.ensemble` and the three text generators' `model`
  read their module's cache at each use (a dict lookup; the load under the
  factory lock when it is empty). That cache is the one owner the give-back
  empties: ending a hold alone had freed nothing, since the generator's own
  reference kept the weights (and the residency's weak-reference check said
  so). The search wrappers are such generators too, and hold nothing either.
- **A hold lapses for the wait.** `Hold.let_go()` / `take_again()`: the
  run's `_waiting` counts its half's hold out before the wait and in after
  it. In "loaded when needed" the models go back for the listening; kept,
  nothing changes — the run reads no mode. The heavy-pass lane stays the
  run's (it is a turn, not memory). The next batch that uses a model loads
  it — 0.4–1.3 s warm, up to 3.8 s cold on the development machine
  (MODELS-ON-DEMAND-1's cycles) — and that load is no part of the batch's
  pace. That batch's load is the pass's first too (since 2026-12-01,
  PASSES-FIXES-1, RELEASE-READ-1 L2): a pass loaded its model at its start,
  so one begun while the music played loaded it only to give it back at its
  first seam's wait.
- **The batch decoded ahead goes too.** The sonic pass decodes its next
  batch while the accelerator works — up to the device's batch budget of
  audio, 58–460 MB. A wait at the seam abandons that decode (the tracks not
  yet begun are not decoded, what was is dropped) through the switch's
  per-thread `at_wait`, and the batch is decoded again after it, its
  registrations standing; that batch records no pace.
- **A stream's analysis waits on disk.** Every stream the enricher takes is
  written to `data/stream_spool/` — the bytes as fetched (the chromaprint is
  of these) and a record of what they do not say (the provider, the fetch's
  quality, the attested lengths), written last as the pair's commit, `0600`
  —, by a writer of its own: a landing's hooks run before the stream plays.
  The worker waits on the music's switch before each job and takes the
  models' hold after the wait; it lapses at the next wait. At the stop the
  spool drains oldest first, a play meanwhile met at the next job. The pair
  goes at its job's end (analysed, skipped by a gate, failed — the next
  stream tries again), and stays when the node stops first; a restart queues
  what it finds. One pair a track: a stream of a track already spooled
  replaces it only at a higher material rank. Beside the transcode cache,
  not in it: that LRU evicts what it can make again, and a spent demo listen
  cannot be fetched again. Its bound, 2 GiB (2–5 hours of streamed
  listening), is the backlog's: a stream past it is not spooled and said, as
  the trickle mode's drop was — that mode (1 running, 1 queued on lite) is
  retired, its reason (bytes queued in RAM) gone. A job whose track the canon
  rewrote meanwhile makes nothing, said. The chromaprint and the probe read
  the spool's file where it lies (since 2026-12-01, PASSES-FIXES-1; before,
  a copy of the bytes written to a temporary file — 25–60 MB of I/O a
  stream). The lyrics enricher spools nothing — its job is a track and its
  query — and only its embed waits the same way: the LRCLIB fetch runs at
  once, so the assistant's `get_lyrics` has the lyrics of a streamed track
  still playing (PASSES-FIXES-1).
- **The posture.** The spool holds a demo listen's bytes from its landing to
  its analysis, across a restart — the RAM queue held them as long before.
  It is analysis's input and nothing else (the design session, Q8): no route,
  token, proxy path or way in of the queue opens it, a test pins it, and an
  excerpt is never written.

## References

- `CLAUDE.md` — project spec, tech stack, phase definitions
- `P2P_NETWORK.md` — P2P design decisions and architecture
- `git log` — what was done, when, by whom
