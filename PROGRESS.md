# Sautium — Progress

Short design log. **Why** things are the way they are — state, numbers and
implementation details live in the code, DB and git history.

---

## Phases

| Phase | Scope | Status |
|-------|-------|--------|
| **P1** | Docker env, scanner, CLAP embeddings, audio similarity search, Claude integration | DONE |
| **P2** | Last.fm enrichment (bios, tags, similar; the album wiki fetch was removed 2026-06-09), text embeddings (BGE-M3), enhanced RAG (the RAG assistant later removed) | DONE |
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
  purpose so that a featured artist engages (the last two the first artist
  alone since 2026-12-23, B-569). So a composer lives in a table
  of its own, `track_credits`, with its own role enum and a `source` (tag or
  MusicBrainz): the gate stays in the schema, not in every reader's memory.
  `artist_id` RESTRICTs rather than cascades — every `DELETE FROM artists`
  is a sweep or a merge written against `track_artists`, and one that forgot
  the new table now fails in its test instead of losing a credit quietly.
- **A composer credit is derived from the files, like a genre count
  (2026-11-21, CREDITS-1 step 2b).** Each file row keeps the composers its
  tags name (`raw_composers`), and a track's tag credits are rewritten from
  its owned files' rows, best copy first, at every write of one of them.
  Written once at import, a second copy, a corrected tag and a moved file
  would each need a rule; derived, they are one, and a second scan is a
  no-op by construction. A track whose files are all unread or gone keeps
  its rows: the credit is of the music. The comma rules rest on the owner's
  tags: 491 comma values over 896 credits, nearly all lists of writers — so
  `, ` splits unless the node knows the whole (an artist row something
  besides a credit holds, an MB name or sort name it holds). MB rows are
  evidence however they came; their absence says nothing on a node without
  the dump, so there a two-part value whose first part is one word
  ("Debussy, Claude", "Loewe, Lerner": no shape tells them apart) stays one
  name as written — of the owner's 483 spaced comma values 12 have that
  shape (3 inverted names, 1 band, 8 lists); on a dump node MB's silence is
  evidence and such a value is a list. A list's last `&`/`and` is the list's
  joiner (2026-11-26, B-136: the master held 35 composer rows only such a
  last part named), a comma-less `X & Y` a team. COMPOSERSORT is not read
  (17 of 42 840 files carried it, each a copy of COMPOSER). When MB rows
  arrive or go, only the comma tracks that would now read otherwise are
  derived again. Known limits, accepted: a list whose whole is some
  artist's name stays whole; a list led by a band ("Earth, Wind & Fire,
  Maurice White") splits through it; on a dump node an inverted name MB
  does not know ("Ingrams, Robert Q.") splits; a band learnt later as a
  performer stays split until the next whole canon pass or a re-read; a
  description split at its commas credits its parts. COMPOSER-SORT-1
  (2026-12-14, B-130's residue): an inverted name is one name on every node
  when the node knows it turned. Of the owner's 4 996 credits rewritten in
  sort form, 2 293 forked the person before and 2 311 now land on the row
  the node holds, and no owner comma value's turned form is anyone's (0 of
  491). "Sir" and "Dame" (the only titles among 9 313 classical MusicBrainz
  sort names, beside one "Padre"; "Lord" is a surname too) and lower-case
  particles fold 56 of the 206 sort names the dump-less shape split; the
  150 left (compound surnames, "Van", "Del", "Padre") split unless the node
  knows them turned, accepted. A turn learnt later (the album artist scanned
  in a later batch) waits for the next whole canon pass or a re-read, as a
  band learnt later does. A credit keeps the artist the canon moved it to
  while its file writes the same name (track_credits.written): the album
  artist's raw-against-raw rule, so no merge table. Its limits: a new file
  writing a merged spelling on another track mints it again (the general
  spelling fork, B-438); a track whose files name both spellings keeps one
  written name at the merge; a credit the canon moved to another spelling
  before the release ("J.S. Bach" onto Johann Sebastian Bach) has no
  written name to keep, and its next re-read mints the tag's spelling (the
  master had none). `Various`, `Various Composers` and `Unknown` are no
  composer; `Traditional` and `Anonymous` stay. Nothing travels: a credit
  is an unsealed string from someone's tags, and MusicBrainz's work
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
- **The AI canon applies only its surest picks (2026-12-06, AI-CANON-2,
  B-256): reliability over coverage.** The model is now shown what a person
  would weigh: the artist's own files' albums, folder and titles with
  lengths; per candidate, its groups, an album of the copy among them and
  its recordings of the owned titles; and candidates beyond the reading's
  (a sort name, a compound name's parts). On a node fed by slices, it sees
  only MusicBrainz's answers by MBID, and a name waits for them (subject
  `ai_canon`).
  - **The name guard** also takes a pick when MusicBrainz holds the library's
    whole name for the artist (name, sort name, alias), never a path token.
  - **The first A/B** used 63 labelled names from the master, a fresh agent
    per batch, and both models. Right picks rose (Sonnet 11 → 26, Opus
    13 → 25), but Sonnet's wrong ones grew 1 → 2, both at `conf` med.
  - **The design session's word:** a run applies `conf` high only. Med is
    shown "not sure" and applied by the owner's run "including names it was
    not sure of"; low never (until 2026-12-19: AI-CANON-UNSURE-1 replaced
    that run with the AI screen's "Not sure" list, applied pick by pick).
    Under that rule:

    | applied, 63 names | Sonnet base | Sonnet new | Opus base | Opus new |
    |---|---:|---:|---:|---:|
    | right | 7 | 14 | 9 | 17 |
    | wrong | 0 | 0 | 0 | 0 |

  - **The cost of the rule:** Sonnet's right picks are 14–16 against 24–26
    with med applied; Opus' 17 against 25–26.
  - **The master's whole residue on Sonnet:** 447 names, 102 decided and
    198 files moved, 91 not sure; a sample of 40 applied picks read 40
    right.
  - **The memo:** a SKIP, a pick held back as not sure and a guarded pick
    are kept with a digest of what the model was shown (and the node's
    MusicBrainz data mark). The name is asked again only when the digest
    changes, so a run no longer pays for the same abstention twice. An
    unresolved PROPOSE on a node fed by slices is not memoed: it rested on
    an answer the digest does not hold.
  - The reading's own rules (`_ArtistReading`) were not loosened: the
    algorithm stays strict, the owner's word.
- **The album residue binds only what it is sure of (2026-12-13,
  CANON-BIND-2, B-112).** The owner's word: "Надійність краща за покриття.
  MB теж має не повне покриття. Якщо алгоритм плаває - може краще вибір
  залишити ai канонізації" (reliability is better than coverage; MB's own
  coverage is incomplete; where the algorithm wavers, leave the choice to
  the AI canon). So the rule binds only clear cases; a doubtful album is
  kept, with its reason, for an album-grain AI tier (AI-CANON-ALBUM); what
  neither is sure of stays unbound. CANON-BIND-1's replay had found the
  residue passes binding a tie between two performances arbitrarily, other
  edits a 120 s band let in, a soundtrack by a quarter of its positions.
  - **The fit is max(2 s, 2 %)**, never 2 s alone: on the master's copy 2 s
    alone moved three bound albums to another edition (a "+" reissue, a
    compilation of the same name, a vinyl rip's other group). A turntable
    scale fit (one speed factor per rip, ±3 %) was measured on the
    pre-move library and bound nothing the 2 % leg did not: not built.
  - **The margin** — a second a position and half the rival's difference —
    is the smallest that turned every wrong pick in the replay of the
    copy's 3,205 bound albums into an abstention (the closest, a
    whole-second single against a deluxe edition, 887 ms on one position).
  - **On the copy, under CANON-BIND-2's rule:** 10 binds of 516 residue
    albums, all read right; 506 abstentions; the replay 0 wrong; a second
    pass asks nothing.
  - **Another artist's position (2026-12-13, CANON-COVER-1, B-429).**
    Counting every position had left three right binds unbound: the
    soundtrack Curdled, filed under The Blazers and one of its sixteen
    songs theirs, a two-band tour sampler, a four-remix EP. A position none
    of whose primary artists is the album's now counts as covered when a
    release on which one of the artist's own recordings fits carries a
    track credited there to that position's artist, within the same fit;
    a node fed by slices checks that credit on MusicBrainz's answers (a
    soundtrack credited to Various Artists is in no artist's slice: it
    waits for the dump). Never a release reached through the others' songs
    alone. On the copy: 18 binds, all read right, the three among them; the
    replay over 3,203 bound albums 14 new binds, each the held group, one
    right bind lost to a near tie, 0 wrong.
- **The AI canon decides the albums the residue's rule could not (2026-12-14,
  AI-CANON-ALBUM, B-428).** The same word, its second half: what the rule
  abstains on with candidates in hand is the AI's; what neither is sure of
  stays unbound.
  - **The model chooses, the rule's content guards.** The model sees the
    files (title, folder, positions with lengths) and at most four groups
    the residue's own SQL found, each by its best release, and answers a
    GID or SKIP. A pick binds only if it is one of those groups as the
    files and MusicBrainz's rows stand at the bind; the fit is not
    loosened. Only `high` binds, as `'ai'`, and the binding is
    display-only: it shapes no id (the print never reads it), gives no
    recording stamp, carries no export and no carry anchor, and nothing is
    derived from it (no Cover Art Archive front, no MusicBrainz genre, no
    album credit). It shows on the discography shelf (the group is owned,
    not missing), as an edition on the artist page, in Home's
    de-duplication and Discovery's link. A deterministic tier's sure
    verdict replaces it — the cascade's, the residue's, the positional
    tier's — and nothing clears it; an identity merge keeps the other row's
    group over it, and a row it grouped whose copy is gone is never taken
    as the group's phantom (no tracklist minted off the AI's group).
  - **A judgment is never evidence.** The editions step never renames an
    `'ai'` album after its group nor folds it into a twin: the renamed
    title would corroborate the group by name in the cascade's next
    resolve and launder it into `overlap_verified`. Two copies of one
    edition may stay two rows until the cascade verifies the group itself.
    The bind writes no copy's release either: a node fed by slices
    re-checks its artist's binding on that release. Until 2026-12-14 the
    ORM's `mb_match_confidence` enum lacked `'phantom'`, `'ai'` and
    `'user'`: a scan loading an album held at one of them failed each new
    file of it (`scanner.import_metadata`); no album held one on the
    copy.
  - **An album no group fits is never asked** (`no_fit`, `no_candidate`):
    no pick would pass. Nor one its files say is still arriving, whatever
    scan took it. A fit of max(3 s, 3 %) was measured: it would
    reach 2 of the copy's 94 `no_fit` albums, both through the wrong
    group. Not built.
  - **On the copy:** 35 of the 498 abstentions can be asked
    (`weak_content` 27, `titled_group` 6, `comp_partial` 2). Sonnet bound
    13 at `high`, all read right (141 files); 5 `med` picks wait for the
    owner's run (3 right, 2 an edition MusicBrainz files apart); 17
    skipped. A second pass asks nothing. On 64 albums labelled against
    MusicBrainz (those 35, 26 the replay's, the 3 held bindings): Sonnet
    32 `high` picks and Opus 34, every one right; 0 wrong at `high` on
    both.
- **No AI verdict leaves the node, the artist tier's included (2026-12-14,
  AI-CANON-LOWS-1, B-433; the design session's answers Q1–Q7 of the same
  day).** Until then the share and the seed wrote every `artist_mbids` row,
  `'ai'` too, and an importer took it as another author's word.
  - **What is held back:** an `'ai'` artist MBID, an album credit naming
    one, this node's MusicBrainz type and gender word for an artist holding
    one, and an album no copy holds minted off one
    (`sync_queries.AI_MINTED`).
    - The word and type are read over all of an artist's links at once, so
      a wrong pick would send a wrong gender ("a fact read through a guess
      is the guess in another form").
    - The whole word and type are withheld for an artist holding an `'ai'`
      link, not re-read over its other links: `_disagrees` already holds a
      pick that contradicts another link, so the two rarely differ.
    - A word a bundle carried here still goes. A `phantom` link's facts
      still travel.
  - **The minted albums:** the discography reads every link, so an
    AI-bound artist's phantom albums are MusicBrainz's groups credited to
    him by the judgment alone. They stay in his discography here. They
    leave no share scope, no seed pick (the coverage gate excludes one) and
    no carry slot.
  - **On import:** a file's `'ai'` rows are dropped, with the credit and
    the facts. Nodes at 0.3.12 and older keep writing them, and "a file
    already shared stays as it is" means nothing is recalled, not that a
    file is taken as it comes.
  - **The carry, ListenBrainz and Last.fm:**
    - The carry's offer takes an `'ai'` anchor as none, as it takes a
      `phantom` one.
    - A ListenBrainz listen names an artist's MBID only when it is bound
      neither `'ai'` nor `phantom`: a listen is a public record under the
      owner's name, and ListenBrainz maps a name itself.
    - Last.fm is never asked by an `'ai'` MBID, because the bio's
      `is_vocalist` travels.
  - **A verification raises the link:** the cascade's verification of the
    same pair raises an `'ai'` link to `overlap_verified` (`apply_artist`,
    the track-only pass), and from then on all of it travels. Before, the
    insert was `ON CONFLICT DO NOTHING`, and a first-hand verification
    never lifted the AI's tier.
  - **A move verifies nothing:** a merge on an MBID collision re-inserted
    every involved artist's links as `overlap_verified`, laundering an
    `'ai'` or `phantom` link into one that travels. Each link now keeps its
    own tier.
  - **Checked and clean:**
    - holdings: Bloom filters of track ids;
    - `/inventory` and the pulls: track ids, recording MBIDs, seals;
    - the DHT: node, user and capability keys, and the rare tail's artist
      uuids by name;
    - MB slices: built from the dump by name;
    - LB slices: ListenBrainz's own signed data; a request names an MBID,
      never a verdict;
    - the `.sbk` backup: the owner's own;
    - support diagnostics: no canon rows.
  - **Two more fixes from the same findings:**
    - A dry run of the AI canon queues no MusicBrainz ask on any tier
      (B-435).
    - An identity merge of two albums takes the group and its confidence
      from one row, as a pair (B-436). The target's pair stays when it
      holds a group, unless that group is the AI's and the other row holds
      one on other grounds, or both hold the same group and only the other
      row names its matcher (the editions step's re-id onto a mint).
      Otherwise the other row's pair.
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
- **Genre is album-grain** (since 2026-06-17; corrected 2026-12-05: this
  line still said track-grain, `track_genres`, a table no longer in the
  schema). `album_genres`: the `filetag` counts derive from the files' own
  genre tags (`media_files.raw_genre`), the `mb` rows from MusicBrainz.
- **`ON UPDATE CASCADE` on all track/album UUID FKs**. Artist normalization
  rewrites UUIDs when cleaning names — cascade makes this safe without custom
  migration scripts.
- **ENUM over VARCHAR+CHECK** for `artists.gender` and `artists.is_vocalist`.
  Type-level enforcement, smaller on-disk footprint, self-documenting schema
  (`\d+ artists` shows allowed values).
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
- **An artist's loose tracks are one album, and the canon has the last word
  (2026-12-14, SINGLES-1, B-400).** A folder titled by its folder's name
  (`Asaph Sánchez/`, `Aero Chord/[TR24]/`) made one folder album per
  folder, titled by the artist's own name or a format mark: 76 files on the
  owner's copy in 13 such albums, none a release. The folder rule now makes
  them the artist's one album of loose tracks ("Other tracks", last on his
  page, his photo for a cover, no year, A–Z, no copy picker), its id the
  artist's alone and its kind an input of it (DATABASE_ARCHITECTURE § UUID
  v5). A name is no evidence of a release; MusicBrainz's answer is: a copy
  the cascade binds to one release by the same gates as any album leaves the
  bucket as that album, moved and grouped in one transaction, and the
  folder rule reads that verdict — the cascade's, the positional tier's, the
  person's, never the AI canon's or the mint's — so a later re-read keeps it
  out and a later dump or slice lifts it then. The positional tier does not
  lift (a bucket copy is no release's tracklist), the AI tier and the
  residue pass never see a bucket. Moved once by `loose_tracks_v1`, through
  the scanner's own mover, only the rows the new rule makes loose (an older
  scan's other credit drift is each folder's next re-read's). The owner's
  own words for a folder ("other", "best", "Singles") stay albums (Q2); a
  Various Artists pile counts as an artist's when its folder names one of
  its artists (Q3). An import and a lift of one copy never overlap: a
  stripe of 256 advisory locks per sink, held by the importer from its
  first classification to its last write (`scanner.folder_stripes`; one
  lock per folder would hold thousands through a first scan — B-447). Not
  built: B-105's split (D1).
- **A loose track binds its recording on its own (2026-12-14,
  LOOSE-MATCH-1, B-445; SINGLES-1's D2).** The cascade binds a bucket's
  tracks only where the whole bucket verifies: on the owner's copy 31 of
  109 loose files kept no recording, 4 of them one MusicBrainz knows (each
  an exact title, alone, within ±10 s; one a guest's remix in another
  artist's bucket). What the cascade leaves of an artist's tracks in loose
  copies is the track layer's: its own match over those files alone, its
  gates, and an MBID the plan binds him to — a loose track that says he is
  someone his albums say he is not binds nothing. It is written in
  `apply_artist`'s transaction after the lifts, and a copy the plan lifts is
  no part of it; when a later release lifts a copy, the tracks the cascade
  matches there take its recordings and their loose bindings go. An artist
  with only loose tracks that no pass verifies goes to the track layer, as
  one with no album does; its identity step renames no artist whose files
  name him. No delta, no identity rule, no matcher bump: it binds by the
  track layer's matcher (3), and a bound file is titled as any bound file is
  (an accent-only difference from the recording's name moves it; none of
  the 4 on the copy). A node fed by slices asks the artist and one or two
  recordings by MBID through `mb_answers`, once.

### CUE images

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
- **The RAG assistant's retrieval weights are history** — 70 % text +
  30 % audio, a 0.3 similarity floor, a 15 % log-scale popularity boost
  went with it; search is one engine that normalizes each source against
  calibrated bounds (`docs/design/DISCOVERY-SEARCH-ENGINE.md`), and since
  2026-09-20 popularity is a ListenBrainz rank, not a Last.fm figure.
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

- **A vector search filters inside its KNN (2026-12-13, OWNED-KNN-1, B-421).**
  A Discovery knn source (sound's segments, lyrics' chunks, a seed's means)
  took the index's nearest 1 000 rows (a seed's 600) and only then applied
  the corpus and the chips' gates; the CLI's search-text and search-similar
  kept the owned rows of HNSW's default 40-row wave. Once the network's
  vectors outnumber a node's own near a query, the owned matches lay past
  that overscan and were lost without a word. On a copy of 16 500 tracks'
  real vectors, owned-only recall@20 against the exact answer at 10 / 100 /
  330 imported rows per owned one was 0.99 / 0.31 / 0.10 for sound, 1.0 /
  0.56 / 0.19 for lyrics, 0.89 / 0.50 / 0.31 for a seed and 0.19 / 0.05 /
  0.03 for the CLI. The gates and the corpus now sit inside the KNN subquery
  (an `EXISTS` up the bridge path) and `hnsw.iterative_scan` walks the graph
  past the rows they refuse: recall 1.0 at every ratio (the CLI 0.96–0.99,
  its 40-row wave's approximation). The floor and the CLI's
  `min_similarity` stay outside the LIMIT — a distance bound inside walks to
  `hnsw.max_scan_tuples` (20 000, left as it is) whenever fewer rows clear
  it (a CLI text query: 67 ms against 3).
  - **Cost.** pgvector costs its index without the LIMIT or the gate's
    selectivity, so on that copy, from 10 to 1 on, the planner drives every
    knn from the owned rows, an exact plan: sound 66–79 ms against 21 at 10
    to 1, a seed 405–451 against 345 (p95 900, a search of every layer's
    cost: its 600 means all reranked); at 100 and 330 to 1 every search is
    faster than before (sound 9 ms, lyrics 5, a seed 35 against 275). On a
    full-size copy (509 789 segments, 91 % owned, warm) the index walks: an
    owned sound search 63 ms against 51, a phantom one 148 against 30
    (recall 0.81 → 1.0), a phantom seed 684 against 337 (0.51 → 1.0).
  - **Open: a very selective chip.** A small genre (82 tracks of 41 909)
    with a sound query outruns the walk's cap on that copy: recall 0.10 →
    0.55 at 0.5 s against 43 ms (a 2 % genre 0.29 → 0.81), and a larger cap
    buys little (100 000 rows: 0.84 at 2.8 s). The planner keeps the index
    there, where the knn driven from the chip's own rows answers exactly in
    4 ms; choosing that plan by the gate's size is B-421's follow-up.
  - **A partial HNSW index over the owned rows was measured and refused**:
    an owned flag copied onto three vector tables with triggers on both file
    tables and on canon's id changes, a second graph per table, a non-HOT
    update into both graphs at every ownership change (13 s for 18 000
    segments), and it serves the corpus alone, never a chip's gate. Radio's
    owned station already gated inside its walk.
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
  up to 0.3 s on all of MusicBrainz's 2.68 M names. (Since 2026-12-25 an
  owned "Johann Sebastian Bach" is first for "bach": the next entry.)
- **A title is found by any whole word of it, and what he owns goes first
  (2026-12-25, SEARCH-WORDS-1).** Until then a title was looked for by its
  beginning and its trigrams alone, so "moon" did not find *The Dark Side of
  the Moon* and "metallica one" found nothing. One rule for Discovery and the
  assistant, `sql_queries.Typed`; no column and no index was added.
  - *A title's words are looked for as they are*, `LIKE '%moon%'` beside
    `~ '(^| )moon( |$)'` on the trigram index there was: 27 ms for "moon" on
    3.4 M titles where the names' `<<%` took 320, 171–340 ms for "the"
    against 0.9–1.2 s. The spaces are spelled out because pg_trgm takes no
    trigram from `\m` and `\M` (a two-letter word then scanned the table).
    The words side by side score a beginning's 0.85, every word somewhere in
    the title 0.7, and in a name too ("the band" finds an owned "… Zager
    Band"). One word said over ("no no") is asked for as it was said. Under
    three letters the likeness is not asked: it found nothing the words did
    not, at up to a second. Not found: a misspelt word inside a long title, and
    a last word half typed.
  - *The order*: what he owns AND what is named so — by whole words, or
    beginning with what was typed — comes before anything he does not own, an
    exact name or title included (`discovery_engine._mine`); then the score,
    ownership breaking its ties. By the thing's own name only: what is found
    by its tracks' titles passes nothing, nor does what only sounds like Han,
    kana or Hangul (愛 is read "ai", as Aida begins). With only his own shown
    the score alone orders, as before. Where he owns 500 titles or more by one
    word ("love", "the") the list ends before an exact title he does not own: a
    word of its artist brings it.
  - *A container's lift no longer adds to its own name* (the better of the two
    counts): added, "Radar Men from the Moon", who have a track "Moon", stood
    over the artist Moon. The dominance cut is made over every candidate before
    the page is taken: made after, a dropped row ahead of a kept one would leave
    the page short, and the list would end there.
  - *A title and its artist share the words* ("adele hello", "hello adele"):
    each word in the title or in its primary artist's name, for two to eight
    words, where neither holds them all (an artist's name alone brings none of
    his titles). The names come first, 200 for each word that tells one ("the"
    does not), those holding more of the words and the shortest ahead. Not for
    one word typed without a space in a script that has none (周杰倫晴天).
    10–110 ms, up to 0.4 s for three words every classical name holds.
    What they share is read once, as an array (2026-12-25, SEARCH-WORDS-2):
    as an `IN (SELECT …)` it was a join like any other, which the planner,
    expecting 200 owned tracks where there were 38 317, made anew beside each:
    the assistant's "for you" took 295 s, and takes 0.4.
  - *A second term of the assistant's search starts from the tracks found*
    (2026-12-25): their albums, genres and composers are looked at. Asked the
    other way round every album named so was gone through for every track:
    "love" on an album of "the" ran over 20 s, and takes 0.5.
  - *A typed "and" is a word a title may lack* (2026-12-25, SEARCH-WORDS-2):
    the Latin form has nothing for the sign of "Rain & Snow" or "Bread +
    Butter", so a part of such a title typed with "and" found nothing. Between
    two words it is read both ways, and beside a word that tells a title it is
    not asked for; alone, or in "on and on" and "and the", it is a word as any
    other. English alone: "und" and "et" would each need naming in a list.
  - *Names of initials and signs*: "rem", "acdc", "pink" find R.E.M., AC/DC
    and P!nk by the Latin forms such a name has ("r e m", "ac dc", "p nk"), a
    few ms each. What has no Latin form ("!!!", "÷") is found typed exactly.
    Decided against: initials inside a title ("sos" for "S.O.S."), 10–350 ms
    on the tracks for little.
  - *Ownership in the first sort key is a join, not a guard*: as an EXISTS it
    took the parallel plan away ("you" 236 → 559 ms). An artist's is a guard,
    so the names are found before it is asked (2026-12-25, SEARCH-WORDS-2):
    2.5 s of "orchestra" with a composer, among what he does not own too, are
    0.3.
  - *A word said over is likened once, and a search ends at 30 s* (2026-12-25,
    SEARCH-WORDS-2). The likeness is of a text's set of trigrams, so 255
    letters of "a a a …" say what "a" says, and cost each of a million titles
    the reading of all of them: 16 s, now 3. What runs over 30 s, the limit of
    the assistant's own login, the database ends (`database.search_session`,
    of Discovery and of an API provider's `search_tracks`): the page says the
    search did not answer, the assistant reads that it was ended, never an
    empty list.
- **An empty answer of one node is not the last word (2026-12-25).** A
  MusicBrainz search over the network asks a second node when the first found
  nothing, within the five seconds the first had (`mb_discovery.remote_search`).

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
  again. Each kind has its own now (segments v3, features v4, instruments
  v1 — the expensive pass, which a later change of the features' format
  must not leave without a verifier); an older format is refused, never
  shimmed. The cutover tells the node's own records from another author's
  by the seal and the node's keys, current and retired, and fails closed
  while no key resolves — deciding then would delete the node's own as
  another's. An imported record of a newer methodology replaces an older
  imported one only up to the methodology the release computes: without
  that ceiling a certified key sealing a version no release makes would
  replace every imported record of its kind for good. sign() writes a seal
  only onto the row version it read (xmin): a save between its read and its
  write is a change no guard can shed a later seal from.
- **Two passes on every profile; the instruments are the owner's
  (2026-11-11).** The run already decoded every track twice, so splitting
  its stages by what they make — the **sonic pass** (fingerprint, grid,
  CLAP, librosa) and the **instrument pass** (the AST+PaSST tagger) — costs
  no decode; a fused pass would save one decode a track on GPU nodes only,
  for a second code path. On a Pi 5 the sonic pass costs ~10 s a
  4.5-minute track and the tagger ~86 s, and the sonic part carries most of
  the value (similarity, radio, Sound search, the derived moods): lite runs
  it, and the instruments sit behind "Recognise instruments", with this
  machine's estimate beside it (the recorded pace per device, or before the
  tagger ran here the sonic pace × a ratio measured between a Pi 5's 2
  threads, 8.5, and a 32-core x86's 16, 2.66; × 0.3 on CUDA). Every track's
  sonic pass goes before any track's instruments. Each pass takes a track
  only up to the longest this machine can hold now
  (`analysis_pace.longest_track_seconds`): a 45-minute mix on an 8 GB Pi
  would have killed the backend on every run. HARDWARE-TIERS.md § 5's last
  note has the numbers.
- **No identity is made over a node's own seals (2026-11-11).** A launcher
  whose identity folder held no key made a new one silently, while the
  database's seals were the lost identity's — the next cutover would have
  taken the node's own records for another author's. A start that finds no
  key reads the database first (`ensure_identity`, `OWN_SEALS_SQL`); with
  any trace of an identity it makes none, P2P stays off, and the window says
  how to bring it back. Another identity is made only on the owner's word,
  after the page said what it costs; one operation settles the identity at a
  time (`IdentitySettling`): two keys and two P2P starts came of a restart
  during the owner's choice.
- **Manual run = analysis only; network enrichment lives in the background
  loop (2026-09-05).** "Analyse library" runs the audio passes, seals them,
  then the text encoders; Last.fm and lyrics are fetched only by
  `background_enrichment.py`, on every profile (since then a page or a play
  asks its own: Last.fm's since 2026-12-09, lyrics since 2026-12-11 —
  "Lyrics are asked as they are played" below). Its network steps drain a
  backlog pass-to-pass (a full batch means more behind it; a short batch,
  or one whose failed rows stay queued, sleeps out the 30-min interval —
  the failure taxonomy of 2026-09-22 below). One job per kind of work: the
  GPU run is bounded by the library, the network trickle by the API's pace,
  and neither waits on the other. A node with no ML runtime has no button
  (`/stats` → `analysis_available`).
- **Enrichment followed the sync (2026-09-05 → 2026-09-22).** While the
  Last.fm layer travelled, the loop's first pass waited for the first sync
  so peers filled a fresh library's gaps for free. Once that layer became
  node-local (019) a sync carried nothing the loop consumes, so the wait
  went: the loop runs on its interval, its own drain, the playback falling
  edge and the canon wake. The sync runs on events, and its manual buttons
  are gone (P2P_NETWORK.md § Layered sync flow).
- **Analysis is the last step of setup, and only the Web UI starts it
  (2026-09-09).** Running the GPU straight after a scan burns it on tracks
  peers have already analysed: the scan gives the network something to
  match on, the sync brings the analysis back, and only the remainder is
  worth computing. So the node points at the button when the moment is
  right (`GET /api/settings/guidance` → `analyse_library` once a sync ran
  over what the last scan added, or at once with P2P off) and retires the
  hint when the gap closes. The pending probe is driven from `media_files`,
  never from `tracks` — the phantom layer makes the tracks-first shape
  2.9 s against 46 ms.
- **The text half of the analysis drains itself (2026-09-09).** Text,
  lyrics and bio/genre-wiki embeddings are work the background loop itself
  creates (no peer carries these vectors), so the loop drains them too: a
  person had no way to know a just-fetched bio was owed an embed — the
  first node asked sat on 7.3k. The manual run exists for the audio phase,
  which only a new file creates and which converges to zero. A producer
  that mutates state and tells nobody forces a client onto a timer, so the
  loop calls `notify_library_subscribers()` at pass end. Lesson from the
  planners a loop ran for the first time: a planner driven from `tracks`
  walks the phantom layer (3.4 s a batch against 16 ms from `media_files`),
  and one returning a track once per lyrics source broke a unique key — one
  failure per batch read as "stop draining".
- **The text half yields to playback (2026-09-09).** BGE-M3 is the one part
  of the background loop heavy enough to be heard. Deliberately NOT gated
  on headroom: headroom counts our OWN process tree, so a step that paused
  on it would pause on its own CPU and oscillate; foreign load is not
  measurable here (`/proc/stat` in a container is the VM's, HQPlayer runs
  outside it). Playback is the proxy because it is the one signal every
  runtime can observe — since 2026-11-28 the one switch every background
  pass waits on (§ "The node waits while HQPlayer plays on its machine").
- **A pass the device's memory stops is not done (2026-10-21).** The text
  passes caught a failed encode per batch and went on: out of memory, every
  later batch met the same full device (314 error lines in one pass on a
  Mac) and the run said "success". Now out of memory the batch goes one
  text at a time; a text that does not fit alone fails its own row (stopping
  there would hold every later pass at the same batch, the selection being
  ordered). Whether the device is full is asked of a text of a few tokens,
  never of a text of the batch, whose fit depends on the batch: when that
  does not fit either, the pass stops with `stopped` in its stats. The two
  audio passes do the same since 2026-12-05 (ANALYSIS-LANE-1, B-17), one
  window at a time. No ledger of failed tracks: each pass's own "what is
  missing" query is the retry.
- **MPS keeps something for every shape it has run — 8 bytes a score on the
  Metal side, ~7 MB of graphs on the host; one heavy pass at a time, and a
  closed set of shapes (2026-10-25/26).** On a 24 GB Mac a fresh backend's
  first bio pass took 32 GiB of Metal memory in 47 s, and from then on the
  process could allocate nothing on MPS. torch 2.12's MPS
  `scaled_dot_product_attention` caches a graph per shape holding two fp32
  B×H×L×L constants, never evicted (measured 8.00–8.06 bytes a score); a
  pass pads every forward to its longest text, so nearly every forward is a
  new shape. So on MPS the text encoder and AST run eager attention
  (`device.attn_implementation`) and the heavy passes take turns
  (`device.heavy_pass`). The host side: every attention also leaves 4–7 MB
  of op graphs a shape on the host heap that nothing returns — 13.4k bios
  in 28 passes made 1,746 shapes and a 17 GB backend, growth following NEW
  shapes (r = 0.97). So the encoder on MPS runs only a closed set of shapes
  (`_rungs`: 64, 128, 256, then steps of 160 tokens; forwards of a power of
  two) — ~39 shapes on a 24 GB Mac, a pass 10 % faster, vectors cosine
  0.9998 to the unpadded — and CLAP's text tower likewise. The lessons:
  "MPS allocated" is not the process's memory; a cache keyed by shape that
  nothing evicts is a leak by another name — bound the shapes you hand it,
  and read the host's memory (live malloc, not the driver's counter) over
  many passes, not one.
- **A failed Last.fm fetch means one of three things (2026-09-22).** The
  source's verdict about the entity (not found, another per-entity refusal)
  is cached for its window. The source being unavailable — a transport
  failure, a 5xx, its "try again" statuses, and the refusals (rate limit
  29, a dead key, an HTML challenge where XML was due) — ends the batch
  without marking anything, the refusals also arming the persistent
  cooldown. Our own failure (a UniqueViolation, a TypeError) is never
  cached, but excluded for the process (`lastfm.internal_failures`), because
  the same code fed the same row fails the same way and a fix IS a restart.
  Before the split a ban marked thirty innocent artists per pass as `error`
  for a week, and one bug of ours — alphabetically first, re-selected every
  pass — held the step to 30 artists per 30 min instead of a few thousand an
  hour.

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
  plays, a session replay (a radio's aside, since 2026-12-19) — leaves radio
  in the replace's own commit (`PlaybackManager._set_station`, since
  2026-12-19; until then each route turned it off after the replace); the
  append paths ("+", Queue album) leave the flag alone, they extend the
  station. The flag is process state: a backend restart restores the queue
  and comes back with radio off.
- **The station drifts (2026-06-29).** A batch is seeded from the track
  playing when the refill fires, not from the track the station started on,
  and what the station has already queued is excluded for its whole life
  (`_radio_played`). The refill is an observer of the status tick
  (`manager.subscribe_status`): three or fewer tracks ahead of the playhead
  start one background fill, one at a time — per station since 2026-12-19
  (`_radio_filling` names the queue generation its fill serves, and only
  that fill releases it: a slow fill of the station before, ending late, no
  longer lets a second fill of the new one start; and the observer fills
  only the queue whose memory its entry set, `_radio_gen`, so a status read
  between a new queue's commit and its entry asks nothing of the station
  before). Every filler captures the queue
  generation (`PlaybackQueue.generation`); a new start or any replace bumps
  it, and a fill that finds another generation stops appending while the
  proxy drops the fetches bound to the old one.
- **Owned and streamed tracks share a batch (2026-06-29), streamed ones only
  at the owner's word and only whole (2026-11-22, B-121).** Ten tracks per
  fill. Streamed tracks enter a batch only while the owner's switch "Radio
  and Play similar" (`radio.streamed`, Beyond your library, its Radio row;
  "Radio plays tracks you don't own" on the Streaming library screen until
  2026-12-13; off by default for every node) is on — Play similar follows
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
  its slot, a stream — whole — only while the switch is on. Since
  2026-12-21 (PREVIEW-OUT-1) no excerpt is left to fall back to: `whole`
  went, every slot streams in full or fails (a spent listen `heard`), and
  `own_fill` alone marks a fill's own copy. The batch is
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
  artists and their similar artists (until 2026-12-09 their Last.fm
  similars; since then the node's own `artist_kin`, Last.fm's only for a
  seed ours does not answer — below), capped at 1200 by exact mean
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
  stays deterministic. The tags are the node's own Last.fm layer
  (local-only since 2026-09-19): a node without it ranks by chamfer alone;
  its kin arm holds the seed's artists and, since 2026-12-09, their
  neighbours of ours. `artist_tags.weight` is
  INTEGER — the `::numeric` casts keep the Jaccard division from flooring
  to zero.
- **Our own similar artists (ARTIST-KIN-1, 2026-12-09).** `artist_kin` is
  computed on each node from what it holds (analysis, MusicBrainz's rows,
  credits, its own listens) and is read ahead of Last.fm's `similar_artists`
  by the kin arm, Discovery's `seed_kin` and the artist page; no Last.fm row
  is read to make it and no weight was fitted on one. Whole-pool rounds,
  not per-seed updates: every score is a z-score over the seed's candidates,
  so one new artist moves every list, and a round is cheap enough to be
  whole (63 s in a four-CPU container's share on the master's size) — what
  is current is decided by a digest of the inputs, and a row that stayed is
  not rewritten. Since 2026-12-12 (KIN-IDLE-1, B-419) a digest per part —
  library lists, outward lists, links, sittings — each of that part's own
  inputs: the lists' one digest moved with any input of either side — an
  MBID the phantom canon bound for an artist nobody owns among them — and
  background cycles computed every list again. The stated links (recorded with, plays songs by, played
  together) are rows of their own, never a term of a score. The arm
  takes a seed's first 20 of each side and of each link reason
  (`KIN_ARM_NEIGHBOURS`: Last.fm's width, so the source changed and the
  breadth was not widened on purpose; 30 or 50 is a listen test's). On a
  copy of the master's database that is 41–56 artists a seed against
  Last.fm's ~20 (both sides and the links), past `KIN_ARM_CAP` for seven of
  the eleven seeds probed (Sade: 799 → 1 560 analysed tracks, the nearest
  1 200 taken); a station's first 30 tracks stayed the same and 194 of its
  first 200 (the arm is recall, the ranking is the chamfer's). Phantom growth, the discovery graph and the slice asks still
  read `similar_artists`. Mechanics: DATABASE_ARCHITECTURE § "Our own
  similar artists are computed on the node".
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
  its seed and labelled "Radio". Until 2026-12-18 it replayed as a `mix`, a
  static list; since 2026-12-19 (B-495, the owner's decision) Play and
  Resume run the station on: the snapshot from the slot chosen, the listen
  archived as `radio` under the same seed and name, every track of the
  snapshot (and the seed) in `_radio_played`, the refill observer's batches
  near the end as for a station started by hand. A batch is seeded by the
  track playing, so a seed gone (NULL) changes nothing but the card, which
  keeps the name it had. The mode is the commit's: `replace_queue` and
  `clear_for_radio` set it under the queue lock right after the new queue
  stands (`_set_station`) — a station when the route hands the one radio
  entry (`routers/player.py: _station`, radio's start and a radio replayed),
  else a fixed list, radio off (play-similar, every other replace). The
  entry sets the station's memory, holds the refill and starts radio's
  first fill in that commit, then the flag goes on. A commit whose play
  then fails keeps the mode of the queue it made, a start's first batch
  still on its way, and no status of the new queue reads another. Queue on a radio session
  stays a static append. The page's Play wears the radio toggle's glyph and
  a radio has no Album button. The same day the archive stopped handing a
  new session the card title of the one it archived (`_archive_and_open_session`
  reused the variable since 2026-09-05): a mix opened after another card
  had worn that card's name and never got its own, nor the AI's title. The
  cards archived so are left as they are. The rotation's 30-second
  "same play" test reads a replay's name too: two radios of the same seed,
  or of none, played one after the other are two plays. On every hardware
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
  the Claude runner (watchdog, stderr drain, non-root demote, the same
  StreamEvent contract) with every difference forced by the CLI — the
  current settings are listed in `docs/design/NODE-RUNTIME.md` § The stack; the reasons:
  - The assistant prompt is a file passed as `model_instructions_file`,
    which REPLACES codex's built-in coding-agent prompt and is re-read on
    every spawn, `exec resume` included (measured 2026-08-25). As
    AGENTS.md it rode only the first turn: `exec resume` takes no `--cd`,
    and codex told the model the instructions "no longer apply". Every
    spawn pins its cwd to the workdir.
  - MCP tools forced DIRECT (`direct_only_tool_namespaces`): codex 0.149
    otherwise defers them behind its code-mode `exec` host, where the
    model greps `ALL_TOOLS` before it can call anything.
    `mcp_optional_startup_grace_ms=0` (2026-11-27): codex sent its first
    request after 1 s without a server still starting (ours answer after
    ~1.2 s), so a turn's first step had no library tool.
  - Reasoning effort `medium`: at `low` the model ran the tag SQL and gave
    up without naming a candidate; at `medium` it named three and verified
    them in one parallel `mb_resolve` round (+4 s).
  - Agent SQL is capped per statement (30 s, `DB_QUERY_TIMEOUT` and the
    login's `statement_timeout`): an OR'd-EXISTS join ran 3+ minutes and,
    after the SIGKILL, kept running under an orphaned MCP server. The cap
    is a session setting the session may change, so the backend also ends
    the login's sessions when the last agent turn ends.
  - The login's password rides codex's environment, never its command
    line (other local accounts read process arguments on macOS).
  - Sandbox (since 2026-11-02): `read-only`, each MCP server pre-approved
    — before that every MCP call under a sandbox was refused
    (openai/codex#24135) and the runner bypassed both, under which an
    apply_patch wrote outside the workdir (measured against a fake API).
    Shell, plugins, apps, image tools and web_search are off, each measured
    (the "plugins available" list alone was 3 KB of streaming-service bait
    a session; view_image read any image file and sent it on).
    MCP connection sharing (on by default since codex 0.173) is off since
    2026-12-09 (AGENT-BUMP-1): it serves only MCP 2026-07-28 servers, and
    for ours (the mcp SDK 1.x) it added a `server/discover` before
    `initialize` and a 2 s teardown grace to every turn's end (measured
    2.03 s against 0.02 s). Measure it again once our servers speak
    2026-07-28.
  - The turn ends at its last word (since 2026-12-24, AGENT-BUMP-2): codex
    0.178 waits up to 2 s at its exit, on Unix, for its servers' process
    groups, that flag off too (openai/codex#66779; measured 2.04 s, 0.03 s on 0.174). At
    `turn.completed` and `turn.failed` the runner ends the process tree, the
    way a sign-out does. By then the thread is flushed; nothing writes
    `auth.json` or the thread's file after (read in the source, traced on
    ten turns), and what such a turn leaves resumes whole. On POSIX that end
    was the CLI's process group's, and codex gives each MCP server a group
    of its own: a server that did not leave at the end of its input stayed,
    and a tool running at a sign-out ran on (measured on 0.174 and 0.178).
    Since then it is the whole session's (`agent_login.end_whole`), and in
    Docker, where the backend is the container's first process, it takes
    the exits of what fell to it (`reap`): each stayed a zombie before.
  - `shell_snapshot` is off (since 2026-12-24, AGENT-BUMP-2): codex wrote
    each spawn's whole environment, the assistant login's password in it, to
    `shell_snapshots/<thread id>.<ns>.sh` in its home and removed it at its
    own exit alone, so every killed turn (a timeout, a sign-out) left one.
    The files left go before the next spawn: the whole folder in Docker, on
    a launcher, whose `~/.codex` is its person's, only those of threads a
    chat of the node keeps. A deleted chat's stay there, so do those of a
    thread no chat kept (a first turn a sign-out ended, a thread codex lost
    and the chat replaced), and a node that runs codex no more keeps what
    it has.
  - Auth is auth.json only — a bare `OPENAI_API_KEY` is ignored (measured,
    0.149) — minted by `codex login --with-api-key`; no key reaches the
    CLI's environment (`agent_login.agent_env`): billing must not silently
    leave the subscription.
  - No sub-mount of `~/.codex/sessions`: codex indexes threads in sqlite
    at the root, and a split would desync index from rollouts.
  - Transient `error` events (websocket reconnects) are not failures; only
    `turn.failed` is. Known gap vs Claude: codex has no `system/init` MCP
    health report, so a dead tool server is not caught before the answer
    (stderr is scanned and logged loudly instead).

### HQPlayer integration

- **XML protocol over TCP port 4321**. HQPlayer Desktop API is simple
  request/response. No auth for local control.
- **Path translation**: Container `/music/...` → the host's own path to
  the music folder at scan time — the database stores the path the host
  sees, which an HQPlayer on this machine opens as is; the container
  translates back for its own reads. Both sides see the same files through
  different mount points.
- **HQPlayers are found, not typed (2026-09-28).** HQPlayer answers its own
  discovery datagram (`<discover/>` on UDP 4321, what HQPlayer Client
  broadcasts); sent unicast it crosses the docker bridge like the DLNA
  sweep's M-SEARCH, so the Output picker's one scan lists HQPlayers beside
  the renderers, and tapping one makes it the HQPlayer the node drives. The
  connection editor is gone; this machine's aliases are one HQPlayer. A
  library of its own is an HQPlayer's on ANOTHER machine — a Desktop on a
  second computer included; one on this machine reads this node's folder
  (Valerii's rule, 2026-09-28, replacing "Embedded only").
  `docs/HQPLAYER_INTEGRATION.md` § "Finding HQPlayers".
- **Where HQPlayer runs is read off its address (2026-09-28; a setting for
  one day before that).** An HQPlayer on this machine is handed `file://`
  URIs at the stored paths; any other — a Desktop elsewhere, HQPlayer
  Embedded on a Raspberry Pi (verified against Embedded 6.2.3: same
  control protocol) — gets `/file/{token}` URLs on the media proxy like a
  DLNA renderer. The mount mode was the same bytes for an extra share on
  the HQPlayer side and went with the setting; it returns only if Sautium
  scans files over the network itself. The first status answer after
  HQPlayer was out of sight triggers a playlist read: a restarted HQPlayer
  (trial-mode Embedded stops every 30 min, keeping the port open) gets the
  queue back at its first answer. `docs/HQPLAYER_INTEGRATION.md` § "Where
  HQPlayer runs: file access".
  **The HQPlayer library as a source** (2026-09-27): `hqp_library` imports
  `<LibraryGet/>` as album variants located at that HQPlayer through the
  scanner's `import_metadata` with a file sink, and every owned gate reads
  the `owned_files` view — the audit found 40-odd `media_files` sites that
  still meant "owned". An HQPlayer library is a thing with an identity
  (`hqp_endpoints`: recognised at a new address by its library hash, a
  different box at an inherited address a new library); one on this
  machine is never synced, so the node's own files are never imported as
  copies. An output switch keeps identities and re-reads each slot for the
  new output (`QueueItem.play`); no switch touches `source`. The HQPlayer
  output takes native copies only: HQPlayer fetches an http entry at add
  time, so an unbuffered stream cannot sit in its 1:1 mirror. The
  featuring-credit fold of that night (`fold_credit_duplicates`) was
  retired 2026-12-02 (CANON-SYNC-1): a file's title is its tag's, less a
  remaster note alone, and a fold that read both rows was a decision a
  node holding one copy could not make. Lesson: the first import of an
  endpoint is a previewed decision — a tap imported 21k files of the same
  library as copies before it was cancelled, and the `album_genres` counts
  it touched stayed doubled (no per-file record to undo it).
  `docs/HQPLAYER_INTEGRATION.md` § "The HQPlayer library as a source".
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
  Refusing every command during a build (409) was right for a tap and wrong
  for the work behind it: a filler died on the refusal, an output switch
  swallowed its Stop and left HQPlayer playing undriven. Background work
  waits for the build's end through one mechanism (`hqp_link.through`),
  checks again whether it is still wanted, and goes on or says why not. A
  held answer whose connection breaks is HQPlayer gone or restarted, not a
  build. The assistants' transport goes through the backend's routes: their
  own connections set off builds the watch never heard of.
  `docs/HQPLAYER_INTEGRATION.md` § "Builds: a DSP change waits one out".
- **One link per HQPlayer** (2026-10-12). The fixes above kept landing on
  two questions — whose command is this, and when may it go. Everything
  this node says to an HQPlayer goes through its link
  (`playback/hqp_link.py`): one connection, one request at a time (two
  connections only sent requests into each other's silences, and
  HQPlayer's one control thread answers in order anyway), an intent clock
  that drops what was left for later once a newer intent supersedes it,
  checked right before the bytes go, and a life cycle (another HQPlayer
  retires the old link, the node stop closes every link, sockets shut down
  so a blocked read ends on Windows too). A dedicated executor thread per
  HQPlayer was weighed and not taken: the caller's thread already sends one
  request at a time. The invariants are checked under random interleavings
  by a seeded scenario runner (`tests/test_hqp_link_scenarios.py`); taking
  one guarantee out fails it within a dozen seeds.
  `docs/HQPLAYER_INTEGRATION.md` § "One link per HQPlayer".
- **The link's review rounds (2026-10-12 – 2026-10-16).** Six reviews of the
  link and the queue mirror found faults, nearly all regressions of the
  commits before; each fix is in `git log -- backend/playback/hqp_link.py
  backend/playback/manager.py`, and the behaviour they left is described in
  `docs/HQPLAYER_INTEGRATION.md` §§ "One link per HQPlayer" and "Answers:
  `result` and HQPlayer's reason". The decisions that stand:
  - **Gaps, not removal** (2026-10-13). Removing a slot HQPlayer refused
    broke what an output switch promises: a slot held only in another
    HQPlayer's library was deleted from the queue at the first mirror, so
    the switch back found it gone. A slot an HQPlayer does not hold is a
    gap of that output: it stays in the queue and is never handed over —
    HQPlayer's playlist is the queue without its gaps, in order, each
    slot's way in read again at every mirroring. A queue slot and
    HQPlayer's entry are different types (`Entry`), translated by one
    layout; SelectTrack and PlaylistRemove take only an entry.
  - **A wait another thread ends closes its own socket** (2026-10-13). A
    benchmark cancel waited its whole 45 s now and then (once in 6 to 40
    cancels): the cancelling thread closed the socket the run was reading,
    CPython polled a descriptor that was free or already another socket's,
    and macOS does not wake a poll on a close. Every wait on HQPlayer
    watches its socket and a socketpair together (`hqplayer_client.Waker`,
    through the selectors module — `select.select` refuses a descriptor
    past 1023); another thread wakes it, and the waiting thread closes its
    own socket.
  - **The play press: the newest word wins** (2026-10-13). The press reads
    the queue under the lock, hands it over off it, and judges what
    HQPlayer took under it again; every play intent made while it runs is
    a start of its own, numbered as it comes, and the newest one no newer
    intent superseded goes at its end.
  - **A person's decision is state, not memory**: a switch away, a held
    word, a benchmark put-back the owner's newer change supersedes — a
    memory of it is undone by a restart.
  - The lessons the rounds paid for, one line each:
    - a test guarding a fix must fail on the code without it (four passed
      on the old code for the wrong reason, caught only by running each
      against the parent commit and a mutation);
    - a rule about one batch must not decide what the shared queue holds;
    - a test of who closes what is red every time, where a loop of the
      symptom is red now and then;
    - an intent that joins pending work without a number of its own is no
      word at all;
    - an intent clock is ticked by the decision, never by the mechanism;
    - a rule about what HQPlayer holds must count what it holds;
    - an edit planned off the lock is a compare-and-set or a guess;
    - a pending word belongs to the work that carries it;
    - carry the identity, translate it against what the output is handed;
    - a wake-up is about a moment;
    - a "never" invariant needs an "eventually" twin, and before an
      "eventually" may fail every path must have had its turn;
    - an oracle's excuse must not come from its own setup;
    - one clock read at two moments is two clocks;
    - what a mutation holds for a person is the person's;
    - an index is a name only for the list the reader saw;
    - an absence of an answer is not an answer of absence;
    - a state you did not see set is evidence of nothing but itself;
    - a licence granted by a moment ends with it;
    - judge by the events you counted;
    - a held word is the same word later, with all it meant;
    - a resource asked in one place and released in another leaks;
    - an id is a name, a slot is a thing;
    - the state an edit acts on is read in the edit;
    - a reading taken in one place is the one every party acts on;
    - a rule for "the reads" is checked at every read;
    - deciding later must not mean asking later;
    - carry a word out as meant then, on the queue as it is now;
    - when a reading moves the anchor, move all that counts from it;
    - what you cannot see is neither yours nor theirs until you look;
    - a try ending without a verdict is an outcome;
    - a round trip is done only once back, its return point written before
      it leaves;
    - a notice's promise holds on every path it names;
    - know your own by what you did;
    - a word that did not go is the person's to know;
    - a number taken early must not let a later decision overrule what was
      decided meanwhile;
    - a check and the act it guards belong to one critical section.
- **The position runs on the clock while Status stands still** (2026-10-23).
  A filter whose start takes seconds keeps Status's position still for up
  to about the output delay, so an entry that ended inside that stretch was
  recorded as a skip. Once the meter heard a take's start, the position
  runs on the clock inside that stretch; a stand after it is a stall, never
  a listen. Keeping the meter open whenever
  HQPlayer plays was set aside: what it costs HQPlayer near the real-time
  limit is not measured. Lesson: a reading that stopped refreshing is not
  one that says "stopped" — tell them apart by what else is known, and
  bound the guess by what is measured of the refresh.
- **A start under way spins the transport button** (2026-10-24). HQPlayer
  may answer a Play at once and build a heavy filter for seconds; a second
  press sent a second Play, which builds the entry anew. The status says
  `starting` until the start is heard, the button spins (no words: a label
  needs time to be read), and the backend takes a Play of the track
  starting as that start. Lessons: a state derived
  from something else is derived where it is said, not copied with the
  message that last carried it; a guard against a repeat compares what the
  word asks for with what is under way, named the same way, at the moment
  the word is carried out.
- **Stop-clear-add-select-play sequence** for `play_track`/`play_album`. Without
  explicit stop, HQPlayer occasionally started the wrong track from the
  existing queue.
- **What plays is the entry HQPlayer names, not its index (2026-10-04).**
  The poller mapped `<Status track>` onto the canonical queue and left an
  external edit to the 30-tick drift canary: a file played from HQPlayer's
  own window was tracked and scrobbled as the queued track at that index
  for up to half a minute. Desktop 6.2.3 names the entry it reads in every
  Status (`<metadata uri>`), so `_playing` checks it each tick without a
  round trip (the hand-over ledger first, then the path and CUE start, the
  proxy's `/file/` registry). A `PlaylistGet` on every track change was
  weighed against it: a round trip per change on a control port that
  stalls under DSP load, blind to a replacement of the same length.
  Sautium's own mutations mirror before they commit
  (`CanonicalQueue.mutation()`), and no verdict is given while one lasts.
  The first PLAYING tick after a Play from stopped says length 0 while it
  already names the entry, so it gives no verdict (a fully heard track had
  been saved as a 0 % skip). Deferred: crediting an external play to the
  library track its file is (`_items_from_hqp_tracks` resolves files that
  way) — today it is nobody's listen.
- **An edit counts from the entry HQPlayer names, too (2026-12-19, HQP-DRIFT-1,
  B-502).** Two months on, the edits still took the entry HQPlayer reads
  from its Status's place: a removal's "it plays this one, let it play out",
  a tail mirror's offsets, the reconverge's repair, a new order's check.
  The owner's quick removals on the master — before the playing track and
  right after it, over three connections — left a removed track in
  HQPlayer right behind the one playing, the canary called it an external
  edit, nothing mended it, and HQPlayer played it untracked at the track's
  end. On FakeHqp it took a Status whose place lags the entry its URI names
  (the answers in transit's shape, not measured after a removal: the fake's
  `removal_lag`, drawn per seed in the link scenarios), and, with no lag
  at all, the canary judging a Status read before two removals landed. Now
  the entry is placed by its URI in the playlist read in the same sequence
  (`_entry_in`; a tail edit lists it, one PlaylistGet more; in step none
  while the place and the URI agree — and, since 2026-12-25, B-649, the
  Status counts as many entries as the node handed over, which it does not
  while stopped — and where they disagree the playlist
  listed decides — an edit made in HQPlayer's own window and not read yet
  leaves nothing edited by place and gets the canary's verdict, drift, as a
  play next's listed playlist does: `_entry_read`), the place only the
  tie-break between two of the same; and the canary judges only a Status
  and a playlist with no queue change and no playlist edit of the node's
  between them (`HqpLink.edits`). The removal burst the scenarios gained
  found one more of the same family: a play press whose queue held nothing
  for HQPlayer by its turn (emptied meanwhile, or every slot a gap there)
  sent its Stop alone and called the mirror in step over HQPlayer's old
  playlist — now it clears it, as any press's first add does. Left (the
  owner's to decide, not this fix's): a difference whose every entry the
  node gave stays drift, which nothing mends — one made in HQPlayer's own
  window would otherwise be undone silently.
- **Why didn't it play — traces in memory, scoped as content (2026-10-02).**
  Each play intent on HQPlayer is watched and judged
  (`playback/hqp_diagnostics.py`; `docs/HQPLAYER_INTEGRATION.md` §
  "Diagnostics"). The last 20 live in the backend's memory and nowhere else:
  a trace is paths and track identities — what the owner listens to — so it
  is not a row to sync, back up or migrate, and it never enters the
  content-free event reports; it leaves the process only through the local
  API or a support bundle's `playback` scope, which a warrant must name,
  paths cut to their last two components. Positive evidence of play is
  weighed before any absence of it: a Next onto a pre-buffered track sends
  no GET, and with Roon in charge our file is never asked for.
- **An answer is not an acceptance (2026-10-07).** HQPlayer answers a
  command it will not carry out (`<Volume result="Error" />` while Direct
  SDM holds PCM at −3 dB), and fifteen client commands counted any answer as
  done — a refused PlaylistRemove dropped the slot from the queue while
  HQPlayer kept it. One rule (`CommandOutcome.failed`,
  `HQPlayerClient._accepted`): only `OK` or a bare element is acceptance,
  and a refusal is told in HQPlayer's words. A mirror step HQPlayer did not
  take marks its playlist no mirror, and a playlist that is no mirror is not
  edited by index. `docs/HQPLAYER_INTEGRATION.md` § "Answers: `result` and
  HQPlayer's reason".
- **DSP load is measured, not predicted (2026-10-02).** Whether a filter or
  a modulator keeps up depends on the HQPlayer host — CPU build, CUDA
  (filters can offload, modulators never do), memory, cooling — and no spec
  sheet predicts it, so the pickers badge what HQPlayer's own
  `process_speed` said on THIS HQPlayer (`playback/hqp_load.py`,
  `hqp_benchmark.py`; `docs/HQPLAYER_INTEGRATION.md` § "DSP load"). Passive
  first: every listen leaves samples keyed by names and the build, so
  "stale" is derived, never stored; the benchmark only fills gaps, and a
  dropout must be the DSP falling behind and nothing else (one output
  buffer still filling at 2.5× once marked a whole host red). The first
  live runs (2026-10-03) taught: HQPlayer answers nothing while it builds
  (up to 3 min 13 s) and keeps a design it built, so a slow first build is a
  start time, not a setting the host cannot run; Embedded refreshes
  `<Status/>` per output block, not every second, so a tick counts only
  when the status was refreshed. The grid is ladders (Valerii's call): a
  setting's speed falls as the rate rises in every ladder measured. Sharing
  over P2P is deferred to its own design, in this shape: the host class
  (CPU, GPU, CUDA, build) + the setting + the speed, never a track.

### MCP server

- **Spawned by the agent CLI, wherever it runs.** Claude Code and Codex
  spawn MCP servers as child processes, so the servers live beside the CLI:
  inside the backend container on a Docker node (the config is
  `/app/data/mcp-docker.json`, which the backend writes at every start), on
  the host under the launcher (`backend/mcp-windows.json`, regenerated at
  every start). Corrected 2026-12-05 — this line said "both CLIs are baked
  into the image": since 2026-12-02 (AGENT-PIN-1) Codex is in both images,
  Claude Code in no published one — a published CPU image fetches it at the
  person's pick (`SAUTIUM_CLAUDE_CODE=on-demand`, `backend/agent_install.py`)
  — and only the CUDA image, built where it runs, bakes both
  (`backend/Dockerfile`, `org.sautium.claude-code=baked`). Both configs
  name the same two servers from one builder
  (`desktop/config_manager.mcp_servers`). All heavy work is delegated to
  the backend via HTTP.
- **The SQL tool is in the tree** (`mcp/postgres_server.py`, since
  2026-11-02): before it the launcher and the Docker node ran npm servers
  resolved by name at every agent spawn, and they sent the caller's text
  over the simple-query protocol, where a second statement after the first
  ran too. The query is opened as a cursor (`OPEN … FOR EXECUTE`), which
  PostgreSQL does only for ONE statement that returns rows, inside
  `sautium_query` — a function of the schema, so the tool's login creates
  nothing — in a READ ONLY transaction under the statement timeout, at most
  500 rows.
- **The assistant's own login** (since 2026-11-02). Both servers and the
  API providers' `execute_query` connect as `sautium_assistant`, a role that
  reads the catalogue and nothing else — never settings, keys,
  conversations, friends or the P2P ledgers — writes no table and creates
  nothing. Its session defaults (read-only, 30 s cap) are defaults a
  session may change, so the bounds are the privileges; the backend ends
  the login's sessions when the agents' turns are over, and every start
  re-states its grants (a restore with `--no-privileges` and the LB
  loader's table swap drop them).
- **Lazy connections** (HQPlayer / DB / backend). Connect on first use,
  auto-reconnect on failure.
- **Dual fuzzy matching** (pg_trgm threshold 0.15 + ILIKE). Trigrams handle
  misspellings, ILIKE handles exact substrings. Single strategy left too many
  holes.

### The key's cost ×1000, and the account before its key (SEC-S5, 2026-11-26)

The key is Argon2id t=8000 over 128 MiB (SECURITY-PRE-RELEASE §9.13): a
thousand times the first release's, half its memory and twice its passes —
the same memory traffic a guess, room beside Nano on a 1 GB board. What it
took to make a key cost minutes without the node waiting for it:

- **The account is not its key.** `account.json` exists from the first
  second — the nickname, a sign-in hash (t=8 over 128 MiB: the disk holds
  the key or the password anyway), and a random id the device token is
  derived from in the key's place, so the creating browser is signed in at
  once. The key follows, derived once by one worker
  (`desktop/identity_birth`); what speaks for the node waits for it.
- **Progress without a tick**: Argon2 says nothing until it ends, so the
  worker says one estimate at its start, from a short derivation at the same
  memory (the same board measured 1.9× slower under a memory cap).
- **No reader derives**: the env road derived twice per process inside the
  lifespan — 25–50 minutes of a node answering nothing at every start at the
  new cost; it went with the env road (the master too is an anonymous node).
- **One derivation, NFKC first**: three copies of the Argon2 call read the
  password as typed, so a "й" composed or not was two keys.
- **No version kept**: a key with no account file was made anew (the
  owner's word — only test nodes existed).
- **A key that never existed is no identity to protect (2026-12-27, B-702,
  the owner's decision).** A restart in the key's minutes left an account
  only its password could finish; lost, the way out was `remove --data`, the
  library with it. The account is begun anew instead, by the setup code. What
  makes that safe is the order of two writes: `pubkey` before the key, so
  "never existed" errs closed at a stop between them (median 1.5 ms on ext4,
  measured), and one lock for "lay the key beside this account" and "replace
  the account". The derivation under way cannot be stopped — one C call of
  minutes — so its key finds no account and is dropped, and the next one
  starts when it ends.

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
  snapshot of the git-tracked tree, which `bootstrap.py` installs into
  `~/.local/share/Sautium`. PyInstaller was the obvious answer and the wrong
  one: the launcher's job is to PROVISION and RUN a Python — pip-installing
  torch, spawning uvicorn and the MCP server — and inside a frozen bundle
  `sys.executable` is the bundle and there is no `backend/` to run.
- **Nothing may write inside the bundle.** A venv keeps its stdlib in the
  base prefix, so every child process bytecode-cached into the signed app
  (46 `.pyc` files after one run), and `spctl` then reports "a sealed
  resource is missing or invalid". The runtime is copied out to the data
  root, and the stub execs `python3 -B`.
- **The payload is `git ls-files`, read from the working tree**: tracking
  is the filter (everything a build must not ship is gitignored), the bytes
  come from disk, and a name sweep over the staged payload fails the build
  if that ever stops holding.
- **macOS has no tray to minimise into**: pystray's AppKit backend wants
  the main thread, which Tk owns, so the close button hides the window and
  the Dock tile brings it back; Cmd+Q routes into `_quit` so PostgreSQL and
  the backend are stopped rather than orphaned.
- **Homebrew was the macOS dependency** (PostgreSQL 18 + pgvector, ffmpeg,
  flac, fpcalc), instead of builds the bundle would have to keep patched.
  deno left it on 2026-10-05: Homebrew carries Intel Macs at Tier 3 (no
  bottles), deno's formula then wants a full Xcode to compile, so macOS
  takes Deno's release zip, as Windows always has. PostgreSQL left it on
  2026-12-20 (MAC-PG-1, B-510): `postgresql@18` has no Intel bottle, moves
  its minor and its ICU at the person's `brew upgrade` (18.4 linked ICU 78
  where EDB's 18.7 has 77), and pgvector reached it only through brew's own
  link (B-509). The audio tools left it the same day (MAC-TOOLS-1, below):
  since then a Mac needs nothing from Homebrew.
- **No Mac needs Homebrew for the tools** (since 2026-12-20, MAC-TOOLS-1,
  B-510): ffmpeg, ffprobe and git are Sautium's own static, relocatable
  build (`scripts/macos-tools/build.sh`, the GitHub release
  `macos-tools-<N>`, pinned in `desktop/downloads.py`), fetched by the
  bootstrap before its first clone — git with them, so neither Homebrew
  nor Apple's command line tools (whose `/usr/bin/git` stub opens their
  installer) are asked for; Node is nodejs.org's tarball, as on Windows.
  Not Apple's tools behind their dialog (a gigabyte, Homebrew's burden by
  another name), not dulwich (the updater's every git call rewritten while
  Windows keeps MinGit, for no gain: the release signature is checked in
  Python whatever git fetched the tag).
- **The fingerprinter a launcher fetches is Chromaprint's own 1.5.1 build**
  (2026-12-20, MAC-TOOLS-1): the release image's version, compared on one
  Mac over 338 files of the owner's library — x86_64 printed all of them as
  the amd64 image does, arm64 all but one mp3, which Ubuntu 22.04's arm64
  packages print as the Mac does (eight files checked there; the per-arch
  float of FFmpeg's mp3 decoder, also the Pi's). Chromaprint 1.6
  (Homebrew's 1.6.0, the official 1.6.2) printed 75 of them otherwise: 49
  of the 78 16-bit FLACs, none of the 150 24-bit ones, 26 of the 110
  others. A launcher on either OS fetches the pinned fpcalc whatever PATH
  holds and names it to the backend (`FPCALC` in backend.env), whose
  fingerprinter runs it alone: while it is not there the analysis refuses,
  as with no fpcalc at all, and a release that moves the pin reaches a node
  through the folder's `.pinned` stamp (before this a Mac ran Homebrew's
  1.6.0 where it had one, and Windows any fpcalc it found on PATH). The
  prints a Mac stored with 1.6.0 stay: the content address
  compares by `material.same_material` (BER at most 0.05, durations within
  2 s; equal digests are only the fast path), 1.6.0's worst non-exact print
  in the sample was 0.0083 off and two different recordings are never
  closer than 0.347 — no match is missed and none is wrong; a file
  registered again makes at most one more declaration row in the same
  material group, and no row is rewritten (a seal binds it).
- **A CUE slice, a file fpcalc cannot open and a launcher's stream reach
  fpcalc as the node's own decode, cut 5 s past its window** (2026-12-20,
  MAC-TOOLS-1): fpcalc reads its first 120 s alone, and Chromaprint's own
  builds, on both OSes, open no `.dff`: each went through a WAV of the whole
  file at the source rate (176 MB for 4:55 of DSD64 stereo, some 5 GB for
  20 minutes of 5.1). MAC-TOOLS-1 made it a file of fpcalc's own input, one
  channel at 11 025 Hz through the node's resampler (2.8 MB); IMAGE-FFMPEG-1
  replaced that form the same day, before a release carried it, by the
  source's own samples on a pipe (§ "The fingerprinter is part of the
  format"). Measured on the release image and on a Mac (both arches): the
  cut prints as the whole in every case (13 of 13: three DSDIFF files
  rewrapped from library DSF, long FLAC, wv and dsf files, three slices each
  of a 16-bit APE image and a 24-bit FLAC image); a `.dff` prints exactly as
  the image's fpcalc prints the file, on all three hosts. Durations never
  came from the decode (`-plain`; the scan's). Every ffmpeg that makes it —
  Windows' pinned 9.0.2, the macOS tools' and the image's 9.1 — has
  DSDIFF's `iff` demuxer and the `dst` decoder, so a DST-compressed `.dff`
  decodes; one that does not gives no address (a warning, the analysis not
  saved), never another print.
- **A launcher's fpcalc never reads a provider's bytes** (2026-12-20,
  MAC-TOOLS-1): the decoders inside it are Chromaprint's static FFmpeg 4.4.1,
  which nobody keeps current, so `provenance.chromaprint_stream` hands it a
  spooled stream only as the node's own decode. Measured (MAC-TOOLS-1, its
  form of then) over 8 library tracks (16-bit, 24/96 to 24/352.8, one 5.1),
  each taken as a lossless stream: the print equals fpcalc's on the file in
  all 8 in the release image and in 7 on a Mac, both arches (the eighth
  0.00003 off). A demo stream (Opus 128k, then FLAC, as the demo channel
  lands it) is 0.004–0.011 from its owned file either way and joins it in
  all 8. Since IMAGE-FFMPEG-1 (the same day) the image's fpcalc opens no
  file at all, so there too every print is the node's decode.
- **The backend finds Node by the launcher's own lookup** (2026-12-20,
  MAC-TOOLS-1): `desktop.utils.get_node_executable`, the bundled
  `<root>/node` first, for the AI screens' state and installs
  (`claude_code`, `codex_cli`, the settings routes). The backend's own
  `which("node")` found none on a Windows launcher whose owner had no Node
  of his own — nodejs.org's zip puts `node.exe` at the folder's top, on no
  PATH the backend has — so the Claude Code and Codex screens said
  `node_missing` and refused to install after the wizard had installed
  Node. A Docker node has no bundled Node and keeps its image's, on PATH.
- **An agent's install on the AI screen fetches Node first** (2026-12-20,
  MAC-TOOLS-1, the owner's choice): on a Windows or Mac launcher with no
  Node 18+, Install for Claude Code or Codex downloads nodejs.org's pinned
  build into `<root>/node` (`db_init.install_node`, the wizard's own, one
  fetch at a time) and then runs `npm ci` with it, found by its path with no
  restart (`routers/settings._install_agent`); the state says the download
  first (`node_fetch_mb`). Node had come from the wizard alone, at first
  setup, so a person who picked no agent there, or whose download failed,
  had to install Node and restart Sautium. A failed download ends the
  install with its reason, and no CLI install is tried. `node_missing` is a
  launcher that fetches no Node (Linux) and finds none of 18+: there the AI
  screen and the wizard's Node panel say to install it with the package
  manager, and the wizard offers no download.
- **The flac and metaflac programs are gone** (2026-12-20, B-514): FLAC is
  ffmpeg's own encoder and decoder everywhere, and nothing ran either
  program (`tests/test_media_tools.py` holds it).
- **The launcher's PostgreSQL is the release's pin on both OSes** (since
  2026-12-20, MAC-PG-1 phase 2; B-510, B-513, B-514). Windows: EDB's 18.7-1
  zip and the pinned pgvector build; macOS: the release asset
  `macos-pg-<N>`, EDB's universal 18.7-1 cut to what a node runs and thinned
  per architecture, with pgvector 1.0.0 built against EDB's `pg_config`
  (`scripts/macos-pg/`; `docs/RELEASING.md` § The macOS PostgreSQL asset).
  `pgsql/ARTIFACT` names what the tree was made from; a tree of another pin
  is fetched again, unpacked beside and swapped in whole once the server on
  the data folder has stopped; a node that cannot have it starts on the
  tree of the major it has, and a start cut short is finished by the next.
  A Mac that ran Homebrew's moves at its next start: the text indexes are
  rebuilt once with progress, then `REFRESH COLLATION VERSION`, and
  pgvector's catalog is updated (`db_init.fit_database`), before the
  backend; Homebrew's packages are left and the node says once, in a window
  of its own, that it no longer uses them. Why the rebuild cannot wait: on
  a test Mac (2026-12-20) a database Homebrew's 18.4 made, opened by EDB's
  18.7, failed `bt_index_check` with "high key invariant violated" until
  its index was rebuilt — ICU 78's order is not 77's; the same misorder can
  let a unique index take a key twice, so an index the rebuild cannot make
  stops the start with its name. The data folder is never deleted (B-513):
  a cluster of another major refuses the start before the binaries are
  touched and is left as it is; a folder that is no cluster (no
  `global/pg_control`) is moved aside to `pgdata.incomplete-<time>` and
  said; initdb makes a cluster beside it, renamed into place once whole.
- **The launcher's database reads letters by `en_US.UTF-8`** (2026-12-22,
  LAUNCHER-LOCALE-1, KS-4). It was made with ICU `und` over LOCALE 'C', and
  PostgreSQL 18's pg_trgm asks LC_CTYPE, not ICU, what a letter is: under C
  only the 62 of ASCII, so "Океан Ельзи" had no trigram, the fuzzy search
  found no such name on any launcher and the canon called two spellings of
  one strangers. `en_US.UTF-8` is the one spelling Windows, macOS and the
  image all take (macOS refuses `en_US.utf8`, Windows `C.UTF-8`); the order
  stays ICU's. An existing database is given it in place at its next start
  (`docs/RELEASING.md` § The macOS PostgreSQL asset, "At the first start
  under a new engine"): its catalog row is changed, which PostgreSQL has no
  command for, since a dump and a reload would need the library's size
  again on the disk. Only the eleven trigram indexes depend on it: the
  order, the regexps and `lower()` are ICU's, equal before and after for
  every code point on Windows and macOS. A session opened before the
  change keeps the old letters, and an index it builds is as blind as the
  one it replaces: the rebuild opens its own. Blind, two titles were alike
  by their ASCII alone: a misspelt Cyrillic one like nothing, every
  "… (live)" the same one. So what the canon bound, refused or abstained
  on there is put right once (`canon/letters.py`, `trigram_letters_v1`):
  each recording, release group and artist MBID a blind comparison may have
  given is read again with letters, by the gates of the canon's own passes
  and the MusicBrainz rows the node holds. What fails them goes — the album
  back to its files' own title —, what passes stays as it was, signed, and
  what was missed is the next pass's to find. Luck was right more often than
  wrong: on a library of 42,589 files ten of the eleven recordings that
  failed were of the right songs, their tags garbled or romanized ("RГЄverie"
  for "Rêverie"), so one at its own place and length on an album whose other
  songs stand is kept. The letters gave 8 of its 4,255 albums a release
  group and 108 files a recording. An album whose group was chosen blind
  among several that hold its recordings keeps it (two there).
  Lowering every such binding for the passes to state again was built
  first and dropped: a recording has one row and may stand on many files, two
  albums taken for one were weighed as one, and a wrong artist MBID was
  nobody's to state (`tests/test_canon_letters_db.py`).
  A refusal of MusicBrainz's answer is lifted only where that kept answer,
  read with letters, names the artist: with the refusal gone and
  MusicBrainz unreachable, the canon binds the pair on a slice's word.
- **pgvector's search settings are stated, not inherited** (B-514): 1.0
  turned `hnsw.iterative_scan` on by default (0.8: off), so the launcher's
  `postgresql.conf` and every compose file set it off, and the queries that
  walk on past a filter ask for it themselves. `ef_search` (40),
  `max_scan_tuples` (20 000) and `scan_mem_multiplier` (1) are the same in
  both; IVFFlat serves no index of the node's.
- **The dependency install got an hour, not ten minutes**: the first
  backend start pulled ~1.3 GB of wheels, and a 600 s cap is a guess about
  the link speed. Since 2026-12-19 (FIRST-RUN-1) no install waits on the
  link: the fetch is the launcher's own (four wheels at a time, resumed by
  Range, each checked against the lock), and pip only lays in files on the
  disk (`--no-index`), 30 min a call.
- **`http.client`'s `read(n)` says nothing of a body cut short** (found
  2026-12-19, FIRST-RUN-1): a connection that closes before Content-Length
  ends the read loop with fewer bytes and no error — only `read()` without a
  size raises `IncompleteRead`. A fetch that resumes reads the short end as a
  break (`downloads.fetch_wheels`: keep the `.part`, raise), never as a wrong
  file, and checks the size the server states first (Content-Length, or
  Content-Range's total on a 206).
- **The packaged tree is a checkout, so updates are the launcher's own.**
  The bootstrap makes the data root a git checkout instead of copying the
  bundle's snapshot (which stays as the offline fallback), because the
  update path it needs already exists and is exercised daily: fetch,
  reinstall changed requirements, run new migrations, restart the backend.
  A checkout is then left alone by every later DMG — a disk image must not
  roll a node back to whatever snapshot it happens to carry. (Corrected
  2026-12-05: until 2026-11-12 the bootstrap cloned `main` and an install
  tracked it with no release between it and a work in progress; since then
  the first checkout is the newest signed release, verified by the
  payload's own code against the payload's own list of release keys —
  `desktop/updater.py install-release`, `desktop/macos/bootstrap.py` — and
  the payload seeds an install that cannot reach GitHub or finds no
  release there.)
- **An install that could not clone does not pretend to update**: the
  offline fallback had said "You're up to date!" — a guess worn as a fact.
  `--is-inside-work-tree` also answers for a repository ABOVE the
  directory (`$HOME` kept in git for dotfiles), so it compares
  `--show-toplevel`; and the startup check never shells out to `git` — on a
  Mac without the command line tools that pops the Xcode installer.

### Desktop packaging (Windows, 2026-09-14)

- **Same carrier, Windows shape.** `desktop/build_windows.py` stages a
  python-build-standalone CPython (Tk 8.6; the `.pdb`s — half the archive —
  pruned), a MinGit and the git-tracked payload, and Inno Setup wraps them
  (`desktop/installer/sautium.iss`) into `Sautium-<version>-Setup.exe`.
  `desktop/windows/bootstrap.py` mirrors the macOS one: a checkout in
  `%LOCALAPPDATA%\Sautium\app` (`main` until 2026-11-12; corrected
  2026-12-05: since then the newest signed release, `desktop/updater.py
  install-release`), the payload offline, pip-install
  `desktop/requirements.txt`, start `python -m desktop`.
  `desktop/build_common.py` holds what the two builds share.
- **Per-user, never elevated, runtime used in place.** The runtime takes
  pip's packages directly (the macOS copy-out exists only because a signed
  bundle must not be written into), so the install folder has to be the
  user's own: `PrivilegesRequired=lowest`. Unsigned + per-user also spares
  the user the UAC prompt for an unknown publisher — SmartScreen's "More info
  → Run anyway" is the one warning left. Firewall rules stay the launcher's
  job.
- **Windows' firewall is given an answer for every kind of network**
  (2026-12-27, FIRST-PROMPTS-2, B-622; `desktop/windows_firewall.py`). Windows
  asks about a program where it listens and no rule answers for the network
  the PC is on. Until then the launcher's rules went by port and for Private
  networks alone, and none was for the DHT's (libtorrent opens a TCP listener
  beside its UDP port whatever it is told), so after our own prompt every
  newcomer met Windows' question about "Sautium", and on a Public network the
  one about "Python"; its Cancel leaves a Block that beats our Allow, and the
  phone was shut out at home with no word of it. Five rules by program now:

  | Name | Program | Private | Public, Domain |
  |---|---|---|---|
  | `Sautium (TCP 18000)`, `Sautium (TCP 18000, closed)` | `python312\python.exe` | Allow | Block |
  | `Sautium (TCP 8832,8833)` | `python312\python.exe` | Allow | Allow |
  | `Sautium (network)`, `Sautium (network, closed)` | `Sautium.exe`, every port | Allow | Block |

  An explicit Block is an answer to Windows as an Allow is, and does not stop
  the replies to a program's own UDP, which the DHT lives on (28 cases in a
  Windows Sandbox, build 26100, 2026-12-27, with stand-ins for the two
  programs). They go in by one administrator's prompt the window announces,
  waited for to its end and read back before anything listens; the same step
  takes out the earlier rules by port and whatever Windows' question left for
  the two programs. The rules are read from the registry, by what they say
  and not by name: an ordinary account may read them, and nothing in them is
  translated. A No is kept in the data folder's `firewall-declined.txt`, a
  Cancel in Windows' own question counts as one, and nothing asks again by
  itself; the window's line says what the player's port is on this network,
  with "Let devices in…" where a press can mend it, and hears each change of
  the rules and of Windows' own switches. The step's words run as an
  administrator, and cmd looks for `%names%` in them inside the quotes too:
  each `%` of a path is a loop's letter there, and of a rule's program only a
  plain drive path goes in. Costs: after a No to an update the earlier rules
  by port stay, open to any program; whoever wants the player on a network Windows calls Public
  sets it to Private, "Allow an app through firewall" no longer does it; a
  virtual machine or WSL on the same PC reaches it over what Windows calls a
  Public adapter, and is shut out with the rest. Tailscale sets its own
  adapter to Private, so the tailnet is not. A checkout's launcher runs on its
  developer's own Python and gets no rule: Windows asks about that one.
- **The clone is made in place.** `git init` + `fetch` + a checkout in the
  app dir, not `git clone` into it (corrected 2026-12-05: `checkout -B main
  origin/main` until 2026-11-12, the newest signed release since —
  `install_release`, `desktop/windows/bootstrap.py` `clone_tree`): on Windows the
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
  Sautium.** `pythonw.exe` copied as `Sautium.exe` gives the process its
  name, and rcedit rewrites its icon and version strings: a renamed stub
  still said `FileDescription: Python`, and its `OriginalFilename:
  pythonw.exe` is the mismatch "renamed binary" EDR heuristics look for.
  The `AppUserModelID` makes the pinned tile and the window one taskbar
  button; a named mutex is how Setup refuses to rewrite a runtime in use.
- **CustomTkinter owns the window icon unless told otherwise**: CTk and
  CTkToplevel stamp their own icon 200 ms after creation, so
  `desktop/icon.brand_windows` points both classes' `iconbitmap` at the
  .ico — one place, not an `after(250)` at every Toplevel site.
- **Dependency installs have exactly one owner per interpreter.** The
  updater pip-installed the backend's requirements into the launcher's own
  interpreter with a 300 s cap a torch bump blew; the backend start installs
  its own from a requirements hash, the bootstrap the launcher's — which is
  why `_restart_self` relaunches THROUGH the bootstrap (on macOS through
  LaunchServices: a bootstrap spawned directly was a bare python3 with a
  Dock tile of its own).
- **Testing beside the checkout**: `scripts/test-node.ps1 run` points
  LOCALAPPDATA and APPDATA at a sandbox with shifted ports.
- **Microsoft's C++ runtime travels with no package: each node fetches it**
  (2026-12-21, WIN-VCRT-1). On a clean Windows 11 (Windows Sandbox) the
  wizard's initdb stopped on "VCRUNTIME140.dll was not found", then
  msvcp140 and vcruntime140_1, each its own system dialog: since 2026-03-01
  every launcher's PostgreSQL had run on a redistributable some other
  program had installed system-wide. Read off the PE import tables: EDB's
  zip carries none of the runtime beside its programs (initdb and postgres
  load ICU, which imports msvcp140); the two interpreters carry vcruntime140
  and vcruntime140_1 but not msvcp140, which libtorrent (the launcher's),
  torch, mojimoji and four more of the backend's wheels import. Running
  `vc_redist.x64.exe` elevates, and Microsoft's terms forbid carrying the
  DLLs, so `desktop/vc_runtime.py` downloads the pinned redistributable
  from Microsoft, reads the x64 runtime's cabinet out of its WiX Burn
  container with zlib (MSZIP; the payload's id differs between versions, so
  the manifest names it) and places the DLLs app-locally on every Windows
  node, whatever the machine holds: into a new PostgreSQL tree before it
  runs (one without them is never swapped in) and into `pgsql/bin` at every
  start (a tree in place that cannot have them runs on the machine's own
  while its server loads that, said; otherwise the start stops with the
  download's line), beside `python312/` and the installer's runtime
  (without them the backend and the DHT start, said in the log). Over
  python.org's own vcruntime140 pair too since 2026-12-22 (14.42, where the
  wheels are linked by up to 14.52); the launcher keeps the pair it runs on
  (`vc_runtime`'s own words). The
  lists of DLLs are one reading of the import tables: a moved pin or lock
  is read again (`docs/RELEASING.md` § The package locks).
  The launcher sets `SEM_FAILCRITICALERRORS` before its first child
  (`utils.fail_critical_errors`), inherited by every program it starts: a
  DLL the loader cannot find ends the program with 0xC0000135, which
  initdb's line names, instead of a dialog it waits behind.

### One launcher, and a start that was cut (2026-12-23, INSTALL-1, B-585)

- **One launcher a data folder** (`desktop/one_launcher.py`). Closing the
  window hides it in the tray, so a person who meant to end Sautium clicked
  the shortcut again, and the second launcher took the first one's backend
  for an orphan and stopped it. The system's lock on `launcher.lock` says who
  is first, and the second brings that window forward (a named event on
  Windows, a FIFO elsewhere) and ends. Setup's named mutex could not serve:
  it is one a session, whatever the data folder, and a Mac has none. The
  first hide is said in the tray, once a node. Both bootstraps hold the same
  lock while they set the tree up.
- **A port another program holds is named, never swept.** With one launcher
  a data folder the sweep can tell its own by the process: a Sautium backend
  of this data folder whose launcher is gone is stopped, on the port or not
  on it yet; anybody else's program is left alone and named to the person.
  PostgreSQL's port is asked the same way where our server did not start.
- **A move of the tree is written down before it begins**
  (`updater.MOVE_MARK`, in `.git`). `git reset --hard` lays files one by one
  and moves HEAD last: cut by the power or its own time, it left files of two
  releases and an `index.lock` past which no later git got, and the services
  ran on the mix. The next to come — the updater, the launcher's start, a
  bootstrap of the installer — finishes it, or undoes it where it cannot
  (`updater.settle`, offline); where neither works nothing starts, and the
  window says so with Try Again. The files are on the disk before the record
  is struck off, and an index the power damaged is made again from HEAD: git
  sees to neither. The update button over such a tree finishes the cut move
  and comes back as a new process, as a start does. Where the installed
  bootstrap is older than all this, `desktop/__main__.py` puts the files back
  at HEAD's version before it imports the launcher, with git alone (since
  2026-12-26): each start ended in "cannot import name 'proxies'" until then. The host agent's update
  does the same with its own record (NODE-RUNTIME § the host agent), and puts
  nothing back where the files never moved.
- **What is laid by copying is whole or not there.** The macOS runtime and
  payload copies, the backend's Windows Python and the payload over an
  installed tree are made beside and renamed, or carry their stamp last: a
  set-up closed half-way was taken for a finished one by the next start. What
  the set-up runs (pip, git) ends with its window, which frees the folder.
- **What a rename or a record vouches for is on the disk before it** (since
  2026-12-29, POWER-CUT-1; `config_manager.flush_tree`). NTFS keeps names,
  sizes and renames in its journal, and a file's bytes reach the disk when the
  system writes them, some time later: the light going out in a first
  installation left PostgreSQL's tree, the backend's Python, its packages or
  the media tools at their right length and full of zeros, behind records that
  said "whole" to every start after. One function puts a tree there, and each
  record and rename follows it: `pgsql/ARTIFACT`, pgvector's control file, the
  C++ runtime's names, `python312/`, `.sautium-backend-deps`, `laid` in
  `ml/state.json`, the media tools', Node's and a Mac's tools' folders, the
  bootstraps' `.launcher_deps` and their copies' stamps. `pg_hba.conf` and
  `postgresql.conf` go by `write_whole`, and a start makes one that holds
  zeros again. pip renames each package into place itself and calls it
  installed by its folder's name, so a pip that was cut is told by a mark of
  ours: `.sautium-laying` in the backend's site-packages, the missing
  `.launcher_deps` in the launcher's; the next lays every package it was at.
  What an earlier release left damaged comes back where it can be told: a
  package by the digests its own RECORD holds, asked when the backend ends at
  its start or the model stack's check fails. A `pgsql/` or a `python312/`
  that such a release left full of zeros is not told from a whole one: its
  folder deleted, the next start brings it.
- **The first run is done once its account is on the disk** (since 2026-12-29,
  POWER-CUT-1). `first_run_complete` was saved as Start was pressed, and the
  account written after the media tools were fetched: cut in between, the node
  asked nothing again and made itself a random identity. The account is
  written first, before anything is asked of the network, and the word after
  it (`wizard._first_run_told`).
- **PostgreSQL is waited for as long as its server lives.** After a hard
  power-off it replays its journal and answers "the database system is
  starting up": the launcher's limit of about a minute ended starts that were
  going well. Measured on PostgreSQL 18 with the launcher's own settings
  (`max_wal_size` 4 GB) at 60 MB/s: ~16 MB of journal a second, so a full one
  is about four minutes. The start says what it waits for. A server still
  closing, asked to by a launcher that is gone, is waited for to its end
  before another is started on its folder, and a `postmaster.pid` that names
  no server of ours — its number given to another program after a reboot — is
  removed instead of believed (`db_init._running_postmaster`, the one rule).
  A backend past its two minutes is waited for again by Try Again, never
  stopped for it: it may be in the middle of a data migration.
- **A set-up that failed is tried again by the button that began it**
  (J1 of PRECHECK-1). Start stayed grey for good and the X did nothing, and
  with one launcher a data folder a second start only brings that window
  forward. The account step's answer is kept in the wizard until the
  installation is done, never in the config: that is saved, and goes into the
  report. A bootstrap whose set-up failed lets the folder go for the same
  reason, and says a missing network in words of its own (pip's last line is
  "No matching distribution found").
- **A restore chosen in the first set-up is owed until it is done**
  (`restore_pending` in config.json): one that failed left a new, empty node
  that never spoke of the backup again. The window offers it at each start
  until it is restored or declined.
- **Not covered**: a database change that fails after an update leaves the
  node down with its reason said, since the launcher has no copy of the
  database to go back to, as the host agent has; that way back is a slice of
  its own. The locks, the cuts and the waits are tests with real processes on
  Linux; on Windows only the lock, the named event and the quoting of the
  firewall command were run by hand (2026-12-23), and no launcher and no
  installer with any of this ran on a Windows or a Mac before the release.

### The machine of the person who installs it (2026-12-26, INSTALL-2)

What a checkout on the maintainer's machines never met: an account's name, a
proxy, a long path, a first start with no network.

- **PostgreSQL's programs on Windows get ASCII folder names alone**
  (`desktop/pg_path.py`). They are narrow programs: a path reaches them in the
  machine's code page. Run on Windows with code page 1251 and PostgreSQL 18.7:
  under a Greek or Japanese user folder initdb did not find its own programs,
  and under a Cyrillic one, whose letters the page has, it stopped on
  `invalid byte sequence for encoding "UTF8"` all the same, since it hands the
  server the path of its share folder as the text of an SQL statement. Programs
  and data both lie under the user's folder, so no Windows account whose
  folder has a letter past ASCII could be set up, and it was said only after the
  downloads. The names they get are the short ones NTFS keeps
  (`C:\Users\7D52~1`), or, on a volume that keeps none (`fsutil
  8dot3name query` says), a junction to the data folder in a
  folder of ProgramData this account alone may write; one this account cannot
  read (made by a start as administrator, or for another account) is replaced,
  the old one left where it lies. `SHOW data_directory`
  is then ASCII too: the old answer came in the machine's code page, which the
  UTF-8 connection refused in the middle of a restore. Where neither name can
  be had the start says so before it downloads.
- **A path past 259 characters is opened in Windows' extended form**
  (`file_stat.openable`, `\\?\E:\…`), unless an administrator switched long
  paths on for the machine, which a program may not count on. The walk lists such a
  file (the limit is the opener's) and could not stat it: it was taken for one
  gone between the two and left out with no word, while a folder past the
  limit was said as unread. Box sets of classical music reach it: of five
  files made so, one came in (Windows, a Python with its long-path manifest
  taken out). The form comes from the walk and from
  `settings.translate_to_local_path`, which every reader of a library's file
  asks already, so mutagen, soundfile, ffmpeg and fpcalc take it with no word
  of their own, and the catalogue keeps the path as a person writes it.
  HQPlayer is given that plain path: whether it opens one so long is its own
  affair, not seen yet.
- **An address of this machine or of its network is never asked of a proxy**
  (`desktop/proxies.py`). A work or a school machine names one, and Python's
  clients take it for the loopback too (urllib heeds Windows' "not for local
  addresses" alone, httpx only NO_PROXY): the launcher asked the proxy for its
  own backend, was refused, and never saw it start though it ran; the
  assistant's tools, the CLI, HQPlayer Embedded's log and a model
  server of the owner's own went the same way. Loopback, private, link-local
  and shared (a tailnet's) addresses and names only a home network has go
  straight, a peer among them; everything else goes as the system says.
  The node's own backend is asked by one opener a process with no TLS handler
  (`proxies.BACKEND`): one made at each call read the machine's certificates
  each time, 39 ms on Windows.
  Everything aiohttp asks (chat, the relay, the mailbox) reads no proxy at all
  and goes straight to the internet: behind a proxy that lets nothing past
  itself a node has no chat, as before.
- **A bundled copy is a checkout as soon as GitHub answers**
  (`updater._adopt_copy`). A first start that could not fetch a release laid
  the installer's own files, and that node took no update again: its button
  read "Refresh Registries" and only another installer moved it. Now the
  launcher's own check at each start, beside the start, makes a repository
  beside the files, fetches and verifies the release they are of by the same
  chain a first clone walks, and names HEAD last; the files an installer
  carries (`backend`, `desktop`, `mcp`) stay as they lie, since the node runs
  on them, and so does everything that is none of the release's. The release's
  other files are written, again where they differ: a full disk or a power cut
  left empty ones, which the next check took for the person's edits. From then
  on it is any launcher's checkout. Both bootstraps lay the tree in place too:
  a Mac's used to delete the whole folder first, PostgreSQL and Node with it,
  before it knew whether a release could be had. What the copy has under those
  three folders and the release has not is removed, its list in the
  bootstrap's log (`updater._clear_the_copy`), nothing git ignores among it: a
  migration taken back would have been run. Nor does a copy laid over another
  take that (`NODES_OWN` of each bootstrap, held to `.gitignore` by a test): a
  provider plugin its owner had put there went with the folder. And a copy
  whose checkout was cut is a copy still: the launcher starts on it, where a
  bootstrap took git's lock for a cut update and, with no network, laid the
  installer's files again.
- **git on Windows goes through a junction as through a folder**: it lists what
  one leads to as the tree's, and lays its own files there. So a listed name is
  deleted only where its folder resolves inside the tree
  (`updater._in_tree`), and a junction where the release has a folder is
  removed before git lays anything, what it leads to left as it is
  (`_part_junctions`, since 2026-12-26).
- **The looks for updates and the update take the tree in turn**
  (`updater._in_turn`). The look at the start does not take the button; one
  that lagged went on after the update the person had made meanwhile and put
  the old release back.
- **What a power cut leaves of `.git` is made again**
  (`updater._mend_repository`). git flushes little of what it writes there,
  and one file left empty or full of zeroes (the index, `HEAD`, the config,
  the branch) ended the updates for good, with words about the internet
  connection. The check makes each again: they say what every installed tree's
  do, and a lost branch is at the release the files state, by origin's signed
  tag of it. Where that is gone too the window says the record is damaged and
  sends to support: the release is never guessed, nor taken from files a cut
  move left of two versions. A probe that takes no fetch is made anew once.
- **git goes by the system's proxy** (`proxies.for_child`), which it reads from
  the environment alone, and where that fails once more without it
  (`updater._ask_origin`), as every launcher before asked: a proxy that takes
  no git must not end the updates that arrive past it. Both within one wait,
  and the road that answered goes first at the check's next question; one that
  sends nothing for five minutes is given up (`http.lowSpeedTime`), where a
  stalled fetch held the tree for its half hour and the other road was never
  tried. On
  Windows git takes a certificate whose revocation nobody answers for
  (`http.schannelCheckRevoke=best-effort`), as every other client of the node
  does: an antivirus or an office that reads TLS signs such ones.
- **A launcher's node says its release, not a commit.** Each check for updates
  dropped the ref of the release it is on, which `updater.head_release` reads:
  from the second start after an update on, the start line, the diagnostics, a
  backup's manifest and a scrobble named "commit f2d70b01a2c4".
- **A command typed by hand on a launcher's host finds its node.** On a Mac
  every `python -m …` of the backend ended on "No module named 'desktop'": the
  launcher gives its backend PYTHONPATH, a shell does not. The path file
  Windows' embedded interpreter had gets a Mac's `runtime` too
  (`python_env.ensure_project_pth`). `backend.env` names the port, since
  `cli scan` and `pairing` asked 8000 of a node on 18000, and `pairing` printed
  the Docker node's 8800 in its link. `cli` reads that file as `backup` does:
  it took `config`'s default database, a Docker node's on a host with both.
- **pip hears nothing the person set for their own** (`--isolated` beside the
  switched-off configuration file): with `PIP_REQUIRE_VIRTUALENV` in a
  developer's environment the first start ended on "Could not find an activated
  virtualenv", and `PIP_TARGET` or `PIP_USER` lay the packages elsewhere.
- **`DEBUG` is not a word of ours.** `config.Settings` reads each field from
  the environment by its name and a launcher's node inherits its person's:
  `DEBUG=*` or `DEBUG=release`, which other programs ask for, stopped the
  backend before it started, and `DEBUG=true` wrote every SQL statement into
  its log. The switch is `SAUTIUM_SQL_ECHO`.
- **The shipped tree starts in the suite** (`tests/test_shipped_tree_db.py`,
  six seconds): the payload's folders alone, by the launcher's own code, in the
  home "Олег О'Браєн Jr", with a proxy and `DEBUG` set; a scan, the commands
  typed by hand and the assistant's tools. Every fault above but Windows' own
  shows there, and none showed in a checkout.

### CLI agent sign-in without a console (2026-09-09)

- **The console was the only interactive thing about either login.** Both
  CLIs finish their OAuth on plain pipes (no pty, no ConPTY): they print the
  link, open the browser themselves and exit 0 with the credentials stored
  where the chat turns read them. `desktop/agent_login.py` drives that
  process for the wizard and the backend alike.
- **Claude prints one URL and opens another.** The printed link redirects
  to a page that shows a code, while the browser gets a `localhost`
  redirect: on the machine running the CLI a click on Authorize completes
  the login, and the printed link plus the code written to the CLI's stdin
  is the path for a browser elsewhere. Measured by capturing `$BROWSER`.
- **Codex has a device-code flow** (`codex login --device-auth`). Inside a
  container it is the only flow that can finish (the browser cannot reach
  the container's localhost:1455), so the backend forces it there.
- **`codex login` is a logout first**: it deletes `auth.json` the moment it
  starts (measured on 0.149 and 0.153); `claude auth login` keeps the old
  credentials until the new ones land. A cancelled codex re-authorization
  leaves the node signed out, and the row says so.
- **Docker signs in from the Web UI.** With the CLI in the image,
  `host_unsupported` shrank to "a container without the CLI" (corrected
  2026-12-05: this line said "both CLIs are baked into the image"; since
  2026-12-02, AGENT-PIN-1, a published image carries Codex and fetches
  Claude Code at the person's pick, `backend/agent_install.py`, and only the
  CUDA image built where it runs bakes both). The sign-in process runs as
  the agent user like every chat turn, which is what puts the credentials
  in the mounted HOME — the node's own `./data/claude` / `./data/codex`
  since 2026-11-16 (B-94), the host user's before.
- **Completion is an event, not a poll.** The driver's reader thread wakes
  the settings SSE stream on every parsed change and on exit — the wizard's
  2-second credential poll is gone. A 15-minute deadline kills an abandoned
  sign-in (`agent.signin_timeout`).
- **Rejected: writing the credentials ourselves.** `claude setup-token`
  yields a one-year token with no refresh that Sautium would have to keep;
  `.credentials.json` is undocumented (a Keychain entry on macOS), and
  performing the OAuth flow with the CLI's client id ourselves is neither.
  The CLI-driven login is the supported surface.

### Updates are signed releases (2026-11-12)

- **A launcher takes a release, never a branch tip.** A release is a signed
  annotated tag `v<major>.<minor>.<patch>` on a commit of `main`
  (`docs/RELEASING.md`). Threat (1) of the security design: a push the
  maintainer did not intend — a leaked token, a phished login, a misled
  agent holding the push credential — used to reach every installed
  launcher at once. It now reaches none without the release key's
  signature.
- **Verified in the launcher's own Python** (`desktop/release_verify.py`,
  SSHSIG over the tag object with `cryptography`), not by `git verify-tag`:
  MinGit, the git the Windows installer carries, has no `ssh-keygen`. Two
  key types, `ssh-ed25519` and `sk-ssh-ed25519@openssh.com` (FIDO2); for
  the latter both the user-presence and the user-verification flags are
  required, so a touch alone is refused. A real signature from the owner's
  security key is a fixture.
- **The chain walk (2026-11-14).** With the installed list alone, a
  rotation revoked nothing for a launcher below the rotating release: a
  thief of the dropped key signed a higher tag on top of the rotation, and
  every launcher still on the old list took it. `updater.walk_chain` goes up
  from HEAD (a first install: from the payload's stated version and list),
  oldest first, verifying each release against the list of the newest
  release it descends from; the offer is the highest release so reached
  that the installed list verifies too, so a rotation takes two updates.
  `scripts/release.py` walks with the same function.
  - **A fork takes nothing above it.** A rule keyed on version order lets
    the thief, who picks the version, make the owner's rotation the "fork";
    two releases that verify on the same release and do not descend one
    from the other are both left, and nothing above their common release is
    offered until one tag is gone — a denial of updates, which a push
    credential gives anyway, never a thief's release installed.
  - **The installed release states its version**: a tag HEAD contains is
    the installed release only when its commit's `desktop/build_common.py`
    states that version and it is not above the one HEAD's tree states —
    otherwise a stolen key's tag on the installed commit hid every release
    below it, the rotation included.
  - One admission gate for tag objects (`updater.admitted`, 64 KiB).
- **A release is fetched only after its tag verifies**: tag objects go
  into a probe repository (`--depth=1 --filter=tree:0`) and only a verified
  release is fetched, with its history. The first cut fetched every `v*`
  tag's whole history at once, and one name a filesystem cannot store
  failed the fetch for every release beside it.
- **Judged newest first down to the installed release**: a version is never
  taken backwards, a newer signed release that does not descend from HEAD is
  a rewrite (refused and said), and the move goes to the verified commit by
  its id, never a ref name.
- **A reinstall moves, and only a newer installer does**: running
  `install-release` over an existing clone with the payload's list
  re-trusted a rotated-out key.
- **Unsigned history is the floor**: `v0.1.0` and `v0.1.1` were
  lightweight tags GitHub created for a release whose tag origin lacked;
  nothing at or below 0.1.1 is a release (`updater.FLOOR`).
- **The transition.** Launchers on the previous code followed `origin/main`
  and reached this code that way; the first signed release, `v0.2.0`, was
  tagged on 2026-11-15. Every rewrite is refused now, signed or not.

### The updater mirrored origin/main (2026-09-12 – 2026-11-12)

Superseded by signed releases (above). Kept for the rewrite lessons.

- **`git pull` dies on rewritten history** (`Need to specify how to
  reconcile divergent branches`, git ≥ 2.33 with no `pull.rebase`), leaving
  a node on "Update failed" forever; the mirror updater fetched and reset
  instead, and moved anywhere but forward only from a tip origin had handed
  it (`refs/sautium/mirrored`), so the developer's unpushed commits were
  never one click from a `reset --hard`.
- **The purge reaches the node's disk last**: `reflog expire` + `gc
  --prune=now` must run AFTER the tree diffs against the old commit
  (requirements, migrations, launcher code) — the first draft compacted
  inside the reset and those diffs silently answered "nothing changed".
- **The button is the update flow's state.** The first live rollout
  produced "Update failed" for an update that had succeeded: the button was
  re-enabled when the dialog opened, a second click ran a second `git pull`,
  and concurrent fetches each appended to FETCH_HEAD. The button is taken
  from the start of a check until the flow ends.
- **Order of a rewrite.** The new updater must be ON the nodes before the
  force-push (confirmed on the support desk by each node's `node.started`
  commit), then rewrite. Moving the repository to another account is a
  second break: the remote URL sits in every clone's `.git/config` and in
  both bootstraps and the updater — it needs a bridge commit on the old
  remote that repoints `origin`, and the old repository left alive as a
  frozen redirect.

---

### Node backup and restore (2026-09-13)

Product A of `docs/design/BACKUP.md`: one encrypted `.sbk` per node — the
`pg_dump` of everything but the `mb_*` data plus the identity documents.
Keyed first by the account password through Argon2id in a salt domain of
its own; since 2026-11-26 (SEC-S5, format v2) by an HKDF of the identity's
seed: made and restored with no password by a node that holds the identity
(the disk that holds the seed holds the database), a v1 file refused with
its words. What building it taught:

- **SecretBox has no associated data.** "Header authenticated as AAD" needs
  an AEAD (libsodium's XChaCha20-Poly1305 through `nacl.bindings`). Every
  chunk carries the header digest as AAD, so a header edit fails chunk 0 —
  and the KDF parameters are pinned, so a header cannot ask the reader for
  16 GiB before the key is even tried.
- **A tar cannot stream an unknown-length member** (pg_dump's size is known
  when it exits): framed records inside the encrypted stream write and read
  sequentially with no spool, and truncation is detected because `END` is
  authenticated plaintext.
- **Counts and dump from one snapshot** (`pg_export_snapshot()` +
  `pg_dump --snapshot`): the manifest's counts match the restored tables
  exactly even while the node writes.
- **jammy's `postgresql-client` is PG 14** and refuses to dump an 18 server:
  the image installs `postgresql-client-18` from PGDG.
- **A non-superuser restore** needs the extensions pre-created by the admin
  role and `--no-comments` (`COMMENT ON EXTENSION` is owner-only and aborts
  `--exit-on-error`).
- **Stage, then swap**: restore into `<db>__restore`, migrate there, rename;
  a database with own data survives as `<db>__previous`. Nothing is dropped
  that was not confirmed.
- **The private seed never enters the file.** Since 2026-11-26 the identity
  comes first — made anew, or brought by its identity file, which carries
  the retired keys too — and the backup opens by it.
- **Launcher and CLI, not the Web UI (2026-09-14).** The first cut had a
  Backup card in Settings › Library with a job inside the backend. Removed
  the day after: a browser cannot receive the file and the password belongs
  where the file lands. The launcher button now runs the same
  `python -m backup create` the weekly task runs, so there is one
  implementation; the playback hold survived the move as a PostgreSQL
  session advisory lock the backend holds while playing and the job waits
  on — event-driven and self-releasing when the backend dies. (Corrected
  2026-12-05: since 2026-11-19 the Web UI has "Back up now" again —
  `backend/backup_job.py` + `backend/routers/backup.py` run the same CLI
  as a child of the backend; with no password since 2026-11-26 and the file
  kept on the node, no route serving it, both reasons above are gone.)
- **Share export = the sync payload in a file (2026-09-14).** Product B
  reuses the seed bundle's builders and the sync's import gate; the
  container is gzip'd JSON lines with a signed trailer (a 1.7 GB export
  cannot pass through memory), imported in two passes — verify the whole
  file, then apply — since a streamed import cannot take anything back. Valerii: "what I know" is more than "what I
  analysed" — the file carries everything sealed the node holds, the seals
  keeping authorship straight.
- **A launcher-spawned child must not spawn git (2026-09-14).** An export
  hung forever: on Windows git's own child kept the pipes of `git
  rev-parse` open past the timeout, so `communicate()` waited on the reader
  threads for good (py-spy showed it). `current_commit` reads `.git` itself.
  Same lesson for the runner: the child's stderr rides the stdout pipe —
  a second pipe nobody drains is a 4 KB deadlock waiting for a chatty child.
- **Life-data merge = keyed union, and play stats are derived
  (2026-09-14).** Product C (`backend/life_merge.py`) streams the dump once
  through `pg_restore --data-only -t …` into a scratch schema inside the live
  database, so the union and its rollback are one transaction and nothing
  decrypted touches the disk. Sessions cannot be recomputed from history, so
  they merge by uuid; and the incrementally kept `local_play_stats` had
  drifted (567 of 2,205 tracks counted a skip's seconds as listening), so the
  table is derived from history by one statement (`backend/play_stats.py`)
  — two histories merged in either order give one answer.
- **An identity member is a name the identity folder holds (2026-11-03).**
  The restore took a member's name as a path once it had no `..` and no
  leading `/` — a check of POSIX names Windows' path rules do not share. One
  rule (`node_backup.identity_member`) serves the writer and both readers:
  the folder's files and each retired identity's, these exact strings.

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
  turned "next attempt in six hours" into "about a minute". The copy names
  the next attempt only where a retry is all it takes: while no node holds
  the data, the timer says nothing about when it arrives, and "on schedule
  at 20:02" read as a promise (2026-10-07).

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
- **The Host guard learns its addresses from the interfaces (2026-09-21)**
  (`tls_gen.detect_own_ipv4s`, Tailscale's 100.64/10 included); an IP
  literal it does not hold is re-checked against them at most once a
  second (a tunnel started after the backend); names are never resolved.
- **A request is judged on the scope uvicorn routes on (2026-11-03).** The
  signature need is decided on `scope["path"]` and the signature covers the
  request-target as sent (`serving.request_target`); `request.url` is
  rebuilt from the Host header — on some Starlette releases with a path
  other than the one routed.
- **A signature is taken once (2026-11-03)**: remembered while the window
  could still take it, on both clocks, and refused a second time
  (`replayed`); given back when its client left before its body arrived (a
  browser resends after a cut connection). Every signer draws a nonce per
  request, so the same press twice in a second is two requests.
- **What a request may cost before it is judged (2026-11-03).** The door
  (`auth_hmac.HMACAuthMiddleware`, pure ASGI, outermost) decides everything
  the headers decide — the signature included, over the body's declared
  digest — before a byte of a body is read; then a signer's body is read
  from a budget only a key holder reaches (12 MiB), every other from a small
  one (64 KiB), so bodies nobody signed cannot fill the budget the owner's
  changes are read from. The first cut read every body first — one shared
  budget anyone could hold.
- **A fresh node's account needs its setup code (2026-11-05)**: whoever
  reached an account-less node's port first could create one and own the
  node. A one-time code goes to the log and to `setup_code.txt` in the
  identity folder; since 2026-12-27 it lives until the account's key does and
  begins an account without one anew (B-702). Not a loopback rule: in Docker every request comes from
  the bridge gateway.
- **Wrong passwords shut the login door for a while (2026-11-05)**: past
  five in a row a delay doubling to 15 min, one count for the node (behind
  Docker every request has the bridge's address), so a crowd at the door
  delays a new sign-in, never a browser signed in already.
- **portmap maps the peer surface and nothing else (2026-11-03)**: a port
  only when it answers /health over TLS saying `sautium-peer`.
- **A paired browser is the owner: changes are said and undone, not asked
  (2026-12-01, STEP-UP-PIN-1 §7, the owner's decision).** From 2026-11-18
  four changes that act outside the node (the AI key, an agent's sign-in,
  the email, an invite link with rights) took the password or the host's
  pairing code; on the master (no password) Claude's sign-in met a sheet
  that let nothing be typed. A PIN with a lockout was designed and
  declined: the friction blocks an inexperienced person, and the step-up
  guarded little the token does not open already. The pairing door is the
  boundary, the node cannot tell paired browsers apart (one token), and
  WebAuthn needs a secure context the LAN Web UI never has. So each change
  is a report on every page until seen (`report_change`), undone where it
  shows. Still asked: a change of who the node is (`vouch_identity`) — a
  token every paired browser shares and that never expires must not rotate
  the identity.
- **A paired browser hands the node to another browser (2026-12-13, B-424,
  the owner's word).** His iPhone: a QR opened Chrome, and Safari got in
  only because that node had a password; on a node with none the phone had
  nothing to give. A paired browser holds the token already, so a code it
  makes gives nothing it could not: Profile › Add a device makes a sign-in
  link as it opens — the host's code's length and minutes, one use, one at
  a time, bound to the token that signed its request (one "All other
  devices" ended on the way makes none: review round 2). One way on every node, his
  word of the same day: a friend scans the QR on the owner's phone, listens,
  and the owner signs every other device out after (the friend's own Sign
  out › This device only makes his browser forget the token) — the sheet never says whether the node has a
  password, never shows the host's own code (nor copies it), and its
  making is not reported (the owner is looking at it); its use is, with
  the address (the link escaping is what it adds to the threat model). It
  stays a pairing and nothing more: `vouch_identity` takes the host's code
  alone, so a link never changes who the node is.
- **"All other devices" acts under the token that signed it, and the
  links keep a record of their own (2026-12-13, AUTH-LOWS-1, B-427,
  PAIR-LINK-1's review round 2).** Before, a sign-out checked under the old
  epoch could reach its act after another had moved it: it moved the epoch
  again, and its signer took the newest token. Every paired browser holds
  the one token, and the middleware checks the headers before it reads the
  body, so a device the owner had just signed out could stay in that way.
  Now the act is bound to the token's digest the middleware checked, as
  the link's making is (`device_auth.sign_out_others`). A request whose
  token ended on its way moves nothing and gets `already`, a 200 with no
  token. It is a 200 and not a 401 because the browser's other tab that
  came first may hold the new token. The page reads `already` as signed
  out (the gate) where its stored token did not move on. Where it did, the
  tap goes once more under the token it holds now, and that answer
  decides: a moved token is not known to be the newest one, nor to have
  signed the others out (review). A second tap on one page never reaches
  the node: `onceInFlight` holds the whole flow. The link codes moved from `pairing_codes` to
  `sign_in_link_codes`, which keeps the newest 256. In the shared record,
  about 1 024 opens of Add a device pushed the host's older codes out, and
  a stale QR's code was then counted as a guess.
- **Every signed request asks its token again once its body is in
  (2026-12-14, AUTH-LOWS-2, B-431, AUTH-LOWS-1's review F4).** The
  middleware checked the device token at the headers and read the body
  afterwards, within up to 120 s, so a device about to be signed out
  could hold a change open across "All other devices" (a setting, an
  invite link with rights, the AI key, an agent's sign-in) and have it
  land after. Now `auth_hmac._admit` checks the token again after the body
  and before the app; a token that ended in between gets the headers'
  refusal of a dead token (401 bad-sig), so the page needs no new word:
  the signed-out device meets the gate, and the owner's own tab, holding
  the new token, sends the request once more under it. One more derivation
  from process memory per signed request, about 2 µs; no database (on a
  node with no account yet, one more look for its account file, as the
  first check makes). A request with no body is checked twice in one
  moment. That check is the general guard of every signed route; past it
  is the app's way to the act — a middleware's task, a thread pool, the
  route's own awaits — which no body holds open, but which a device
  flooding the node's threads with slow requests can stretch (the review's
  F1), and two requests signed by one token can both pass it before
  either acts.
- **A change that outlasts a sign-out asks its token at its write
  (2026-12-14, AUTH-LOWS-2, the review's F1, the design session's word).**
  The AI key, an agent's sign-in (its start, the Claude code's paste, the
  Codex device code's read), the account email, an invite link with
  rights or a widening (every link and every edit pass through it), the
  ListenBrainz token (connect and disconnect), Accept of the network's
  terms (an assent nothing undoes, which the notary signs under) and the
  machine's stop, restart and turn-off (the node stays down until someone
  at the machine starts it) each write through
  `routers/auth.act_as_signer` → `device_auth.act_under`: under one
  process lock (`_grant_lock`) the token that signed the request is
  checked against the token of now and the write runs, and every epoch
  bump (`bump_epoch`, `sign_out_others`' check and bump) and every
  account written or taken back (`_place_account`, `_undo_account`) takes
  the same lock. A sign-out is therefore wholly before an act's check or
  wholly after its write; a refused act gets the door's 401 bad-sig. A
  lock, not a transaction: the epoch lives in the database, but half the
  writes are not (a file, a process spawned, a request to the host agent).
  Under it runs only the act's commit (the second review, 2026-12-14):
  what is slow comes before — a CLI resolved and its install checked, the
  ListenBrainz token validated, the machine's refusal read — or after —
  the AI state, the sign-in's diagnostics event, the Worker's word on a
  new email, whose write keeps the flag only while the file still names
  that address. The Claude code is taken under the lock and written to
  the CLI under none, one code per prompt the CLI shows, so a CLI that
  stopped reading blocks no lock and its pipe never fills (on Windows a
  pipe blocked its writer after 3.6 KB, eight pastes); on the AI screen
  the paste row stays where it was, disabled, saying "Checking the code…"
  until the CLI asks again or ends (the owner's word, 2026-12-14). Measured holds: a
  few rows or a file, 0.6–2 ms; a spawn, 0.6 ms median on Linux and 3 ms
  on Windows (claude.exe's first, 15 ms). The loop never takes the lock:
  the sign-out, a rotation's epoch bump and an account's creation run on
  the grant lane (`db_pool.in_grant_lane`), one thread and a pool of their
  own, so neither the node's busy threads nor its full pool hold a
  sign-out back, and an act's hold delays that sign-out alone (an act held
  2 s: the loop's longest gap 2.4 ms). A boxed change
  refused there had its box opened: the page's resend under the new token
  meets `channel` and is sealed afresh (`boxedPost`), so no new word.
  `mint_link` needs no lock: its link carries the grant, which `take_link`
  compares. Each of these routes is signed; an open route never reaches
  the helper.
- **What a token started ends with it (2026-12-14, AUTH-LOWS-3, B-442,
  B-443, B-444's first half).** Three things a request starts outlive its
  token's checks: an event stream (`/api/events`, a chat reply), an
  agent's sign-in under way (the Codex device code read before the
  sign-out could be typed after it and sign the node into an account of
  the signed-out device's choosing), and the Last.fm connection under way
  (its callback on the nonce). Each now keeps the token that started it —
  the middleware's `state.token_digest`, with `state.token_lives`, the
  door's own check — and ends once that token is no longer the token of
  now. The word is one event: `device_auth.on_grant_change`, said by every
  change of the grant (`bump_epoch`, `sign_out_others`, `_place_account`,
  `_undo_account`) after its commit, outside `_grant_lock`, in the thread
  that made it, before the new token is handed out. No timer and no poll.
  The streams: each loop with a signed stream asks its streams again on
  the loop and ends the dead ones as a server's stop ends them (a
  completed response); a stream whose route was still on its way at the
  change asks as it starts, after it is in the record, so none slips
  between. The page reconnects after its usual second and meets the door:
  the gate on the signed-out device. The tab that signed the others out
  waits for its own sign-out before it judges a refusal (`auth.js`, the
  rotation), then sends again under the token it stored; any tab clears a
  token only when the refusal names the token it holds
  (`tokenDied(dead)`), else it sends again under the one held — so the
  owner's tabs keep their streams, with no gate. Left: a tab whose
  reconnect is refused before the signing-out tab stored the new token
  clears the old one and reloads on the storage event (today's cross-tab
  behaviour for any request in flight; the reconnect's second makes it
  rare; B-454). Closed with no change on 2026-12-21 (AUTH-LOWS-4, the
  design session's word): the tab that reloads is one the owner is not
  looking at — he is in the tab that signs the others out — and it has
  reloaded before he returns to it; a cross-tab marker, with a lease for a
  tab that dies mid-rotation, is more machinery than one unseen reload is
  worth. The sign-ins: cancelled under `_grant_lock` with the
  record of their start, which now keeps the token that spawned the run;
  the run's end says `cancelled_by: "sign_out"`, the AI screen says it
  where a failure is (draft words), no change report and no support
  failure; a start that answers a run under way leaves the run the key
  that spawned it. A CLI killed between storing its credentials and its
  exit signed in unsaid (milliseconds), and the kill reached the process
  the node spawned alone — through an npm shim, the shim (B-455). Since
  2026-12-15 (AGENT-CLI-1) the kill ends the run's process group (POSIX)
  or a shim's Job object (Windows), and a killed run's end reads the
  store: a sign-in stored before the kill ends `completed`, reported as
  one, and the AI screen says it had finished before it could be stopped.
  The Last.fm flow keeps the token that started it: a change ends it as
  its deadline does ("The Last.fm page expired."), a start under another
  token gets a flow of its own, and the callback keeps the session only
  under that token (`act_under`), so one the event missed, or one
  mid-exchange, is refused at its write; its page says "This authorisation
  link has expired. Return to Sautium and start again." The host's own key
  (the launcher, the MCP server) is ended by no change. The flow's page,
  which carries the callback's nonce, is told only to the one that started
  it: `/lastfm/auth/status` named it to every paired browser, so a device
  that read it could finish, after its sign-out, a flow the launcher
  started, which no change ends. A chat turn a signed-out token started
  ran to its end, its tools included, though its reply stream ended
  (B-456); since 2026-12-21 it ends too (below).
- **The friend acts that let a stranger in ask their token at their write
  (2026-12-14, AUTH-LOWS-3, B-446).** An invite by email, an add
  (`/friends/add`, the master's removal flag and the contact in one act),
  Add back (`/friend-requests/{id}/add`) and an unblock (`PATCH
  /friends/{id}` with `is_blocked: false`) write through `act_as_signer`,
  as an invite link does. They are no change reports: a friend added shows
  in the list. The invite's id was kept after the Worker's send, so one
  refused at its write was mailed already, and the owner's own tab, which
  resends under its new token, mailed it again: two mails, the first one's
  link unknown here (B-457). Since 2026-12-21 the invite is decided before
  its mail goes (below).
- **A chat turn ends with the token that started it (2026-12-21,
  AUTH-LOWS-4, B-456).** The run (`routers/chat._LiveRun`) keeps the
  token that signed its send (`signed_by`) and is asked it once it is in
  the record of turns under way, by the door's own check: a
  sign-out before that line meets the door's 401 with nothing written (the
  owner's tab sends it again under its new token), one after it finds the
  run. The word is the grant's event (`_turns_follow_grant`, on
  `device_auth.on_grant_change`), which ends each run a token no longer of
  now started (`providers.base.TurnEnd`): an API provider (Anthropic,
  OpenAI and the OpenAI-compatible) stops before its next model call and
  before each tool; an agent CLI's turn is spawned whole — a session of its own on POSIX, a
  Job object on Windows, the sign-in's machinery
  (`agent_login.spawn_whole`, `end_whole`), now every turn's — and killed
  whole, the MCP servers it started among it, whose tools reach the
  backend under the host's key, which no sign-out ends. A model call or
  tool request already sent completes, as a request past the door does. A
  turn so stopped says no last word (`StreamDone`), and the chat says its
  end; one whose last word came first — a CLI killed after its result, the
  base one-call `chat_stream` — ran to its end and is a reply as any other
  (the provider decides, never a check in the reader). The reply keeps
  what it said; its end's words — "Sign out › All other devices ended this
  reply. Ask again." (the owner's, 2026-12-21) — are the persisted reply's
  last paragraph, or the reply alone with no ⚠️, and the stream's `done`
  carries them as `provider_error`, so the live bubble shows them as the
  muted line a provider's failure is; no `chat.error` support event, no
  title call. Every paired browser holds the one token, so the owner's
  own turn under way ends at his own "All other devices" too (accepted:
  the node cannot tell his device from the others). A turn the host's key
  started is ended by no change. The stateless `POST /api/chat` ("legacy",
  no caller left) is gone with it.
- **An invite by email is decided before its mail goes (2026-12-21,
  AUTH-LOWS-4, B-457).** Its row is reserved under its token
  (`act_as_signer`: an `INSERT … RETURNING id` with no `invite_id`, so it
  matches no acceptance, as a pre-049 row), then the Worker sends, then the
  id is written to the row; a send the Worker refused (busy, its error),
  or whose answer never came or could not be read, takes the reservation
  back — a mail it sent all the same adds nobody here, as before. A
  sign-out before the reservation: nothing is mailed, and the resend
  mails once; one after it: the invite stands, as any act committed before
  a sign-out does. A deviation from AUTH-LOWS-3's order ("the id kept
  after the Worker's send"), the design session's yes: the act is still a
  commit alone under `_grant_lock`, and the network stays outside it. A
  process that stops
  between the Worker's send and the id's write leaves a row without an id
  beside a sent mail: its link adds nobody here, the 30-day sweep takes the
  row, the page said "The node is not answering right now. Try again.", no
  retry mails anything unasked (`auth.js` resends a refusal, never a
  network failure), and the owner's own resend mails a new invite, which
  is the one that counts.
- **A node with no account keeps that as it keeps its epoch (2026-12-21,
  AUTH-LOWS-4, B-458).** The account's id in the token was read once and
  kept — but "no account" was read from the file at every ask, so an
  account another process placed beside a running backend changed the
  token with no word, and a stream a browser paired before it opened
  stayed open. Now "no account" is kept too (`device_auth._account_id`);
  only this process's own writers change it (`_place_account`,
  `_undo_account`), each saying so; another process's account is this
  one's at its next start. The one such writer beside a running backend is
  the by-hand console import (`identity_file`'s doc), which a restart
  follows.

### Streaming is a demo channel (2026-09-17)

The core streaming provider (YouTube) streamed phantom albums without
limit, which makes the product a free substitute for a streaming service
— a legal exposure for its author. Decided: streaming from the core
channel is an acquaintance tool. A track streams from it in full at most
**once**; past that it plays as the catalog's own 30 s excerpt.

- **The ledger is a table, not a stats flag.** `demo_plays(track_id PK,
  provider, played_at)`: `local_play_stats` is re-derived wholesale from
  `listening_history`, so nothing sticky can live there, and the history
  records no provider. Life data: in the backup, merged by earliest
  `played_at`, never synced. No settings toggle: legal posture, not
  preference.
- **A listen is spent by position, not by the tracker's rule**: the row is
  written the tick playback passes 90 % — the tracker's `completed` (50 % or
  4 min) is the scrobble rule and says nothing about having heard the
  track. A seek into the last tenth counts.
- **The ledger governs what is fetched, at both ends.** A spent track's
  chain is built from a provider order WITHOUT the demo channel — the cache
  key is that order, so spending the listen is a cache miss (a post-filter
  of a cached chain would have left a lazy link reported streamable on a
  guess); the proxy asks `link_admissible` before every fetch, because a
  chain is a plan and the bytes come later. What an output already
  buffered for itself is beyond reach; documented, not chased.
- **An excerpt is not the recording, so it is nothing downstream**:
  refused by `PreviewEnricher` before any decode or provenance row, and no
  listen — 25 s of a 30 s clip would have read as `completed`, and a clip
  over 30 s would have opened the `ARTIST_ENGAGED` fan-out.
- **One catalog resolve for two providers.** The BYO lossless module and
  the core excerpt provider are the same recording on the same catalog, so
  the public-API resolve lives in core (`streaming/deezer_catalog.py`): one
  pacer and memo per process. `providers_preferred()` ranks `(excerpt, not
  lossless, id)` — the excerpt always last — and the excerpt provider is
  registered unconditionally, which is what makes a node without yt-dlp
  still preview. (Until 2026-12-21: PREVIEW-OUT-1 below took the excerpt
  provider out, and the resolve went into the BYO module.)
- **A provider may step aside by its own word (2026-11-14, contract 2).**
  The resolve runs on the public catalog, which answers whatever a BYO
  account's tier is, so a provider whose account lost its tier stayed
  first. `StreamProvider.stepped_aside()` is read by the ranking and the
  notices — the state lives in the provider, core keeps no copy — under its
  own notice (`streaming.aside.<id>`), never the shared catalog's health
  key. No timer reads it: a provider reads it on its own events.

### Stream providers are a registry, not an enum (2026-09-18)

`analysis_sources.origin` was an ENUM naming a closed bring-your-own
module in the public schema, and provenance was refused for any provider
it did not know. It also conflated WHAT was analysed (the node's own file
vs a stream — the only distinction any rule reads) with WHICH plugin
fetched it.

- **`provider_id` references `stream_providers`**, the persisted snapshot
  of every registered manifest, upserted by core at every start — so the
  plugin contract stays v1 and a row outlives its plugin. NULL means the
  node's own file, or a row imported over P2P (the wire withholds
  file-vs-stream).
- **Rank the material, not the brand.** `own file > lossless stream >
  lossy stream`, read from the row's `is_lossless` (the ACTUAL fetch tier),
  the same rule the sync applies to peers, in ONE place
  (`MATERIAL_RANK_SQL` / `material_rank`). Provider trust
  ("catalog-resolved beats search-resolved") was considered and rejected:
  `same_recording` already gates both providers' audio, and a brand rank
  on top would be a second guard for the same risk.
- **Natural TEXT key, refused duplicates.** The manifest id never crosses
  the wire, so UUID v5 buys nothing and a serial is opaque;
  `ProviderRegistry.register` refuses a second plugin declaring one id (it
  was a silent last-wins by directory order).

### Buy resolves through MusicBrainz (2026-09-17)

The phantom album's Buy button opened a Bandcamp search built from the
credits, which often landed on nothing. Measured before changing it:
Bandcamp's official API has no catalogue search, and the site's own
search and album pages answer a non-browser client with a JS "Client
Challenge" (HTTP 200 for a real page and a made-up one alike), so neither
a lookup nor a URL existence check can run from a backend — and working
around a bot challenge is not something a public product does.
MusicBrainz has the exact pages as release-URL relationships: ~800k
Bandcamp urls of ~22M.

- **Bandcamp only, by Valerii's call.** One store means one button state,
  no store ENUM; the saving that matters is filtering `url` at all (22M
  rows → 0.8M), at COPY time (`mb_dump_load._ROW_FILTERS`; the link
  members arrive before `url`, so they are spooled and loaded once the
  surviving ids are known). From 2026-12-18 to 2026-12-22 the filter kept
  another site's artist pages beside them, for the photos; a dump loaded then
  holds them until its next load, and nothing reads them.
- **Tables added after a dump landed load alone** (`missing_tables`,
  `stream_load(tables=…)`), from the same version's archive.
- **Four button states** from one query (`routers/albums.py` `_buy_link`):
  album page → artist page → disabled (`absent`: the local facts cover the
  record and name no page) → the old search for `unknown`. A deterministic
  pick, so every node lands on the same page; the artist state links the
  shop's `/music` grid — a Bandcamp root redirects to the artist's featured
  release, which read as "Buy opened a different album".

### Last.fm data is node-local (2026-09-19)

Last.fm's API terms do not allow redistributing what the API answers, and
Sautium did so in four places: the Last.fm-fetched tables were sealed and
served over the pull protocol, counted into the holdings filter, written
into every share export, and shipped in the seed bundle as a public
release asset. All four stopped in one change; P2P_NETWORK.md § "Last.fm
data is node-local" has the protocol side.

- **Local-only, not source-filtered.** Every row in those tables IS
  Last.fm, so a `source` filter in every pull SQL would have kept five
  categories alive for no data. The tables lost their seal columns and
  `imported` (migration 019).
- **Imported copies go, first-hand rows stay.** The rows that arrived over
  the network — the redistributed copies — were deleted, and the node's own
  enrichment re-fetches them by name. A cache of a public API is
  re-derivable in a day; the retention rule guards the phantom layer, which
  no node can rebuild without the MB dump.
- **The share file and the seed bundle moved versions** (v2 and v3): a file
  that carried the layer is refused rather than half-read.
- **What did not change**: the `listeners` count as the local rarity proxy,
  gender/vocalist classification from the node's own bios, scrobbling.

### Last.fm attribution in the UI (2026-09-20)

The companion to the node-local change: that fixed what the node
**sends**, this what it **shows**. Clause 2.7 of the Last.fm API terms
wants a credit AND a link from displayed catalog data back to the matching
Last.fm page; the Artist and Genre screens end with `data from Last.fm`,
linking to the artist's `/music/…` and the genre's `/tag/…` page.

- **Why not the literal phrase.** Clause 2.7 points at `powered by
  AudioScrobbler` buttons on a page that is 404, so what survives is its
  substance, which clause 4.2.2 states plainly: credit **Last.fm**. Naming
  and linking it performs the real obligation better; what would cross the
  line is implying endorsement, dropping the link, or hiding the credit
  behind a tap.
- **The URLs were already in the database** (pylast's `get_url()`): no
  URL builder of our own — the credit links to what the node stored.
- **Credit what was stored, not what might exist**: no artist has Last.fm
  tags or similars without a bio row, so every page showing Last.fm data
  carries the credit. The connected account links to its `/user/<name>`
  page. Deliberately uncredited: album genre chips falling back to the
  artist's tags, Discovery's bio scope, `album.getInfo` covers, assistant
  answers. No global footer credit.

### Last.fm's copies are capped and age out (2026-12-16, LASTFM-WORKER-2)

The owner's word of 2026-12-15 on Last.fm's terms (4.3.4: 50 MB, a copy
refreshed, never static): the network's Worker and each node keep a copy
of at most 50 MB that follows one clock, the Worker's `expires_at`.
DATABASE_ARCHITECTURE § "Rate-limit external APIs" has the Worker's side,
§ "The Last.fm layer" the node's.

- **Popularity per byte, never recency.** The Worker's full cache lets go of
  what the fewest keys asked for each byte (GDSF) and admits a newcomer only
  if it beats what it would push out (TinyLFU). Popularity is distinct keys
  answered, one vote a key a day, in a sketch with no names: one node asking
  an item all day is one vote, a refused ask and a key in its first week
  none (free keys cannot pump an entry), and the cache's figures say how it
  is asked, never by whom.
- **Buckets, not a midnight.** Each lane refills continuously at what is
  left of its 32 days over the time to its renewal; turns alternate over the
  keys waiting, a person's lookups first, and a full bucket lends to a lane
  at its cap, charged to the lender — the network's and every lane's number
  still hold (a randomized test pins it).
- **The person's claim is unsigned on purpose.** A header, bounded per key
  (30 at once, 120 a day, none in a key's first week, none granted by a
  restart) and served as background past that: the worst a lying node gets
  is its own claims' worth of priority, never more calls. Only an opened
  page claims; a show does not. An old Worker ignores it and an old node
  sends none, so either side updates alone.
- **Nothing one key is told comes from another's wait.** A second asker of
  an item in flight takes the answer only if Last.fm was asked, and is
  answered as a hit is; a "come back later" is the whole minute of the
  clock one token's time at the lane's pace ends in, and a random half
  minute, never a bucket's level (its moves would date the others' asks); a
  bucket is stored as a whole number for its hour, held to a full bucket,
  never an instant. Two limits are said, not closed: a key that keeps asking
  an item it cannot be served learns when another's ask first kept it (never
  whose), and the persons' claims bound each key, not a crowd of week-old
  keys.
- **A year for "not found" and "no bio"** (90 days before): the network's
  share is spent four times less on pages Last.fm said are not there.
- **The node's cap removes what no one here uses, keeps what was derived.**
  An unengaged artist's layer goes once no page opened him for 30 days and
  its answer is past its day; the vectors, gender and voice derived from it
  stay, each marked as Last.fm's, and a text that returns unchanged is not
  embedded again (its digest). The chunks' copy of the text went (121): read
  by nothing, it was Last.fm's text held twice. 9.3's deletion is one
  written step a person runs (`python -m lastfm_layer forget --confirm`).
- **No startup rewrite of the vectors.** Filling a digest into every vector
  row costs each index a re-insert (a minute on the reference rig before
  the node serves); a vector with none reads as made from the text stored
  now, and the writer that replaces or removes that text pins it first.

### Artist photos without Deezer (2026-12-22, PHOTO-FREE-2, B-560)

Deezer's API terms (27 October 2026) forbid "any local copy" of a photograph,
and the project never applied for the access they ask for. For a day the
pictures were links to its CDN (PHOTO-LIVE-1); then the owner decided to give
Deezer up: a photo he sets, a picture from his folders, Wikimedia Commons, the
sleeve of the artist's best-known album, initials. The price was measured
first: of Home's 100 favourites 79 keep a photograph where Deezer had 96.
DATABASE_ARCHITECTURE § External services has the mechanism.

- **A file's name, and where the artist's music lies; never a folder's name.**
  The rule must not fit one collector's layout only: no folder name, depth or
  genre level is read, and nobody renames anything. `artist.jpg` is read as
  other players read it, but only where every file under it is one artist's:
  which of two it shows, no name says.
- **The picture is asked, not only the name.** A sleeve named as the artist
  lies above a set of discs just as his portrait does. The perceptual hash the
  covers have already tells them apart, within its limits: of the two such
  sleeves in the owner's library it finds the one that is the same image, not
  the other, a looser likeness no hash tells from a portrait. "Not this photo"
  is for that one.
- **The walk hands in names; the library decides.** Whose a picture is depends
  on aliases, credits and merges that move after the walk, so the list of
  pictures is kept and the match derived again at every word of the library.
- **Everybody's list, so nobody's question.** Wikidata would tell which
  picture an artist has at any showing, and learn a library artist by artist.
  The whole list is 131 000 artists in one file of 7 MB, published
  with a release and pinned by its digest, as the seed is.
- **The credit is a foreign key.** CC BY and BY-SA end with the first showing
  that names nobody, and before version 4.0 only the author can restore them.
  So a picture cannot be in the database without its row of the list, and the
  artist page redraws the line with the photo, not with the page.
- **A sleeve is drawn as a sleeve**: square and whole inside the circle, over
  the initials' colour. Filling the circle it would pass for a face.
- **No face detector.** One was measured (YuNet on the covers the node has):
  it added 2 artists to Home's 100, and 11 of 100 of its crops were a drawing
  or no portrait at all.
- **The sleeves wait for no one either.** Built first as a request that waited
  for the Cover Art Archive, they held the browser's six connections on a slow
  evening of the archive and the next page stayed blank; now the owner's own
  albums come first, and what the archive sends late is said on the stream.

### A shown photo comes by itself (2026-12-22, PHOTO-FILL-1)

An update that let the stored photos go left ~2 800 to bring again, each when
shown. The request itself waited its turn, up to 2.5 s, and was forgotten
after it: a page of 30 tiles held the browser's six connections and filled
over five or six loads. DATABASE_ARCHITECTURE § External services has the
mechanism.

- **The request asks; one worker brings; the stream says.** The route answers
  at once and leaves the artist to the worker; only the waiting left the
  browser.
- **A round is what was asked between two pictures' ends.** Newest first alone
  fills a page from its bottom, below the fold: its tiles are asked top down
  within a moment. Asked in one round, they keep their page's order, and a
  later round goes before it.
- **The browser keeps the picture and asks whether it is still the one**
  (since PHOTO-FREE-2: `no-cache` and an ETag). A kept answer, "not yet" or a
  photo, would outlive the owner's own "Not this photo" on another device.
- **An `<img>` that failed keeps its place.** It used to remove itself,
  and nothing was left to fill. Now it hides, and the picture is loaded out of
  sight before it is put in.
- **The connect is the catch-up.** The queue is in memory and a word is said
  once, so a page whose stream (re)connects asks once more for the photos it
  misses: a phone that slept, a node that restarted.

### A cover follows its disk, on lanes of its own (2026-12-23, DOORS-1)

- **A read that failed is not "none".** A look for a cover took a disk that was
  away for one that has no picture, kept that, and nothing ever looked again;
  a tag editor's new picture or a `cover.jpg` added later was never seen
  either. Now a look has three answers — a picture, none, not now — and the
  third keeps nothing (where a better source could not be read the next best is
  shown, and not kept); what is kept goes where the scan finds the file or a
  sleeve beside it changed. The look stays at the showing, so a library of
  40 000 files is never read through for it: delta 139 and the first walk mark
  rows (under a second for both on 40 000 files), and the cost is each album's
  next showing.
- **What nobody signs runs on lanes.** The cover routes shared their
  connections with the player and the tracker, and held one while the archive
  was asked; on a small board a page of covers could hold up the rest. The
  covers have threads of their own, and hold no more connections than those
  (`db_pool.LANES`: "covers" for what the database answers, "looks" for a disk,
  an encode, a fetch: six on a machine with the cores, as many as a browser
  asks with, four on a small board), the archive is asked on the loop with
  nothing held, and many tiles of one album are one look. The writer of
  finished listens has a lane too: the shared pool refused at once when it was
  full (until 2026-12-25), and a listen that ended then was lost.
- **An `<img>` asks nobody outside for a photo.** Its address takes no
  signature, so it has the owner's own pictures read and no more; Wikimedia is
  asked for the artists a page names in a signed request.

### A database connection is waited for (2026-12-25, POOL-QUEUE-1)

- **One queue for everybody is worse than none for the music.** With a plain
  first-come line in front of the pool nobody was refused, and a pause took up
  to 7.8 s: it stood behind twenty pages that waited for one table, for a
  connection and for one of FastAPI's forty threads. So the line is the
  pages' alone, and there is a thread for each that waits beside the player's
  forty.
- **Who holds passes, whoever's thread it is.** A `yield` dependency's session
  is opened on one thread and closed on another, so what is held is counted
  with the request, which all its threads share, and never with a thread.
- **The refusal stays a 500.** A 503 on a player's route is read by the page
  as "the output is gone".
- **A pool that keeps connections must notice they died.** A database
  restarted in a second left the shared pool's eight dead ones: eight reads
  failed one after another, minutes later. One found dead now takes all that
  rest with it.
- **A gate that got no answer says nothing of the track.** The demo ledger
  not read is no spent listen, and a look for a slot's links that broke is no
  "not found": the slot is to come, and is asked about at the queue's next
  look — it or the playhead moves, Play is pressed, the database is back —,
  never at a tick, nor by the echo of its own failure: what has failed waits
  for the press or the return. A landed stream whose bytes the budget dropped
  is asked about by an output's own read as well, once a read (B-643: read
  again it was refused with the old answer, the database back for long).
  **"To come" is said only where an event is promised:** the
  slot a start waits on waits for the files listener's return, and with that
  connection up it reads "couldn't be fetched", or a silent browser tab stood
  at "loading" for good; the next press asks again. A listen spent while it was away counts from that moment
  and is written when it answers, tried once more at an ordinary stop
  (B-643); the database away then still, or a process that died, loses that
  row, and the track may stream once more. One of a track that is gone has no
  row to have, and counts while the process runs.

### One full listen, then nothing: the excerpts went (2026-12-21, PREVIEW-OUT-1)

Deezer's API terms (III.3) let its recordings, excerpts too, be heard only
"through the Deezer Widget", and the owner never applied as a developer for
more. His decision of 2026-12-21: the 30 s previews go and no alternative is
built — a track not owned streams in full once through the demo channel,
then it is heard and does not stream again. PHANTOM-DISCOVERY § Streaming
has the mechanism.

- **"An excerpt is nothing" became structural.** The host serves none
  (provider contract 4): `ProviderRegistry.register` refuses a manifest that
  says `excerpt` and the proxy fails a fetch that returns one, so a track
  streams in full or not at all, whatever a plugin says. Every downstream
  branch on an excerpt — the tracker's, the enricher's, the queue's
  `excerpt` and radio's `whole`, the `[30s]` marks, the `no_clip` refusal,
  `excerpt_only` — folded away with it.
- **"Heard" is its own reason, never a failure.** A track whose one full
  listen is spent and that nothing else streams says `heard`
  (`player._unstreamable_code`, before a provider's refusal): its row reads
  "Heard in full — it streams once", dimmed; an album all of whose tracks
  are says "Heard in full" (one heard among tracks no source has says the
  others' reason); a play none of whose tracks streams again, and a single
  track's tap or "+", is a structured 404 the page says as an info toast.
  The proxy's link gate records the refusal as `heard` too, so a slot spent
  since its queueing fails with it — unless another link of its chain
  failed with no reason given, which another try may still serve.
- **A node with nothing to stream from says so.** Without the demo
  channel's runtime and with no plugin nothing beyond the library streams:
  availability marks every row `off`, a play is a 503 in the node's words,
  and the "runtime missing" notice says the music does not stream instead
  of promising excerpts. A Nano image (no deno), a STREAMING=0 build and a
  launcher missing deno had streamed only the excerpts, because the excerpt
  provider was registered unconditionally.
- **The catalog resolve left core.** Its only other user was the
  bring-your-own lossless module, which now carries what it needs; core
  names no Deezer catalog art (artSrc's CDN branch went, the art proxy never
  had it) — a plugin's Deezer art shows no cover. A Deezer cover a phantom
  was minted with before 2026-06-12 becomes its release group's CAA front
  where the canon gave the group, else none (`preview_out_v1`).
- **No stream outlives its buffer on disk.** A stream's transcodes live
  under `transcode_cache/stream/<the token's hash>/` and go when its bytes
  leave RAM (the budget, the spent listen); the node's media proxy's start
  sweeps them all. A file Windows will not delete while a reader holds it is
  said and left for the next sweep, never a failed start; a transcode is
  keyed by the bytes it was made of, so a refetch under the same token never
  gets the last buffer's. The one-time step emptied the whole cache, its
  excerpt copies not to be told from the rest. The analysis spool (`data/stream_spool/`) still
  keeps a stream until its analysis (B-549).
- **Data.** Delta 130 drops `stream_providers.excerpt` and the excerpt
  provider's row; `preview_out_v1` strips the stored queue's `excerpt` and
  `whole` (the queue would not restore with them).

### ListenBrainz replaces Last.fm track stats (2026-09-20)

Per-track listening statistics used to be one Last.fm `track.getInfo` call
per owned track, node-local by licence since 019. They come from
ListenBrainz — CC0, so the layer travels — as a second dump family built
like the MusicBrainz one: an opt-in local dump on "dump nodes", per-artist
signed slices for everyone else. Migration 020 dropped `track_stats`; a
track sums its recordings (4 583 tracks bind to more than one). The
artist-level rarity proxy (`artist_bios.listeners`) is untouched:
Valerii's call, track level only.

- **What ListenBrainz actually publishes.** No public dump carries its
  `popularity` tables, and the popularity API sums LB listens with MLHD+
  (non-commercial-only), which cannot seed a redistributed layer. The
  statistics dump (~22 GB, 1st and 15th) holds each LB user's TOP 1000
  recordings and artists. The archive is streamed once, its two members
  COPYed into UNLOGGED staging and `GROUP BY`ed (a hash aggregate, never a
  Python dict); reading stops at the end of the recordings member (22 % of
  the archive). A node SWAPS the tables in: readers never block while they
  load. The counts are LOWER BOUNDS
  by construction, and every consumer treats them as a rank.
- **The sums are made once, for every node** (2026-12-27, LB-READY-1, B-723).
  A node took 25 GB, 0.7 MB/s a connection, for 0.95 GB of tables, and every
  one of them the same. The two members are summed in the lab
  (`scripts/lb-tables.py`) and a node loads the rows: 165 MB, in the order of
  the artists, who repeat (227 MB in the order of the recordings). The 48 % of recordings with one listener stay:
  ListenBrainz's own dump says who they are, ours says less, and an artist's
  page keeps its rare tail.
  No scheduled job: the all-time numbers in every dump from 2026-10-25 to
  2026-12-15 are the same, and `look` asks for two small pages whether there
  are new ones. A road that a node could take to MetaBrainz's archive when the
  package is gone was not built: the statistics are optional, slices bring what
  a page needs, and a second road that nobody walks is a second set of faults.
- **A recording's credit is the one most of its listeners' lists have**
  (2026-12-28). Until then it was `MIN(artist_mbids)`, and an empty array sorts
  first: one list without the credit took it from everybody, so 44,580
  recordings had none, 33 of the 100 with the most listeners, and no slice
  carried them. In December's dump 21,753 of those have a credit in other lists
  and 8,721 in the item's field `artists`; 14,106 have none anywhere, the first
  of them at place 58,119. Of the 31,043 other credits that changed 95 % are now
  MusicBrainz's own, 4 % were before; of those from `artists` 99.9 %. A user who
  has a recording twice in the list, almost one in four, is one listener.
  "Equal to the tables of the old road" was the check, and compared the fault
  with itself. A node that summed the dump itself keeps the old credits until a
  later version.
- **One completion marker**, `listenbrainz.db_version` — the only value
  signed into a slice and the only "loaded here" truth. The MB loader's
  VERSION-file + DB-key pair is what let its signed version and its serve
  gate disagree. The `.sha256` is verified before anything reads the
  archive and fails closed (§ "A dump archive resumes only into its own
  version").
- **Versioned from the start.** The MB slice family had no staleness until
  2026-12-25: a matched name was never re-asked (now, once an event has
  outrun its answer: P2P_NETWORK § E). Here `dump_version` rides in every ledger
  and data row, a request carries `min_version` (the newest any reachable
  source advertised in `/health`), imports move a row forward only, and a
  row older than the newest is re-asked — a signed zero-match included.
- **Owned + engaged in bulk, phantoms on demand** (an opened page's
  artist asked first). One dump-job runner with ONE worker thread
  (`backend/dump_job.py`): two bulk loads on one volume must never run at
  once.
- **Automatic updates at night** (2026-11-30, DUMP-NIGHT-1, B-205). The
  check ran once at the backend's start: a node up for weeks never updated
  (MetaBrainz publishes twice a week), and a restart by day loaded by day —
  hours of four cores and the disk beside the music. One window for both
  families in the person's zone (the browser's: a Docker node's clock is
  UTC and nothing on the node knew the zone). The load waits for the music
  at its item boundaries under its load lock past the first COPY:
  releasing it between tables would show readers a dump half one version
  and half the next.
- **Coverage trade, measured** (the first master load, 2026-09-20): 41 %
  of owned tracks have a ListenBrainz count — the rest never reached any LB
  user's top 1000 and fall to the local-plays tier (Last.fm had answered
  for 98 %; it counted every scrobble). The space constants (ARCHIVE 22 +
  STAGING 6 + TABLES 2 + MARGIN 2 GB) are calibrated from that load.

### Missing albums follow the albums sort (2026-09-21)

One sort map orders the owned and the phantom shelves
(`discography.ALBUM_SORT_EXPR`), the phantom query computing the same
metrics over the tracklist (streamed listens, ListenBrainz counts).
"Recently added" has no meaning for an album that was never added — its
row appears when the discography is minted — so the shelf falls back to
release year and the payload says which sort it took
(`new_albums_sort`).

### Last.fm authorization is callback-driven (2026-09-22)

The first-run dialog and the Profile sheet opened the Last.fm page and then
asked the user to press "Complete" once they had allowed access — the
desktop flow, in which the app learns the browser step is over by asking a
human. A click ten seconds after the tab opened met `Unauthorized Token`.

- **The completion event exists — Last.fm sends it.** The auth page takes a
  `cb` parameter and, once access is granted, redirects the browser to it
  with the authorised token. The node names itself as the callback,
  `<origin>/lastfm/auth/callback/<nonce>`, the origin being the one the
  CLIENT reached the node at — which only the client knows — vetted by the
  Host guard. The route is unsigned by necessity (a redirect cannot carry
  HMAC headers) and admitted on the nonce: 128 bits, minted only for a
  signed caller, one connection, gone with the flow
  (`backend/lastfm_auth.py`).
- **The page carries the key and `cb`, nothing else (2026-10-07).** A
  `token` in the URL makes the page Last.fm's desktop flow, whose browser
  step ends on Last.fm's own "return to your application" page and never
  comes back; `cb` belongs to the web flow, where Last.fm mints the token
  at the grant. With the redirect as the only way in, the flow owns its
  failures: a live flow is handed back only to the address that started
  it, a source that does not answer leaves the flow open (reloading asks
  again with the same token, good for an hour), and the 30-minute deadline
  is an event that ends the flow with words.
- **Scrobbling follows `settings`**, rebuilding its network when the
  session changes; the credential stays in the database.
- **Profile's sheet is the one way in (2026-12-22, B-550).** The launcher's
  setup had a Last.fm step that connected nothing: it left a request in
  config.json, and the page opened by itself once the node's birth
  certificate was held, with a dialog of its own — for one of the two
  services. The step, the request and the dialog are gone (a request an
  older setup left is dropped at the next start), and the guidance trail
  points once at the block both accounts share.

(Corrected 2026-12-05: an "Open (2026-10-18)" line here said that with the
Scrobbling switch off a play still sent `update_now_playing`. Fixed
2026-11-03 in e99d5755: the switch holds back every Last.fm play report,
now-playing included, and a switch that cannot be read sends nothing —
`backend/playback/tracker.py` `_scrobbling_enabled`.)

### The install-time AI pick reaches the database (2026-09-22)

The wizard's AI pick went into `config.json` and `backend.env`, while the
Web UI and the canon tier read `ai.provider` in `user_settings` — two
readers, two answers. The row is now seeded ONCE, at the first boot that
finds none, from the environment the node was installed with, through the
same switch the Web UI's PUT uses (`routers/settings.py`
`seed_ai_provider_from_env`); after that the environment is not read for
the pick again, so the launcher rewriting `backend.env` at every start
cannot undo a pick made in the Web UI.

### The best rip plays (2026-09-23)

An album owned as a CD rip and a 24/96 one played the CD while its page
named the 24/96: the default tracklist picked files by
`is_analysis_source`, which prefers the 16-bit rip on purpose (what the
analysers read), and the same borrowed preference chose the file wherever
a caller named the music rather than a file. One rule now answers "which
file plays": `sql_queries.best_rip_order` — lossless, then sample rate,
then bit depth, lowest id — and `is_analysis_source` keeps its one job. The
album page stopped guessing which variant it shows: the server says it
(`selected_variant_id`), the header, tracklist and answer from one pick. A
mixed default (36 of 61 multi-variant albums on the master, mostly a disc
per folder) reads "All variants · best per track". Since 2026-09-27
`sql_queries.owned_rank` sorts ahead of it: a copy at the active HQPlayer
first, local files next, copies at other HQPlayers last.

### The Last.fm history makes a new node's Home (2026-09-24)

Connecting Last.fm imports the owner's scrobbles, so Favourite artists,
Listening history and Recommendations start from the owner's own
listening.

- **Strings first, entities born canonical.** Minting an artist, album
  and track from each scrobble's names to canonicalize later broke on the
  canon (every entry point selects artists that own files, the content
  match needs durations a scrobble lacks, the reconcile deleted file-less
  tracks with their listens). So scrobbles wait as raw strings; the canon
  resolves the artist from the heard titles and albums and binds a
  scrobble to a recording — only then is there a listen, on a canonical
  track, with a length. Measured before any write: 235 of 247 verified
  owned artists resolved, 0 wrong.
- **"The same listen" is time, not identity.** Sautium's own scrobbles come
  back a second off, possibly renamed by autocorrect: a start within 10 s
  of a completed record is that listen (a scrobble needs 30 s), and the
  native record wins. Two native records keep the exact key — two machines
  can play at once.
- **Last.fm knows no duration**: the listen takes the track's length; NULL
  would have hidden imported listens from every time-weighted consumer.
- **A listened song needs no album.** On the stand (430 owned tracks
  against the master's 37k) 18 % of scrobbles still waited: on the master
  the owner's files had carried what the phantom layer never mints. Titles
  are compared by a folded key, and a recording no album here carries gets
  its own canonical track (MB's name and length) — minting its album
  instead would have put 4.2k singles and compilations on artist pages,
  the release types the discography keeps out on purpose.
- **A favourite fades.** Fifteen years of imported scrobbles made the
  all-time Favourite artists the owner of 2010: a listen weighs its
  duration × exp(−age / 90 days) (the Recommendations use τ = 7 days). Age
  runs from the newest listen, not from now — two months without a listen
  had sent a node with history to the cold start.

### Credit keys the planner can price; statistics that survive a crash (2026-09-24)

- **Role goes second in the credit keys.** With role last, behind
  artist_id, PostgreSQL 18 priced a probe by track and role as a skip scan
  over artist_id whenever the sampled distinct-artist estimate stayed under
  the index's page count — 28,732 estimated against 301,879 real, and no
  ANALYZE raises it — so one probe cost 55,720 instead of 8. Migration 022
  made the keys `(track_id, role, artist_id)` and `(album_id, role,
  artist_id)`: New in my collection 285 → 74 ms, an album page 19 → 5 ms.
- **A crash recovery took autovacuum's memory.** PostgreSQL discards its
  cumulative statistics after one, and autovacuum schedules from exactly
  those counters; a day after three recoveries 98 of 113 tables on the
  master had no analysis on record (a launcher lost the same at every
  Windows shutdown). The backend ANALYZEs at start every table with none
  (`db_migrate.recover_maintenance`), and the launcher stops the database
  inside WM_ENDSESSION. Since 2026-12-11 (DB-MAINT-1) the pass also VACUUMs
  the churned tables after a recovery, runs again when the database comes
  back under a running backend, and waits for the music and the quiet hours
  before each table, its ANALYZE included (DATABASE_ARCHITECTURE §
  "Autovacuum per table").
- **The lesson** is in the diagnosis: "stale statistics" read well for the
  10× distinct-artist gap and was wrong — an ANALYZE inside a rolled-back
  transaction left it unchanged, because the gap is the sampling
  estimator's. The lost counters did their damage on the vacuum side.

### Recommendations rebuilt on a listen; no JIT (2026-09-26)

- **JIT was most of it**: 0.86 s of a 1.1 s Home was LLVM compiling the
  query — the history import had pushed the cost estimate past the JIT
  thresholds; the estimate follows the data, not the work. `jit=off` sits
  with the appliance's server settings (compose `command`, the launcher's
  `postgresql.conf`), the per-site switches gone.
- **Rebuilt when listening changes, read by the visit.** Every clock of the
  ranking runs from the newest listen, so only `listening_history` moves
  it: a statement trigger (migration 025) NOTIFYs `sautium_listens`, a
  backend thread rebuilds the ranking (a burst folded), and Home reads the
  stored ids, 13 ms. Per visit, eight HNSW walks had run, and a background
  pass evicted the vector index between visits (~1 s of cold reads).
- **"It never rebuilds" was the ranking, not a cache.** There was none; the
  shelf changed with every completed listen. A day of one artist's records
  filled five of the eight seed slots, and 45 minutes of another record
  then moved 1 of the 20 tiles.
- **Index drift.** The master lacked an index 001 had declared since the
  canonical-tracks schema (its database is older than the unified 001):
  migration 024.

### Next is the server's to place (2026-09-29)

An owned album's "+ Queue → Next" landed at the end of the queue: the page
appended, read the queue back and sent the whole new order to `/reorder`,
which the server refused, and nobody read the answer. The answer was never
the client's to compute — three round trips, and any change to the queue
between them took the block with it. `POST /api/player/queue-tracks` takes
`position` (`next` | `end`) and `manager.append` places the block in one
step; since 2026-11-22 every block is committed whole at the tap ("A
streamed track takes its place at the tap", below). The Queue sheet's drag
is the one caller `/reorder` has left.

### A queued file that leaves the library (2026-09-30)

An album moved between folders; the Rescan imported the new path and
pruned the old row, and the persisted queue still named it: Now Playing
got a 404, the path no longer opened, and every Play answered 500 (the
archive of the old queue refused the gone id on its foreign key). A
statement trigger on `media_files` DELETE NOTIFYs `sautium_files_removed`
(migration 032), so every deleter announces itself, and the playback
manager re-binds (`PlaybackManager.rebind_files`, one SQL pass): a slot
whose row is gone takes the best live copy of its track, the album it was
queued from first; with none it becomes the track itself, streamed. The
same pass runs at a queue's restore and at every reconnect of the
listener. Since 2026-11-24 HQPlayer rebuilds nothing while it plays an
entry of the queue's: the rebuild cut the sounding track whenever the
music folder went or came back (`HqpBackend._converge_mirror`). Lesson: a
queue that persists bindings to rows must hear when those rows go.
`source` "never changes" was right for an output switch and wrong for the
library under it.

### The peak meter rebuilds the source HQPlayer streams (2026-10-07)

HQPlayer's own meter levels (port 4322) are exact below 0 dB but taken
after its limiter: a master at +2.5 dBTP read +0.00 at volume 0 dB. The
frames' spectra are the source itself, untouched by gain, volume or
limiter, and an inverse FFT with overlap-add gives it back to float32
precision — so the node rebuilds the source, takes its true peak and adds
the volume and adaptive gain: the peak before the limiter, agreeing with
HQPlayer's own wherever nothing is limited (MAD 0.013 dB) and reading the
over in dB where HQPlayer's stops at zero (`docs/HQPLAYER_INTEGRATION.md`
§ "The meter stream"). A classic VU would hide exactly the over (300 ms of
integration averages peaks away), so the needle is a peak needle on a VU
face, on the HQPlayer screen beside the volume, not on Now Playing.
HQPlayer streams ~0.7 MB/s per 44.1 kHz and computes an FFT per frame for
every connected meter, so the socket exists only while a page shows the
sheet (bound to the page's `/api/events` stream, never a lease). While the
meter is open no DSP sample is written: a sample must describe the setting
alone. Lesson: measure where a stream's levels sit against something known
(here, the file) before building on what they seem to say. Since
2026-10-22 the SDM arc follows the atlas's published table for the
modulator and rate playing, read only for an HQPlayer of the major it was
measured on; elsewhere the manual's −3…0 dBTP.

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
  CLI keeps `.credentials.json` with its tokens blanked, so "the file
  parses" read as signed in: a node showed Claude Code ready while gear
  research was refused in two seconds and requeued as an "infra pause"
  every 15 minutes (CLI 2.1.x exits 1 with the cause in the stdout JSON,
  and the runner read only stderr). On macOS the store is a Keychain item
  whose existence says nothing of its contents either.
- **Two voices of the CLI decide, one verdict per agent holds them.**
  `claude auth status --json` reads the CLI's own store wherever it lives,
  and every call reports itself refused or authenticated (one `AgentAuth`
  class for both agents). Readers take the held verdict; only the first
  read, an explicit look and a finished sign-in ask the CLI again — and a
  look takes the store's word in both directions (a sign-in made in a
  terminal ends a refusal). A look that a call overtook applies nothing
  (`_observed`).
- **Signed out is not unavailable.** A CLI agent is registered when it is
  installed: registered on the verdict, one refusal dropped a provider and
  the chat fell through to a pay-as-you-go key without a word.
- **Codex's status reads presence, so its turns decide**: `codex login
  status` calls an auth.json of `{}` logged in; a refused turn (`turn.failed`
  with a 401) catches a dead one.
- **A flip is an event, never a retry timer.** The research drain waits for
  the sign-in and wakes on it (measured live: within 80 ms). A lost sign-in
  is not billed to the API key instead — the key is used where the owner
  chose it (`waits_for_claude`). Nor is it an "infra pause": a usage limit,
  an overload, a dead connection reopen with time, a sign-in only with a
  human — and a failure that belongs to the model (max turns, a prompt too
  long), requeued, came back first on every pass and held the queue, so it
  ends `failed` with its Retry. The pause reads only the CLI's own errors
  (`is_error`), never the model's prose.

### The pickers say what HQPlayer says, and what was measured (2026-10-17)

The HQPlayer screen's filter and modulator pickers show each row's facts in
place of HQPlayer's raw line. Without an atlas file a row shows HQPlayer's
own line, read: the ratio class as HQPlayer writes it, the focus words in
HQPlayer's order, and the rating as a neutral tag, "Signalyst 4/5", whose
title says it is Signalyst's technical rating relative to the other
filters, not a listening score. With an atlas file (`backend/hqp_atlas.py`)
a row adds what Sautium measured, and a name not measured says so. The
rules: the node words every fact and the browser draws what it is given;
the facts are those of HQPlayer's own major engine version only, since a
label does not undo a wrong number shown as measured; nothing sorts by a
measured value; the measuring host's speed is never shown; a link to a page
waits for its release's date. A DSD rate is named as the atlas's pages name
it ("DSD512 (48k)") through one namer (`hqp_atlas.rate_name`). A twin's line
says where the two were compared ("compared into 705.6k and 768k") — the
relation's word alone said more than any comparison the atlas made — and a
card says what HQPlayer did across rate families in the past and of the one
conversion tried, never "plays" from one try.

### A rate HQPlayer refuses is said as such (2026-10-18)

HQPlayer takes a Play and stops at once on a track whose rate the filter
that runs it, or in SDM mode its modulator, does not convert to the chosen
output rate. Such a stop read "HQPlayer could not play it"; it is the
verdict `rate_refused`, judged at HQPlayer's first stop only when the
check names a cause without a hedge (where the adaptive output rate is not
known HQPlayer may yet pick a rate the filter reaches, so it waits for the
window). The rule and every word it says are one place,
`backend/hqp_rate_check.py`, read by the verdict and by the HQPlayer screen
before a play; the table of causes and next steps is in
`docs/HQPLAYER_INTEGRATION.md` § "Diagnostics". The decisions:

- **A verdict reads the atlas only as the site published it**: the shipped
  file's dated releases — a trace and the log travel in a support warrant,
  and neither the node's own copy nor a file put at the shipped path before
  its release may.
- **A new queue's start is one Play**: probing its first track and skipping
  past a stop hid such a refusal behind the track that played. HQPlayer's
  own advance onto an entry of another rate is an attempt of its own,
  judged at the first stopped tick plus twice the output delay plus 11 s
  (the longest build measured), or at once on HQPlayer's refusal line.
- **HQPlayer's "up", measured on engine 6.2.4 (2026-10-19; the rule since
  2026-10-21).** FFT, FIR and poly-sinc-ext2 converted 88.2 → 44.1 and
  352.8 → 176.4 kHz; of the four filters HQPlayer describes "up" that were
  tried, three played 1:1 and upward and were stopped in every downward
  cell, and sinc-M converted downward and was never stopped; FFT and FIR
  were refused at 1:1. The rule speaks on an HQPlayer of that major alone.
  "Will stop" is said only of a filter measured stopping, an "up" filter
  not tried "may", and a "may" HQPlayer disproves by playing is said no
  more while HQPlayer stays attached. "For upsampling, not decimation" is the plain sense of what
  was measured, said as Sautium's beside HQPlayer's description, never
  inside it.
- **A DSD track is never judged by its DSD rate or an assumed ratio**: it
  reaches the filter at a PCM rate HQPlayer names only in its log, so it is
  unchecked before a play and judged after one by the rate the log names. A
  file of one bit a sample counts as DSD whatever its format (WavPack holds
  DSD with a PCM-looking rate in its tags).

### The assistant speaks of filters and modulators from what was published (2026-10-20)

Six assistant tools for HQPlayer's filters and modulators
(`hqplayer_filter_facts`, `hqplayer_compare`, `hqplayer_differs_only_in`,
`hqplayer_ab_pair`, `hqplayer_host_fit`, `hqplayer_atlas_link`) come from
one table (`backend/hqp_assistant.py`) that both tool surfaces register
from, and call one route (`GET /api/hqplayer/assistant/{tool}`), so the two
say one thing. They read the atlas only as the site published it: the node's
own copy never reaches the assistant — what a tool says goes to the model's
provider and into the chat's replies, which a backup, a life merge and a
support warrant's `chat` scope carry. Nothing ranks: lists keep HQPlayer's
order or the file's, two values stand side by side, "the same output" comes
only from the file's own groups and with the scope it was compared in, and a
number is the token the file wrote. This host's speeds are the Benchmark's
and the listens' own, never another machine's.

### A dump archive resumes only into its own version (2026-10-20)

The MB loader kept its archive under one fixed name and resumed whatever
partial sat there with a Range request for the newest version: 2.3 GB of an
older dump continued by a newer download met "bad block header magic" at
the seam, 13.8 M rows into `mb_recording`, and every retry would have failed
the same way (a full-size file answers the Range request with 416, taken
for "complete"). The archive now carries its version in its name
(`mbdump-<version>.tar.bz2`), another version's file is deleted before the
download, and the mirror's `SHA256SUMS` is checked after it, failing closed.
The failed load had also left the live table without its primary key: the
index drop ran in autocommit before the TRUNCATE+COPY transaction, so the
rollback restored the rows and not the indexes. The drop runs inside that
transaction now.

### A DLNA renderer that stops answering leaves its spot (2026-10-24)

A phone renderer whose listener stopped played on through the NextURI the
node had armed and went on sending its events, which still moved the node's
instance on after it was marked gone; the play press attached it again and
loaded the slot it was left at from 0:00. Now losing a renderer freezes its
spot — the slot and the second by the clock — and nothing it still says
moves it; the play gate hands that spot to the attach (`activate(spot=)`).
What it was doing when lost is what the instance last SAID (`_said`), never
the renderer's transport state, stale by then. Lesson: a device the node has
lost has no word on the queue — what it does meanwhile is unknowable, and
the place it was lost at is the only one the person saw.
The listen is held with the spot since 2026-12-24 (B-600, `away`): it ended
at the loss, a skip, and past the track's half one play was two scrobbles.

### One picker row per renderer, and Play where it answers now (2026-10-24)

A phone pinned by its LAN address and found by a scan through a tunnel was
two rows (keyed by the UDN string, not the UUID), and a scan updated only
its own snapshot. The rows merge by `udn_key`, every address a scan reaches
a remembered renderer at joins its pin and the chosen record
(`note_renderer_location`), and the play gate's probe asks where it is
attached and where it is known now (`DlnaBackend.reachable`). Lesson: what a
scan learns about a device is the device's, not the scan's.

### An output switch keeps the place in the queue (2026-10-24)

A switch kept the slot only, so moving the music between outputs restarted
the track from 0:00, stopped. The switch route reads where the output it
leaves stands — slot, second, playing or not (`PlaybackManager.spot`) —
before the detach wipes it, and every output's `resume_at(slot, position)`
takes the second. When the old output played, the route then presses Play
as the person would, through the play gate and outside `activate` (which an
HQPlayer start may outlast); a press the new output does not take is said
with the switch. A slot only a stream can serve there is `pending` while its
stream comes, and every output waits on it (`slot_ready`). Lesson: a switch
moves the listening, not just the list.

### The page says what it may load (2026-10-25)

Every outside cover comes through the node, so the browser asks no third
party for anything — but only the code kept it so. Every HTML document
carries a Content-Security-Policy naming the node's own origin and nothing
else (`backend/csp.py`, one middleware), and `X-DNS-Prefetch-Control: off`:
an http page has the hosts of its links looked up ahead of any click
otherwise.

- **What it allows is what the pages hold**: `blob:`/`data:` for media only,
  `form-action 'none'`, no frame, no `<base>`. Inline script and style stay
  allowed for the `on*` handlers in `app-shell.js`'s templates, ~190 `style`
  attributes and the build stamp; dropping `'unsafe-inline'` means taking
  those as listeners, a `<meta>` and classes.
- **`report-uri`, not `report-to`**: the Reporting API delivers only to a
  potentially trustworthy endpoint, which a plain-HTTP LAN address is not,
  and a policy naming `report-to` has its `report-uri` ignored. The route
  takes no signature, so it takes only a report's media type (which a
  script on another site cannot post without a CORS preflight) about a page
  on one of the node's own hosts, 16 KiB at most, each kind logged once.
- **Report-only first, then enforced** (enforced since 2026-11-03; the
  report-only stage logged no violation). `scripts/csp-probe.mjs` plants
  eight kinds of foreign load and checks the browser did what the header
  says, against a control with the policy bypassed. FastAPI's `/docs` went:
  their pages load scripts from a CDN.

### A renderer let go sends nothing; one picked again stays (2026-11-02)

A renderer re-attached by the play gate and then picked again by a person
started the track twice: the re-pick let the gate's instance go, but a load
already begun on it went on once its stream was ready, from an instance that
had unsubscribed. Every SOAP request an instance makes now goes through its
own requester (`dlna_backend._Requester`), which refuses all once the
manager has let it go; a switch away sends its Stop as the instance's last
word, after every request on its way has its answer. The renderer already
driven, picked again, stays the output as it is
(`PlaybackManager.answering`). Lesson: an intent belongs to the instance it
was made on — letting the instance go must end what it was doing, at the
one place every request passes.

### The play gate goes where the renderer answers, and says so (2026-11-02)

Moving between Wi-Fi and a tunnel, the phone's first Play reached it after
9–11 s with nothing on screen: each re-attach waited out the address left,
three times. An address a device has left swallows what is sent to it — any
wait on it costs its whole timeout. A scan that reaches the active renderer
elsewhere moves the output there at once when its own address no longer
answers (`PlaybackManager.renderer_reached`); the gate asks every known
address together, a LAN address that answers taken over a tunnel's, and the
attached address first while nothing has failed there (so a renderer
answering at two addresses is never moved between them press after press).
A lost instance's UNSUBSCRIBE is not waited for. While the output attaches
again every status says `connecting`, never "disconnected" (which hid the
mini player). Lesson: never wait on one address while another can answer,
and say what is being waited for.

### A renderer that seeks an Opus stream itself is asked to (2026-11-02)

Every seek in an Opus stream reloaded it from the second (`?ss=`), because
a DAP reports 0:00:00 throughout VBR Opus; but the reload restarts the
renderer's own player, and its Stop made a locked phone's renderer withdraw
— while the phone seeks an Opus stream itself in 57–74 ms. A seek is now the
renderer's own Seek where it is known to land, or where the renderer
reports its position on this load so the landing can be seen; it falls back
to the reload on UPnP 710, 711, or a Seek not seen landing by the deadline.
What a Seek showed is kept per renderer by UDN (`output.dlna_opus_seek`): a
stored fact, never a guess from its name; 711 is the target's, not the
renderer's. Lesson: ask the device, keep its answer — not its make.

### A start that did not land is said, and its listen goes on (2026-11-05)

A switch to a renderer at 84 s played the track from 0:00, while the
node's clock ran on and a stray rule then named the node's own lost Seek
the renderer's move. A Seek of the node's not seen landing by the deadline
is now said, naming where the renderer is; the clock takes that reading and
the status marks the fall as a correction, which never splits a listen. The
words are an event (`seek_missed`, toasted once per tab), kept only while
the load plays — a standing `error` greeted every tab opened later with a
moment long past. The verdict stays at the deadline: a renderer may act on
a Seek seconds after answering it, so any earlier one would guess its
latency. Lesson: what the node failed to do is the node's to say, not the
device's.

### What a LAN listener of the node holds for a device it does not know (2026-11-03)

The GENA callback server, the media proxy and the Output scan answer any
device on the network; none of them may hold for it more than a bound.

- **GENA keeps an early event only while it waits for one.** A renderer can
  send its first event before the answer to the SUBSCRIBE that named it,
  and async_upnp_client kept every event of an unknown SID for good.
  `dlna_backend._EventHandler` keeps one only while a SUBSCRIBE of the
  node's is in flight or just answered (16 at most, 30 s each); anything
  else is refused with 412, a body past 64 KiB with 413. The first event
  lost to that bound costs nothing: the attach reads the renderer's state
  itself after subscribing.
- **The media proxy serves 64 connections at once, 32 from one address**
  (behind Docker Desktop's bridge every consumer shows one). The answer
  waits for its reader as long as it takes — a paused HQPlayer stops
  reading for as long as it likes. Encodes come in three families, each
  capped at two (`transcode.ENCODES`), so a CUE cut — what HQPlayer waits
  for — never waits behind an encode a request named. A log line names a
  token by its first six characters: a token is a bearer credential.
- **The Output scan takes a device's word within bounds**: a LOCATION
  described at the address the answer came from, the description alone
  (defusedxml), in a text encoding only — the device picks the codec, and
  punycode decodes in quadratic time — no redirect, nothing compressed,
  256 KiB at most; the attach reads every answer by the same rule
  (`dlna_backend.read_answer`). A UDN carrying a control character is
  refused: an identity is kept whole or not at all.
- **A renderer the node holds takes no new address while it answers where
  it is known.** UPnP authenticates no device, and a renderer's UDN is in
  its own announcements: a scan took whichever address claimed the UDN of
  the chosen renderer. An address a scan finds for such a renderer is taken
  only when none it is known at answered the same scan. A play press that
  finds the chosen renderer at none of its addresses runs the Output scan
  once (`routers.player.scan_once`) and plays where it was found.

### A renderer's events that land out of order (2026-12-21, B-526)

Two NOTIFYs of one subscription in flight at once land in either order, and
async_upnp_client reads no SEQ: the load's STOPPED taken after its Play's
PLAYING read as the track's end. `dlna_backend._EventHandler` keeps the newest
SEQ taken per SID; an event 1..16 behind it (mod 2^32, past the wrap) is
answered and not taken, on the early path too. What it alone carried (a
LastChange names only what changed) is read again: the left event is the
word that its service changed, and the backend reads AVTransport
(GetTransportInfo, GetMediaInfo, GetPositionInfo) or RenderingControl
(GetVolume, GetMute) through the library's own answer-to-variable map, one
read per service at a time, after a load under way. Open: a poll's answer
against an event (B-530) — an action has no SEQ.

### What a string or a picture from outside makes the node open (2026-11-03)

- **The built-in output opens a rip here or the proxy's stream, nothing
  else.** A queue slot can hold a URI the node did not make (an adopted
  HQPlayer playlist entry), and the local engine handed it to ffmpeg as it
  stood — any path, any protocol the build carries. Such a slot is skipped
  as unplayable, as the DLNA and browser outputs always did.
- **A cover is decoded as a raster picture, within Pillow's own bound.**
  `covers.open_cover` opens JPEG, PNG, WebP, GIF, BMP or TIFF only (every
  other plugin read it before — EPS through Ghostscript, WMF and EMF);
  Ghostscript is off for the process. The size is judged from the header
  before a pixel is decoded: past Pillow's ~89 MP bound (booklets are ~50)
  a picture is refused undecoded. A file Pillow cannot read is no cover.

### The fingerprinter is part of the format (2026-11-09)

- **The image sits on the release's own base.** The fingerprint is the
  content address, and fpcalc fingerprints FFmpeg's decode: Debian
  trixie's FFmpeg 7.1 moved the prints of 17 of 90 synthetic test files
  from the release's FFmpeg 4.4 (by a bit or so — the same material, but
  another address), bookworm's fpcalc exits 3 on every file shorter than
  its 120 s window, and the CPU architecture moved none. So
  `Dockerfile.mac` is `ubuntu:22.04`, as the release image is. Moving the
  release's base off FFmpeg 4.4 is a design question first, never a
  routine bump. Since 2026-12-20 the base supplies neither tool (next
  bullet): the FFmpeg the print rests on is the 4.4.9 inside fpcalc, and
  moving that is the design question now.
- **The image builds its own ffmpeg and fpcalc, and fpcalc reads the
  node's decode on a pipe** (2026-12-20, IMAGE-FFMPEG-1, the owner's option
  c with the pipe form). Ubuntu 22.04's FFmpeg was 4.4.2-0ubuntu0.22.04.1
  of May 2022, a universe package with no update since. Neither tool is the
  base's now: ffmpeg and ffprobe are FFmpeg 9.1 with libopus 1.6.1, the
  macOS tools' build (`scripts/macos-tools/`: the same pins, the same
  configure components — `tests/test_supply_chain.py` holds them equal), and
  fpcalc is Chromaprint 1.5.1 over a static FFmpeg 4.4.9 cut to the WAV
  demuxer and the five PCM decoders the node hands it, in stages both
  Dockerfiles share; each stage writes down what it built, and its copyleft
  sources go into the sources artifact (`docs/RELEASING.md`). fpcalc no
  longer opens a file on a Docker node: `provenance._run_piped` hands it, on
  its stdin, a WAV of the source's own samples as the node's ffmpeg decodes
  them (ffprobe's sample format → the PCM of that width, up to 125 s or a
  slice's own length), for a file, a CUE slice and a stream alike; an
  ffmpeg that ends in an error before fpcalc has its window (a read error
  on a share, a kill) is no print, never the print of the part fpcalc got
  (the process holds the pipe's writing end until it has asked whether
  fpcalc still holds it, `provenance._still_read`). Not closed: an input
  that ends early (a share's read error, a dropped connection) is an end of
  input to FFmpeg 9.1 — exit 0, measured — so its print is of the part
  read, as fpcalc's own read of a file always was; `-xerror` would close it
  and also refuse a file with one bad frame, which prints today. The pipe is the point: FFmpeg 6 and later resample otherwise than fpcalc's 4.4, so
  fpcalc reading files through FFmpeg 9.1 printed 74 of the 338 reference
  files otherwise (by at most 0.0083: the same material, another address),
  and MAC-TOOLS-1's 11 025 Hz WAV would have done the same; given the
  source rate, fpcalc resamples with its own 4.4. Measured in the built
  image over those 338 files (MAC-TOOLS-1's, the owner's library, every
  kind), read in place by the node's own code: every print equals the
  release image's fpcalc on the file, on amd64 and on arm64 (against that
  arch's own reference); a `.dff`, AIFF 16/24, TTA, Ogg FLAC/Vorbis, Opus,
  ALAC 16/24 and W64 print as the release's fpcalc prints the file. A
  launcher's fpcalc keeps reading an owned file itself; its slices, `.dff`
  files and streams go the same way (Windows' fpcalc reads the pipe: 14
  files as it prints each file, a `.dff` as the release image prints it). A node does nothing after the update — no pass, no
  re-print: the stored prints stay, and a file printed again prints as
  before. Only CUE slices move, from the prints 0.3.14 stored (s16 at the
  source rate): a 24-bit image's by at most 0.00013, an APE image's by at
  most 0.00036 (9.x seeks an APE otherwise than 4.4 did), each joining its
  stored row's material group with at most one more declaration row. Every
  decoder and demuxer a library needs stays — 214 audio decoders against
  jammy's 199; missing are only external-library twins of native decoders
  (libopus, libvorbis, libspeex, libgsm), libcodec2 and `sonic` —, while
  the encoders, muxers and filters are the node's set: the MP3, AAC and
  WavPack files the tests read are generated signals kept in
  `tests/fixtures/audio/`. The m0 image is 1.17 GB on disk against
  1.52 GB, some 116 MB less to download.
- **The interpreter is built from python.org's source** (since 2026-11-26,
  IMAGE-BUILD-1): the deadsnakes PPA, which nothing pinned, failed two of
  five builds on a Pi with a 503; python-build-standalone ran bytecode
  30–45 % slower on amd64. A Pi 5 measured the first build 7–13 % slower on
  arm64: GCC's default LTO partitioning and Debian's built-in modules bring
  the loops level, and the floats' 10 % is position independence — so the
  stage is static and not position-independent (since 2026-11-30), as
  deadsnakes' interpreter is (`EXEC`), its relocations read-only once
  started (`-z relro -z now`).
- **A box pulls the image its release names** (since 2026-11-30,
  IMAGE-PREBUILT). A Linux node compiled CPython and resolved PyPI at its
  setup: 26 minutes and ~7 GB of writes on a 4 GB Pi's card, impossible
  under ~2.5 GB of memory. What decided the shape (the mechanics in
  CLAUDE.md and `docs/RELEASING.md` § "The node's images"):
  - *The image is the node's runtime and none of its code*, so a release
    that moves only code names the same image: nothing to download.
  - *A key over git's object ids of the inputs*: a tree that no longer
    matches names no image, so a forgotten rebuild cannot put a stale
    runtime under new code. The list of inputs is DATA in the file: an
    update is run by the installed agent, older than the release it reads,
    and a list in code would make the first release with a new input
    unreadable to every node.
  - *Layers that do not rest on each other*: a layer gets a new digest
    whenever any layer under it was rebuilt, its bytes unchanged — an edit
    of the entrypoint would have been 290 MB of a Nano box's 506. Hence
    `COPY --link` from a stage per piece.
  - *A registry is trusted for availability, never integrity*, and the
    builder's cache is never imported from one (it would let the registry
    choose a layer of an image the tag signs).
- **Every process tests its fpcalc before it analyses** (a 12 s synthetic
  signal, `backend/fingerprint_probe/`): it catches a fingerprinter that is
  broken or another, not one that differs a bit in one file of five.
- **The node's user takes the host user's uid**: native Docker keeps uids
  across a bind, so the image's fixed uid 1000 was a Pi's first account,
  and the user running the node lost its own folders to it. The entrypoint
  gives the node's user the uid of `/app/data`'s owner when that is not
  root.

### New music appears by itself (2026-11-17)

A new album cost a tap, and a tag fixed in a tag editor never reached the
catalogue: the scan compared paths only.

- **A watcher where the mount delivers events, over the OS's own calls**
  (`library_watch.py`: inotify, ReadDirectoryChangesW, FSEvents), known by
  the mount, never by writing into the library. Measured: Docker Desktop's
  bind of a Windows path gives a container no event for anything Windows
  or WSL writes; a Linux bind of a local disk gives every one. Not
  `watchdog`: it drops the OS's "events were lost" on all three platforms,
  and "no lost event" rests on it — an overflow queues the whole library.
- **Completeness by event, never a quiet timer.** Every read records the
  stat it took before reading, and a later change brings the file back: a
  read during a copy is undone by the copy's end. What is signed is gated
  on the content: a FLAC caught mid-copy declares its whole length, reads
  every tag and decodes 40 % with exit code 0, and the analysis made of it
  was sealed — the decode must now reach the declared length.
- **The folder is the unit of album identity**: a canon move of an album's
  first files sent the later ones to a second album; a file now joins the
  copy its folder (or sibling disc folder) holds.
- **A re-read is in place**: `media_files.id` is kept (listens, sessions,
  the queue and analysis links name it). The change time catches an editor
  that keeps the mtime.
- **No irreversible canon decision on a partial album**: a title track alone
  bound to the same-titled single and folded into it for good. Few tracks is
  no incomplete album — only the album's own declared positions make it
  wait.
- **Arrival is the file's birth here**: a copy keeps its source's mtime, so
  arrival is the birth time on this disk, else the first read — never the
  mtime (WSL's drvfs and Docker Desktop's 9p have no birth time).

### The identity worker belongs to the process, not to a file (2026-11-18)

An account made in a Docker node's Web UI never got a proof: the backend
skipped its miner when `node_info.json` sat in the identity folder, and
since the Web UI's setup that file is how every account lies on disk.

- **Who runs it is who serves the peer surface**
  (`settings.serves_peer_surface`), the one predicate the chat client reads
  too.
- **One worker per identity folder, by the OS**: an exclusive lock on
  `identity_worker.lock` for the whole run (flock, `msvcrt.locking`), dying
  with its process — not a file's presence. It binds one kernel's
  processes; between a host and a container on a Docker Desktop bind the
  process rule alone keeps them apart.
- **The account, a new key and a new certificate are events** that start or
  restart the worker (the old thread ended first — a proof it wrote after
  the new one's would be the old key's).
- **A handshake refused for what our own identity lacks waits for it to
  change** instead of asking every 15 s for the same answer.

### A streamed track takes its place at the tap (2026-11-22)

"Add to end" of a streamed album, then of an owned one, landed the owned
album inside the streamed one (B-124): a stream's slot went in only once
its fetch landed, so the queue's order was the fetches' timing. Now a
streamed track is the track itself (`source` kind `track`), committed by
the tap in one mutation, before any provider is asked — a tap that
resolved first would let a later tap commit first, the same bug with the
resolve's timing.

- **The fetch lane follows the queue**: the proxy's one serial worker asks
  the queue (`playback/substitute.Lane`) what it wants next, from the
  playing slot through `LEAD` = 4 slots — one number for what is fetched
  ahead and what the RAM budget never evicts. A removed slot cancels its
  own fetch at the source (provider contract 3: `fetching()`).
- **HQPlayer holds the queue up to its horizon** — the first slot whose
  stream is still on its way. It probes an http entry when it is added, so
  a stream it has not got cannot sit in its playlist, and a gap would be
  skipped by its own advance; a landing at the horizon is a PlaylistAdd at
  the end, gapless.
- **What a streamed row shows is a message of its own** (`slots` on
  `/api/events`), never a queue version, which repaints the queue sheet.
- **A refusal with a reason is remembered** (`_refusals`, a day, in
  memory): a provider that said "not available in this region" is left out
  of that track's next chain. A cut connection says nothing of the track.

### A tracklist slot says who wrote it (2026-11-24)

*Since 2026-12-08 (CARRY-BY-ID-1, below) no slot is a copy's: the
materialiser, `source` and `drop_tag_slots` are gone, and a removed copy
leaves an album held by nothing, which goes.*

After "Remove albums that are away" a box held 18 copies, 436 albums and
4 161 tracks with no file (PI-NODE-2D, F21): `album_tracks` has three
writers — the MusicBrainz mint, the materialiser that writes an owned
album's tracklist from its files' tags for the seal, and the seed's and a
share's rows — and no column said which wrote a row. A removed copy left
its album as a phantom built from the person's own tags, which nothing
would ever fill on a node with the streaming library off.

- **`album_tracks.source`** (`mb` | `tag`). The materialiser is the only
  writer of `tag`; a slot MusicBrainz confirms is MusicBrainz's from then
  on. Local: no payload column of the seal, never exported.
- **A removal of files takes the `tag` slots they alone held**
  (`scanner.drop_tag_slots`) — the scanner's, the CUE supersede and an
  HQPlayer library's forget. The plan is the removal rolled back, so the
  question's counts name what goes.
- **An album the seed picked keeps its slots**: on the node that builds the
  seed the picks are its own albums, and removing a pick's copy would have
  taken the pick by cascade and out of the next seed export. One definition
  (`scanner.OWN_SLOT`) is read by every deleter.
- **The backfill is conservative**: `tag` only where a file of the album
  names the slot whole and is no older than the album's first copy. In
  doubt a slot is MusicBrainz's: a wrong `mb` costs what F21 cost, a wrong
  `tag` would cost a phantom its slot until the artist's next reconcile.
- **The rows already left were removed once**, at the owner's yes for the
  one named step (`db_migrate`'s `tracklist_leftovers_v1`).

### New is what entered last (2026-11-24)

"New in my collection" ordered albums by their files' birth time alone: an
exFAT stick keeps the day its files were copied onto it, ntfs-3g keeps
none, so a stick scanned sixteen minutes after another sorted two days
before it (PI-NODE-2D, F15). The owner's rule: by entry into the database.
`album_variants.entered_at` is the start of the scan round that made the
copy's row, written once (not `created_at`, which inside a long scan runs
in walk order — the alphabet); inside one round the files' birth time
decides, since a first scan of a whole library is one round. The shelf's
key is `(entered_at, COALESCE(arrived_at, entered_at), album_id)`, indexed
(`idx_album_variants_entered_desc`), so a page reads a page of it. No shelf
reshuffled at the update: the backfill gives an older copy its arrival.

### "From here", Previous to the start, a listen resumed (2026-11-25)

Three playback acts every player has and Sautium did not (B-156, B-157,
B-158).

- **One start for every new queue**: `replace_queue(items, play=True,
  start=(item, second))`, each output starting there in the step it started
  slot 1 in before. The routes find the start by identity — the request's
  track at its place, or a session slot's position — never by a page's
  index.
- **"▶ From here" is the album page's Play all, started at the row**; the
  row's tap still plays that one track alone, and other screens keep Next /
  End — no ordered context to start in.
- **Previous is one rule, decided once** (`PlaybackManager.previous`): past
  the first 3 s of the track the status shows, a Seek to 0; within them,
  the step. The Now Playing button, the lock screen and the assistant all go
  through `/previous`.
- **Where a listen stopped is the tracker's, kept by the archive**: the
  tracker remembers the last item that sounded and its second (nothing
  written per tick), and the archive writes it on its slot
  (`session_tracks.stop_seconds`). Listening history draws one dot at a
  time — amber where the session plays, else blue at the stop — and the
  moved dot is the page's, never stored.
- **The stop survives a restart** (2026-12-10, STOP-KEEP-1, B-353): it goes
  with the persisted queue (`player.queue`'s `heard`: the slot, its second
  and length), written where the stop settles — a pause, a Stop, a listen's
  end, the output taken, gone or let go, the node's stop — never per tick,
  and the start's restore puts it back on its slot. A power cut mid-play
  keeps the stop the last such event wrote: a second or so into the track
  that played (its listen's start), or the pause it played on from. A stop
  kept while HQPlayer sounded or may sound on unheard (through a listen,
  HQPlayer gone, let go untouched at the node's stop) is `open`: HQPlayer
  plays on with no node, so the HQPlayer the start attaches drops an open
  stop when its first word is not a slot of ours playing — on a host where
  HQPlayer died with the node too; an output attached later never judges
  it. Since 2026-12-10 (HQP-STOP-FIXES-1, B-355/B-356) a first word that is
  a slot of ours paused is the stop, at that slot and second, and HQPlayer
  coming back after it went out of reach mid-play (`disconnected`) judges
  the stop kept there by its return's first word, the same way — except
  that a return HQPlayer itself says it restarted at (HQPlayer 6: its take
  counted afresh, `afresh` on the first answer said after it) and that
  shows no one else's play lets the stop stand: it was cut there, not
  played past — a return's judgment alone, never a start's. An HQPlayer 5
  names no take, so its restart is judged plainly; a status said again over
  a silence (`again`) judges nothing; the same HQPlayer attached again (its
  link: the play gate, a pick of it by another name) still owes it — its
  return and its take counted from the link's last answer, so HQPlayer back
  before the new attachment's first read is a return all the same
  (2026-12-10, HQP-FOLLOW-1: it was not, one run in three). A
  stop HQPlayer's own word settled (pause, Stop, the queue's end, a
  takeover) or the node's (a switch away, a job's hold) stands, and a stop
  on any other output is never open. A slot held at an HQPlayer (`hqp`) is
  stored as a file slot is: a queue of them comes back from storage, and
  HQPlayer's playlist is adopted only when nothing was stored. Since
  2026-12-10 (HQP-FOLLOW-1, B-357) such a slot is read against its
  HQPlayer's library (`hqp_library_files`, by endpoint and path) wherever a
  file slot is re-bound — the restore, and every row that leaves that table
  (a rescan's forget, a forgotten endpoint: its delete trigger wakes the
  queue's files listener as `media_files`' does): a path no longer listed
  takes that HQPlayer's other copy of the track, else the best rip here,
  else the track itself; one whose listed file's track the canon rewrote
  takes the new uuid, as a file slot does.

### A library of several folders (2026-11-26)

The library was ONE folder, and everything outside it was "away": a second
stick's albums read away while it was in, and the same disk at a new mount
point did it to its own (PI-NODE-2C F14). The owner's rule: a folder is
where the search starts, never the library's boundary; the library is every
folder the person has given it (LIBRARY-FOLDERS-1).

- **`library_folders`, a folder a row**, its `path` as `media_files.file_path`
  spells it; under the disks' folder the path carries the filesystem's
  UUID, so a disk keeps its folder whoever mounts it. No folder inside
  another; the disks' folder itself is no folder of music (adding it would
  join every stick by itself). The rows are cached in memory, dropped at
  each write, so the play path asks the database nothing.
- **The judges judge only what was walked**, so **away** is one thing — a
  file a Rescan did not find where its folder answers — and a folder that
  does not answer is **not connected**: its albums play as a phantom does,
  its row dimmed — never a red row that stays for a friend's stick.
- **A folder leaves by one confirmed removal, connected or not.** "Stop
  reading it" with its albums kept was rejected: it is the "outside the
  music folder" state again.
- **A disk the library never had joins by one tap**, never by itself:
  joined by itself, a backup disk of duplicates would double every album
  and a disk of audiobooks would be analysed and offered to peers as music.
  Nothing of a disk passed over is kept.

### Two positions of one tracklist are two tracks; one performance in two copies is one track (2026-11-26)

The box *Works 1965–1995*'s Disc 4 titles its first and last movement
"Pulses" (326 s and 371 s): one track, the page a row short and the closing
Pulses played as the opening one (B-135). Beside it the album's own copy
titled the same sections "Music for 18 Musicians: …": 27 rows for 14
positions (B-134).

- **A title's place among a tracklist's positions is part of a track's
  id.** `song:{artist}:{title}` is album-free, so two positions titled alike
  were one track — on the master 150 owned tracks in 82 copies and 25 195
  groups of the phantom layer's tracklists (a disc of three concertos, each
  with an "I. Allegro"). The k-th position of a title is
  `song:{artist}:{title}#k` (`tracks.occurrence`, delta 080); the first
  keeps the plain key, so every id minted before stays. Always two, never by
  length: a length tolerance would have kept two untitled pieces 0.4 s
  apart, and every mono/stereo pair, as one track. A copy held in part
  reads the positions it lacks off the release its files are bound to, so a
  node without track 1 gives track 14 the id a node with the whole copy
  gives it. Every rule that recomputes an id from a row takes the
  occurrence — without it an `IDENTITY_RULE` bump would fold every `#k`
  back. Not the recording's id: a recording is the canon's choice, which
  can be wrong, and an id made from it would differ between a node that
  binds and one that does not. Residue, accepted: an unbound copy held in
  part gives a later "Pulses" the first place.
- **One performance in two copies is one track — by a word, never by the
  print alone.** The chromaprint is the material's address, not a
  performance test: an instrumental, a clean or a mono mix of one recording
  are near-alike prints at one length. The fold of that day
  (`content.fold_copy_twins`, the print plus MusicBrainz's or the album's
  word) was retired 2026-12-02 (CANON-SYNC-1) with its keeper: a file's
  track id is a function of the file and MusicBrainz alone, so two copies
  are one track where they read one identity
  (`canon.occurrence.file_identity`), never by a fold a node holding one
  copy could not make.

### Each notice in its own domain (2026-11-27)

The rows of 2026-09-13 were never filtered: every domain's notice since
stood among Sync & P2P's rows, a second channel beside the toasts — and the
timed toast of a lasting condition was the gap the rows filled (a "not
connected" toast stood 9 s, unseen from the other room).

- **The domain is one field, named where the notice is derived**
  (`_notice_items`); the page keeps the domain → screen map, never a key
  list.
- **A state lives on its own screen; its toast lasts while it does**, each
  screen drawn from the channel itself, not derived again.
- **A report's seen moved from the visit to its toast's close**, merged in
  one statement so two pages closing two reports keep both.
- **The trail lights for two states alone** (`update`, `support_request`):
  the ones a page opened after their onset would never tell.
- Dialogs for what merely happened became toasts, form results moved under
  their button, and a chip that cannot act is drawn disabled instead of a
  dialog at the tap.

### A model stays as long as its work (2026-11-28)

The owner's idea for the Pi master, which analyses nothing and rarely
searches by sound: "AI models on this machine" gains a second choice, kept
in memory or loaded when needed (`compute.models_kept`, Settings › This
node › "Models in memory"; MODELS-ON-DEMAND-1).

- **A model is held by the work that uses it, and its last hold's end gives
  it back** (`model_cache.Hold`, `held`): a query, a page's search session
  from its word to the next word or its connection's end, the assistant's
  turns, the analysis run's halves, the background text half's drain, the
  stream enrichers' queues. Every end is an event the work already has — no
  idle bound; a literal "no query in flight" would have given the model
  back between two keystrokes. A pass waiting while HQPlayer plays gives
  its hold back (MODELS-RUN-1, below).
- **Given back means the memory too**: without `malloc_trim` a given-back
  MADLAD kept 3.3 of its 6.2 GB and the tagger on a CPU all of its 1 GB; the
  same trim after every load returned the 2.3 GiB MADLAD's load left, so
  full's kept set fell from 6.9 to 4.6 GB (its weights unpacked since
  2026-12-26, below, the load leaves nothing). Five load/give-back cycles left
  nothing behind: the old fear of fragmentation that kept every model for
  the process's life no longer held.
- **The load lock is a construction's alone** (since 2026-12-05, B-22):
  held around MADLAD's 3 GB download, it made a pass wait holding the
  accelerator's lane.
- **The default is the profile's**: kept on full and standard, when needed
  on lite. The choice applies at once and removes nothing stored.

### A weights map Windows refused ended the backend (2026-12-22)

A fresh Windows node of 4 GB died 14 minutes in, at BGE-M3's second load:
0xC0000005 in VCRUNTIME140.dll, inside torch's `embedding` (B-553,
CRASH-BGE-1). Every Windows node since v0.1.0 could.

- **Windows promises memory, and counts the promise** (the commit limit: the
  memory and the page file together). A copy-on-write view of a file is
  charged whole when it is mapped, written or not, and torch maps a
  checkpoint so: 2.2 GB for BGE-M3, though not a page is ever written. Free
  memory and a page file nobody uses say nothing of it.
- **torch does not look whether the map was made** (its MapAllocator's
  Windows branch, 2.12 to today's main; pytorch issue #209362, PR #210245):
  the tensors stand at the file's offsets from address 0, the load says it
  is done, the first forward reads address 0xC240. safetensors maps through
  the same function, so AST crashed the same way. Since then a load's
  weights on Windows are a read-only view, charged nothing, whose refusal is
  Python's error (`model_cache._weights_read_only`, written against the
  pinned torch). The outputs are the same to the bit, on a processor and on
  a card.
- **After torch's allocator was refused once, the process is not safe**: the
  refusal is a clean error, and a later allocation writes where there is
  nothing (0xC0000005 in c10.dll) — the next load, or the ladder that takes a
  batch's texts one at a time after it did not fit. So a load, and each
  forward on a processor, asks Windows first for what it takes
  (`model_cache.LOAD_COMMIT_MB`, `FORWARD_COMMIT_MB`,
  `machine_tier.take_commit`), and the ladders run on the asking's refusal.
  Asked, not read: `GlobalMemoryStatusEx`'s figure knows neither that the
  page file may grow nor a job's limit. The asking reserves nothing: it
  narrows the window, and what another program takes in between is still
  torch's to be refused.
- **OpenBLAS promises 32 MB a thread at its import**, numpy's and scipy's
  each, a thread a core up to 24. The launcher gives the backend four on
  Windows (`service_manager.backend_env`), 1.3 GB less on a 32-core machine
  before any work; on Linux the same pages cost nothing until they are
  touched.
- **Reproducing it needs no small machine**: a job object with a commit
  limit (`JOB_OBJECT_LIMIT_PROCESS_MEMORY`) around the process. A sampling
  thread misses a load's peaks, since a load holds the GIL: the process's own
  counter (`PeakPagefileUsage`) has them.

### The translator's weights are not packed (2026-12-26)

A Windows laptop of 32 GB, its models loaded and at rest: the backend held
14.7 GB of commit with 0.1 GB of it in memory, and other programs were
refused theirs (B-680, COMMIT-1).

- **The translator was most of it.** On an Intel processor CTranslate2 packs
  each int8 weight for MKL, into buffers of about four times what it writes
  there: a model of 2.75 GB committed 11.8 at its load on Windows and kept
  9.6 (B-558). Linux gives only the pages written, so no Linux figure showed
  it: 9.2 GB mapped, 2.8 in memory.
- **`CT2_PACKED_GEMM=0`, set by `translation.py` before the library's
  import**: 2.8 GB mapped, all of it the weights, and the load's peak in
  memory falls from 5.3 to 2.8. The library reads the variable once a
  process, at its first model. Any other make of processor never packed.
- **Its price is a warm query's 0.1 s**: 0.45 s against 0.36 on eight
  threads, 24 queries twice, every translation the same.

### The Output scan says itself (2026-12-01)

On the master's first day on the Pi, Audio output showed no renderer (the
KANN was off, the phone's screen off), and "No renderers found yet" read
the same before, during and after a scan that found nothing (B-222).

- **The scan is a state the node says, its course events** (`scan_said()`,
  told on the Library's words by name, `outputs`): a screen's word rides the
  page's stream, never one of its own. The count is told at each step and
  answer, coalesced by count, no timer.
- **A device appears at the scan's end, not as it is described**: rows drawn
  earlier could be taken back at the end (the UDN-claim rule decides an
  address only once every answer for that UDN is in).
- **A known device the last scan did not reach stays, dimmed, "not
  answering now"** (the 32 most lately reached). Behind the docker bridge,
  which passes no SSDP reply from an ephemeral port, the scan also asks
  every address it remembers a renderer at directly — a held one within the
  whole 5 s (a KANN in Wi-Fi power-save wakes its radio seconds after the
  first packet), one an earlier scan alone found within 2 s, so a sleeping
  phone holds no scan.

### The node waits while HQPlayer plays on its machine (2026-11-28)

The master, started again beside HQPlayer Desktop after three days down,
took the listening machine's headroom: the backend at ~74 % CPU,
PostgreSQL at ~125 %, the WSL VM at 16.3 GB (~11 GB of it the database's
page cache) and Windows with 0.7 GB free (B-175) — 485 GB of block reads in
six hours, the walk planning over 3.4 M tracks every few minutes for a
network of one, the bio step's backlog, the canon. Turning Background
enrichment off took the node to ~1 %.

- **One switch, set by the party that knows.** `load_meter.listening` is
  whether HQPlayer plays on this machine: the PlaybackManager sets it on
  every status it says (`_push_status`) — HQPlayer here playing, starting
  or building its filters, or lent to a job; an HQPlayer on another machine
  (its DSP on its own CPU), the browser, DLNA and the built-in player are
  not (the owner, 2026-11-28: the built-in player joins at a reported
  glitch or with a native output on small boards). It replaced a 2 s probe
  of "any output playing" and a 30 s lease: every reader of "playing" reads
  the one definition.
- **A pass waits at its item boundary, never inside one** (`hold()`,
  `hold_async()`, no timeout; the falling edge wakes them): between two
  items with no transaction open and no lock another party needs — the
  canon before `algo_canon` (inside it the wait would hold the canon's and
  the dump's lock across the listen); a dump job past its first COPY under
  its load lock, which a half-loaded dump needs held. An item in flight when
  the play begins runs to its end.
- **No resume delay** (a delay would be a timer guessing the person's next
  press). What never waits is listed in CLAUDE.md; the DHT's key
  re-announce is among it because it is how peers find the node.
- **Across processes: the lock that already was** (`PLAYBACK_LOCK_KEY`):
  a launcher's follower waits in `pg_advisory_lock_shared` for the release
  — or the backend's death, whose session takes the lock with it.
- **Memory.** On Docker Desktop for Windows the page cache a pass fills sits
  in the WSL VM, and `autoMemoryReclaim` hands it back only while the VM
  idles — the yield is also that precondition. A Linux node's cache is free
  memory to the kernel; what competes there is CPU and I/O.
- **Whoever plays through it** (2026-12-02, HQP-HERE-1, B-233): with the
  node's output elsewhere, a lab node's DSD256 play through the master's
  HQPlayer met its whole load. The driven HQPlayer's link keeps one
  connection that sends `<Status subscribe="1"/>` and nothing after it, and
  HQPlayer's pushed PLAYING is the switch's second source. A failed dial is
  never followed by a dial at once (B-231's 189 connections an hour). A
  known limit: HQPlayer pushes nothing while it builds the filters for
  another app's start (14 s in the lab), so that build meets the load.

### The music's wait gives the models back on every road (2026-12-01)

LISTEN-YIELD-1 left two roads that held memory or the card through a
listening (MODELS-RUN-1: B-195, B-183): a person's analysis run kept its
models through its waits, and a stream's analysis did not wait at all —
sharing the card HQPlayer's CUDA offload uses.

- **No generator keeps a model of its own.** The generators read their
  module's cache at each use, the one owner the give-back empties: ending a
  hold alone had freed nothing, since the generator's own reference kept
  the weights.
- **A hold lapses for the wait** (`Hold.let_go()` / `take_again()`); the
  run reads no mode. The next batch's load (0.4–1.3 s warm, up to 3.8 s
  cold) is no part of its pace, and it is the pass's first load too: a pass
  begun while the music played had loaded its model only to give it back at
  its first seam.
- **The batch decoded ahead goes too** (58–460 MB of audio): a wait at the
  seam abandons that decode, and the batch is decoded again after it.
- **A stream's analysis waits on disk** (`data/stream_spool/`, the bytes
  as fetched — the chromaprint is of these). Beside the transcode cache,
  not in it: that LRU evicts what it can make again, and a spent demo
  listen cannot be fetched again. The lyrics' LRCLIB fetch does not wait,
  so the assistant has the lyrics of a streamed track still playing.
- **The posture**: the spool holds a demo listen's bytes from its landing
  to its analysis, across a restart — the RAM queue held them as long
  before. It is analysis's input and nothing else (the design session, Q8):
  no route, token, proxy path or way in of the queue opens it, a test pins
  it, and an excerpt is never written.

### An album page names every artist of the album (2026-12-07)

ALBUM-CREDITS-1 (B-278): the header named the most frequent primary artist,
so "Stalker" showed Robert Rich alone and nothing on its page led to
Lustmord. On the master's copy 249 of 3 208 bound owned albums change
header, 208 of them to a credit of several names.

- **The header is MusicBrainz's credit of the group**, as credited, joins
  kept; a derived local fact (`album_credits`), not an identity — tracks
  keep the reading's artists, and no binding is written (the design
  session, rule 1).
- **A composer leaves the header only on three conditions together**
  (the design session's Q1): MusicBrainz writes him before its `;`, the
  album's tags name him a composer, and he performs on none of its tracks.
  The test the prompt first gave — any credited name on no track who
  composes — dropped performers too (five shapes on the master's copy, a
  singer-songwriter's own credit among them); those stay, as tests.
- **A credited artist on no track is owned and lists the album** (rule 5)
  but engages nothing: no gate reads the table. His page asks Last.fm for
  his bio when opened, as a composer's does (Q4); the background step's
  gate is unchanged.
- **A slice-fed node asks MusicBrainz for the group** — a slice's rows only
  nominate — and the answer's arrival is the event (rule 6).
- **Open**: the canon's defects the measure met (§ 0.8 of the record) are
  BACKLOG's, not this slice's.

### A bought copy of a phantom takes its slots, and its album keeps its group (2026-12-07)

COPY-SLOTS-1 (B-299): the owner bought lawful copies of albums the seed had
as phantoms; scanned and analysed on the master, they left the seed report
with gaps. The files' tracks (their tags' titles, a store's suffix on every
one) stood beside the phantom tracks the slots held; the cascade's apply
wrote NULL over the minted group, and its re-pick, held to no group, took
three takes off a best-of; a copy numbering two discs as one opened holes
and doubled tracks on the tracklist. The design session's answers (record
§ 0.11):

- **The file's track survives; MusicBrainz's slots move onto it** (Q1 A),
  at the end of the settle (`occurrence.slots_onto_copies`, through
  `move_slots`). The cost, accepted: a slot carries the tag's words until
  the store suffix is stripped for every user (B-300); the seed report says
  per pick how many slot titles differ from MusicBrainz's print beyond the
  fold — informational, never a gate.
- **Two file tracks of one recording leave its slot where it is**, counted
  (Q3): which one the slot is is no one's to say here — nor which place a
  file is of a recording the tracklist holds twice (a merged MBID's too).
  A seed's or a peer's slot this node moves is its own from then on: the
  move shed the author's seal, and the copy's track must travel on one.
- **The cascade's apply writes only its own group, and only a change**
  (Q4): a minted, positional, AI, person's or sealed-elsewhere group stays
  even where the plan agrees — a relabel would shed the seal for nothing —
  and the plan's other group is counted (Q5). Since round 3 it never writes
  NULL over a group: a plan that finds none is a copy that matched nothing,
  and the destructive write wants positive evidence — a group it set wrongly
  goes only when a plan verifies another (the narrower risk of the two; Q4
  had let it clear its own). A minted group cleared before comes back from
  the tracklist the album holds, never from a search.
- **Every tagged file keeps a row, and a disc MusicBrainz numbers whole
  keeps its numbering** (Q6 A, and the design session's answer to review
  round 3; gone 2026-12-08 with the rows, CARRY-BY-ID-1 below): the carry pushes only a track with a sealed slot, and the seed
  exports a pick's numbering whole, so the copy's rows on such a disc are
  laid past MusicBrainz's last place (and the rows that follow it) in the
  copy's order, at the next free places, never dropped — a place is no
  identity. Whole is read by MusicBrainz's track count where the node holds
  the group's media (the slots hold every place of the medium they hold
  most recordings of, from the disc's first; slots past its last — a data
  track's, rows the seed or the carry brought, which land as `mb` — leave
  it whole: review round 4), by places only where it holds none; a misread
  costs order, never a row. Past the last an imported row is another
  node's, never MusicBrainz's place: it never takes the copy's own row of
  its track (review round 5: round 4 let the master's laid bonus, carried
  to a node owning the same CD, take that node's sealed row), and where the
  copy holds no row of that track it is the track's row — none is laid
  beside it (round 6: seed first, then the scan, doubled it). The pass runs
  in SQL by the owned albums' keys and commits under the derives' lock
  before it signs, the lock the seed's and a share's import take before
  their first row: on a clone of the master's data, 6.1 s a wake before,
  0.12 s after (round 4, 2026-12-07). The way there: the
  first build took any broken numbering for the copy's fault and on the
  master's copy left holes in four copies' tracklists and took a 15-file
  album's tag rows whole; the second read a disc numbered on from the first
  (19–36) as a part and wrote a copy's 18 rows beside it; rounds 1–2 refused
  a row past a hole, a pregap and a file whose place a leftover held, and
  read a leftover slot at 1 as a tracklist — files with no row, their
  analysis off the carry (the 2026-09-03 loss's class).
- **A seed's slot takes the place of the node's track of its recording**
  (Q10, A in this slice): seed v4's nodes held the old phantom track at the
  place, and `ON CONFLICT DO NOTHING` would have left them with two tracks
  of one recording, the analysis on the one no album holds. It is B-262's
  rule — the author's tracklist over the node's own derivation — at the
  same album id; where the node holds a copy, its own settle governs.
- **A track merge carries `demo_plays`** (Q9): a fold never opens a second
  full stream; and an A/B sitting's passage and the gate's refusals.
- **The repair only wakes** (Q7 A, `copy_slots_v1`): the background canon
  does the work at its seams, quiet hours included.
- **Open**: `normalize("#4") == normalize("4")` — two songs of one artist
  share a track id (B-301, with B-300's identity slice).

### An analysis travels by its track's own id, never by a tracklist row (2026-12-08)

CARRY-BY-ID-1 (B-310). The owner's question of 2026-12-07, after
COPY-SLOTS-1's six rounds placing a copy's rows: what has a track number to
do with an analysis? The carry offered a track only with a sealed tracklist
row under a sealed RG-anchored album; a track's id holds no album, no record
names one, the receiver never read those seals, and a carrier answers only
with ids it holds, so a damaged id is never asked for. Step 0 measured it on
the master's data: the condition protected no integrity and held back 5 530
first-hand tracks, 1 671 of which pass the track-level conditions.

- **The carry's offer has no album condition**; the carrier finds a
  recording's track by a MusicBrainz slot or by the track's own binding
  (`track_mbids`): an owned track whose album holds no slot of it is found.
- **`album_tracks` is MusicBrainz's tracklists only.** The materialiser,
  the lay, `_numbered_discs`, `drop_tag_slots`, `OWN_SLOT` and the
  `album`/`album_track` seal kinds went; delta 093 deleted the `tag` rows on
  albums with a copy, dropped `source`, its type and the album layer's
  seals. An owned album's tracks are its files': its page, the stream
  substitute (`_copy_track_queries`), the share's scopes, the gear advisor
  and the artist-photo evidence read them.
- **A seed pick's tracklist is MusicBrainz's as the master derives it**:
  the master's discography run writes it (owned or not, the edition its
  copy holds first; nothing written where the places agree — never
  compared by track, or `slots_onto_copies` would loop); a receiver takes
  it whole from the seed's import and never re-mints it (the pick rule
  runs on the master alone; a moved slot keeps `imported`). Seed v4 still imports (its seal columns are not read);
  seed v5 waits for the master to run the release that carries this.
- **An imported album's group is its author's word** (`AUTHORED_ELSEWHERE`,
  B-267 (b)): `imported` with a group — the rows the seal held, only a
  grouped album having been sealed. One that came with no group (a share's
  owned album MusicBrainz gave no places) takes its group from this node,
  then MusicBrainz's tracklist on the shared tracks.
- **The print** is tamper-evidence and the public statement of the audio
  analysed, never a match against the receiver's audio
  (P2P-SYNC-INTEGRITY.md). Open: one id over two recordings (B-301). The
  carry's rarest-first order (B-311) moves since 2026-12-08 (CARRY-OFFER-1):
  the carrier publishes what its answer would name (the carry filters), and
  the pusher leaves out the rest before it cuts (P2P_NETWORK.md § Carry).

### Each layout is its base design scaled to the width (2026-12-08)

FLUID-SCALE-1, the owner's decisions of 2026-12-07 and -08: the root
font-size had been locked at 13px from 360 up, so a 393 or 430 phone
showed the 360 design with more room around it — a different picture,
where a row that fit at 360 could wrap or crowd elsewhere. Now a screen
shows its layout's base design scaled to its width: the phone's 360 at
13px under 600, the tablet frame's 818 at 16px from 600 to 1023, the
frame's 1280 at 16px from 1024, held at 24px from 1920. A check at a
band's base width is a check of the band.

- **The frame opens at 600, not 768**: Material 3's compact/medium
  boundary. A foldable's inner screen (690–744 wide) got the phone design
  at a 25–27px root, and a 360-high landscape phone gave the bottom nav
  and the mini-player two thirds of its height; the rail leaves it 79 %.
- **Every band scales, none holds a size**: a band held at 16px (build 4
  held 600–1280) broke the design's logic at its edges — 1024 × 768 was
  too large — so each band scales from its own base, and the root steps
  where the layout changes (21.6 → 11.7 at 600, 20.0 → 12.8 at 1024).
- **No floor**: small type on a sharp screen reads ("11 px is fine; a
  90s 14-inch monitor had 9 px"). A floor at 13 had kept a page zoom
  working under 360.
- **Browser zoom is undone inside a band** — it narrows the CSS width the
  root follows — and shows only across 600 or 1024 or above 1920; on a
  phone a page zoom never enlarges the page, pinch zoom does. Accepted by
  the owner for now; an in-app text-size switch is B-315.
- **The text is the design's size**: Chrome for iOS's Zoom Text, written
  inline on `<body>`, is outranked by one `!important`
  `text-size-adjust: 100%`.

### More is sections by purpose, a tile says its state (2026-12-08)

MORE-BUILD-1 built MORE-IA-2 § 7 (the design of 2026-12-07, the owner's
answers of -08): More's drawer is two rows (HQPlayer, Audio output) and
nine tiles; Profile is the person, This machine the box, My gear the chain,
Support and Network sections of their own; a settings screen is a stack of
groups one gap (24) apart.

- **A tile's state comes from what the page already hears**: the notices
  snapshot (`update.available`, `support.request.*`, `hqplayer.dac_gone`),
  HQPlayer here's reads, the hardware answer at the drawer's build and each
  open. No new stream word: `update.available` already carries the offer.
- **The drawer hears HQPlayer here without asking it**: `hqpHere.hear` is
  an ear, not a view — a view makes a read a "look", which asks HQPlayer
  itself; a drawer open is no reason to probe it.
- **HQPlayer on this computer is a page of This machine** (the owner's word,
  Q6): it is the box's program, reached whatever the output; HQPlayer's
  screen keeps a row to it under Connection, and HQPlayer's own settings
  stay there after Filter. The DAC's toast leads to the page.
- **No shim for `#more/sync`**: the address lands Home, as any unknown one.

### An HQPlayer library's forget, import and resync name their set a part at a time (2026-12-11)

MEM-BOUND-1 (B-373): a forget of a 35 000-file HQPlayer library was
OOM-killed in a memory-capped PostgreSQL, and an import once. Measured on a
Pi-shaped server (work_mem 16 MB), the backend's own memory rose linearly
with the set, by one statement: an id array literal (`= ANY(CAST(:t AS
uuid[]))`, which psycopg2 sends as `ARRAY['…', …]`) is parsed and planned
element by element (a selectivity estimate each), ~1.5 kB an id. At 35 000
the forget peaked 70 MB above the backend's ~22 MB, the import's settle 45,
a resync 40 (its jsonb list of the known files' composers).

- **`db_pool.id_batches`** (`ID_BATCH` = 500) names such a set a part at a
  time in these steps: `hqp_library._forget` and the resync's writes,
  `derive_composers` and `rederive_commas` (one derive over its set), the
  settle's reads (`_copies`, `_completion`, `_album_credit_follows`,
  `slots_off_owned`, `slots_onto_copies`, `settle_slots`) and
  `discography.move_slots`'s sweep, the scanner's prune of a local library
  (`_prune_files`, its dry run the Rescan's and Away's question too; the
  yes's `_still_missing`; the relink after it; the plan's folders,
  `main._new_prune_plan`), the Rescan's held-files read (`_HELD_SQL`), its
  away copies seen again (`_mark_present`), and the rows and folders of
  the files it reads again (`_REREAD_ROWS_SQL`, `_classify_dirs`, the
  folders' other rows' albums after). The
  HQPlayer library's
  steps peak at the backend's own now (21–33 MB at 35 000, flat with
  size); the capped server that killed the forget twice ran it through
  twice.
- **Not bounded, as of 2026-12-11:** the Rescan's set-aside
  (`_GONE_COPIES_SQL`) judges a copy by the whole missing set at once
  (every file of it missing), so a part is not its unit. Not audited for
  the same cause: what the Rescan does with the files it reads again
  (`reread_metadata`, `move_albums`). The cause-level
  form for it and for all of these, the set as a bound parameter the
  server never plans element by element, needs server-side binding
  (BACKLOG B-375).
- **Each statement over all its parts before the next**, so every row's
  rule reads what the whole step before left, as one statement would; the
  derive's sweep follows every part, judging an artist one part dropped and
  a later part names again once. The tests run each step whole and a part
  of one id at a time from one state and compare what they leave.
- **Parts, not one array value:** sending the set as ONE `'{…}'` literal
  (a single Const) was measured too. The planner still estimates `= ANY`
  over a constant array element by element (8.3 MB of planner memory for
  one 35 000-id statement, against 11.8 for `ARRAY[…]`), and at 35 000 the
  forget peaked 54 MB, the import 49, the resync 63, against 25 in parts
  (the same time). `IN (SELECT unnest(…))` plans flat but still holds the
  1.3 MB literal's copies and its hash, ~8 MB an array at 35 000: still
  linear, while psycopg2 inlines every parameter into the query text.

### Lyrics are asked as they are played; Genius is gone (2026-12-11)

LYRICS-2, the owner's decisions on LYRICS-1's R1–R4 ("Погоджую пропозиції
по лірики"):

- **Genius left the code** (`genius.py`, `lyricsgenius`, its fallback, the
  CLI's `--source`, `GENIUS_ACCESS_TOKEN`): its terms forbid the scraping its
  lyrics came by and any AI use, an embedding included. What it gave a node
  went with the data step `genius_lyrics_removed_v1` — its rows, every lyric
  vector of a track holding a Genius text (a vector names no source), its
  fetch states — the owner's yes for that named step. On the master's copy
  of 2026-11-30: 2 597 rows (907 texts), the vectors of 907 tracks (907
  chunks; 47 of those tracks embedded again from LRCLIB's text by the
  lyrics_emb step), 20 874 fetch states; the 2 499
  tracks whose lyrics were Genius's alone lost LRCLIB's old verdict too
  (1 080, mostly misses of March 2026), so each is asked again at its play.
- **A text is asked when its track plays or is opened** (`lrclib.ask`): the
  playing track (`PlaybackManager._ask_lyrics`, once per track, off the
  status thread; never an excerpt, and a stream with no copy here only
  where `STREAMING_PREVIEW_ANALYZE` lets streams be enriched), a stream's
  lyrics enricher, `GET /api/player/lyrics`. A person's play never waits
  for the music. The owned library ahead only under the owner's switch
  "Lyrics for the whole library" (More → Library, off by default), the
  background's lyrics step, which waits while HQPlayer plays. Every one of
  them asks through `lrclib.ask`, one ask per track at a time; the stores
  are upserts. LRCLIB learns what is
  played, not the library. The assistant's `get_lyrics` reads the database
  only: the MCP server's login cannot write, so a track never played has no
  text for it yet.
- **LRCLIB's rules** (its API terms § 2, its docs): one pace per process
  (0.7 s, `lrclib.PACE_S`), every wait the pace's — the batch's and the
  CLI's sleeps went; `Retry-After` honoured for every request of the
  process, with jitter, the persistent cooldown armed only past 30 min or
  for a 429 that names no end; a User-Agent naming Sautium and its
  repository.
  Registering Sautium as an LRCLIB application is the owner's step.
- **Not in it:** lyric vectors over P2P, LRCLIB's dump, a short-text line,
  carry. A lyric's text never travels. Lyric vectors stay local today; the
  owner decided on 2026-12-11 that they will travel without their text
  (B-401), a slice of its own.

### The network's data terms, version 1 (2026-12-13)

TERMS-1 (B-411) on LEGAL-TERMS-1, the owner's answers of 2026-12-13
(LEGAL-TERMS-1 § 9, in the private records, verbatim):

- **Option A**: one network-use licence for every record a node publishes,
  binding everyone who accepts — the maintainer too; no licence of the
  network's records to anyone outside it (Option B) without a plan, a new
  version, its own tick and a lawyer.
- **An acceptance covers the node's earlier records**, for network use
  only: vectors computed before it are sealed at the notary's wake after
  it, naming version 1.
- **Ukraine's law; the court of Ukraine for the maintainer's place of
  residence**, for disputes between a participant and the maintainer alone
  (clause 11, the owner's word of 2026-12-14), a consumer keeping the law
  and the courts of where he lives; no arbitration (Ukraine bars it for
  consumer disputes).
- **English alone** (the owner's word of 2026-12-14: the Ukrainian text and
  clause 13 on the two languages went before version 1 was in force
  anywhere): one file, `desktop/p2p/TERMS.md`, its sha256 in the code
  (`terms.TEXTS`), unconverted by git (`-text`) so a Windows checkout hashes
  the same; the app and the site show that file, never a second copy. It
  sits beside `terms.py` and not at the root because a Docker node reaches
  it through the `./desktop` mount it already has: a file mount of its own
  let Docker Desktop make an empty folder where the file was missing (its
  engine passes `create_host_path: false` over).
- **Version 1 is the owner's text** (his yes on its words, 2026-12-14).
- **One answer, in the Web UI, through one route.** A sheet asks at the
  first page that finds the newest version unanswered — a new account's
  reload and a launcher's first Open Web UI land there, so the launcher's
  Tk wizard, which runs before the node has a database or a key, holds no
  copy; Network's Terms row reads it, accepts it later and says when.
  "Not now" leaves the node as it was, without lyric vectors, until a newer
  version. The Accept is said as a change report: the node's key signs a
  statement of it with every lyric pull, and nothing undoes it.
- **Clause 8's stop is a local list** (`withheld_records`), per track and
  kind of record, honoured by every serve path of the kind and deleting
  nothing; a CLI writes it (`python -m withhold`), no page: rightholder
  letters reach the maintainer, not a node's owner. The life-data merge
  carries it by track and kind, and never the acceptance: a node set up
  anew asks for the terms again (the owner's answers of 2026-12-14).
- **Version 2** (2026-12-23, TERMS-2, B-607 a; the owner's yes on its
  words): clause 6 says that a lyric vector's signature names the version
  of the terms and an audio analysis's names none, clause 10 that only
  lyric vectors wait for an acceptance — version 1 said both of every
  record, and audio analysis was never held back by the terms. Every owner
  is asked once more; an owner of version 1 who answers "Not now" goes on
  under version 1, and vectors sealed under it stay good.

### A reachable node lists itself in the directory, on either runtime (2026-12-14)

DOCKER-HINTS-1 (B-430, PEX-CHECK-1's side finding). The Worker's capability
directory shipped on 2026-08-22 with only the launcher listing itself: a
Docker node then had no reachability verdict (it took itself for reachable)
and no UPnP, so listing it would have named addresses nobody had tried.
When the verdict and host networking reached it (2026-11-17), the listing
did not follow, and a reachable Pi was a volunteer only the DHT and the LAN
could find. No rule kept it out; the Worker refuses only the master.

- **One rule, in `desktop/`** (`node_hints.Volunteer`, `capabilities`): the
  launcher's loop moved there and both runtimes build it. Listed only when
  it is not the master, has a key, its verdict says reachable at the port
  peers dial, and its peer surface answers there.
- **Asked at events, renewed at the directory's own pace**: the verdict
  (which a mapping made or moved asks again) and the identity's event wake
  it; the hour is what the Worker's 2 h keep forces. The launcher's first
  look used to come at its start, before any verdict, so a reachable
  launcher was listed about an hour after every start; it is listed when its
  verdict turns reachable now.
- **A bridge node behind a trusted front is never listed.** The port it
  names is the front's on the host, which the container cannot dial; its
  own surface behind the front speaks plain HTTP. A check it cannot make is
  a no. A bridge node with a plain forward is listed on its verdict.
- **The master stays out**: it publishes `/master-hint`, which clients ask
  last by design; a master in the directory would be one more volunteer
  everyone could pick first.
- **The listing follows the owner's switches** (the security review's L3, the
  design session's word): this slice began listing Docker nodes whose owner
  may have turned sharing off. While the node passes nothing on, its sync,
  slice and dump capabilities go (their routes answer 403); relay follows
  its own switch; with both off nothing is registered. Each move wakes the
  listing — a new `NOTIFY sautium_relay_on` beside `sautium_relay_off` for
  the launcher, `relay_hooks` and `sharing_hooks` in a Docker node's process.
  The Worker has no withdrawal and none was added (its deploys are the
  owner's): an entry made before the switches went off lapses within 2 h.
  The launcher listed this way before too; the DHT's capability keys
  followed no switch until P2P-OFFER-1, the same day (B-440, below).
- **IPv4, and a retry inside the entry's life** (review M1, L2): a
  registration goes over IPv4 alone — the Worker records the family it
  sees, both peer surfaces listen on IPv4 — and one the Worker did not take
  is asked again after 15 min or its `Retry-After`, not at the 2 h edge
  where the entry had already lapsed. Inherited from the launcher's loop.
- **Known limits**: nodes of one account hold one key, so they share one
  entry (the last registration wins) and the key's daily cap at the Worker.
  Until P2P-OFFER-1, the same day (B-441, below), the verdict kept no port:
  after a lost mapping, until the next probe, the listing — as the DHT's
  announce — named the fallback port, where a client's pinned handshake
  failed.

### What a node offers is read in one place, and the verdict keeps its port (2026-12-14)

P2P-OFFER-1 (B-440, B-441; DOCKER-HINTS-1's review). The directory's
listing followed the owner's switches, the DHT's capability keys did not:
a node that passed nothing on still held `Sautium-cap:mbdump`, and a
Docker node's relay key waited for its next verdict after the switch came
back on. And the verdict was a bare status: a mapping lost left the node
"reachable" at a port nobody had tried until the next probe, so it
announced, listed and relayed there.

- **One source**: `node_hints.capabilities` over the sharing switches, the
  relay switch and the dumps, which each runtime reads as `_offer`; the
  directory's `Volunteer` and the DHT (`_hold_offer` →
  `DHTService.hold_offer`, each of `mbdump`, `lbdump`, `relay` held while
  in the offer) both read it, the relay key narrowed by the caller to a node
  that may relay and has room. Asked at the events that move it: a Docker
  node's one hook on `sharing_hooks` and `relay_hooks`
  (`main._offer_follows`), a launcher's `NOTIFY sautium_sharing`,
  `sautium_relay_on`/`_off`, the dumps' notifies, the verdict and the relay
  cap step. A key already held is not announced again (the 15-min cycle
  keeps it); one dropped lapses at the DHT's own expiry, 45 min on
  libtorrent's storage (no withdrawal exists). The node key is presence, not
  an offer, and stays whatever the switches say; whether a node that passes
  nothing on should leave it is filed for the owner (B-453).
- **The verdict keeps its port**: the probe's is the port it dialled, the
  passive tell's the port its request's Host names (`addrs.host_port`),
  counted only at the port the node names and never taking a verdict away
  (a Host is its sender's to write: narrowed, not closed, B-459; since
  2026-12-20 it never overturns the probe's "no" at that port, asking the
  probe again instead — still open at a port no probe has said "no" about,
  P2P_NETWORK.md § "The verdict keeps its port").
  Every consumer asks `ChatClient.reachable_at(port)` at the port it names:
  the DHT's gate (`set_verdict`, asked again at every move of the announce
  port), `_relays()`, the `Volunteer` and the client's own relay need. A
  port move (`recheck_reachability`) re-says the verdict to every consumer
  at once, then probes. A node reachable only at its old port recruits
  peer relays as an unreachable one does; a relay's knock on the port its
  voucher names is the passive proof there, and lets it go. No wire,
  admission or master change: the paths are an unreachable node's, bounded
  as its are (K=2 relays; a recruiting pass at a port's move, a verdict's
  change or every 10 min, never at a relay's word; a relay's refusal for
  the `retry_after` it names; the master's voucher once per stream connect,
  its call-back's 60 s cooldown). The DHT re-reads the offer on every
  relay cap step too (15 min), the events' safety net: a switch's read the
  database did not answer is held there at the latest. A key whose first
  announce waited on the lane at a switch's move goes out once and lapses.
- Tests: `tests/p2p/test_p2p_offer.py` (both runtimes on a real database,
  the owner's moves through the route and their events), the lost-mapping
  knock in `test_relay_admit.py`, the port in `test_node_hints.py`,
  `test_directory_volunteer_backend.py` and `test_addrs.py`.

### A handle promises the drag (2026-12-15)

SHEETS-DRAG-1 (B-450) on the owner's answers of 2026-12-15 to UI-TILES-1's
survey of 37 sheets, given after their screenshots. The drag down that
closes Now Playing and More (SWIPE-SHEETS-1, 2026-12-13, B-418) is the one
gesture; what changed is where it is wired and where a handle is drawn.

- **Every sheet that draws a handle leaves by a drag down**: the add-gear
  family's 21 sheets (`addGearDrag`) and the card of a filter's or a
  modulator's name, each through its own close — its ×'s, so a picker
  answers no pick and Backup stops listening. A half-filled form drops what
  was typed, as the scrim and × do (answer 1).
- **While the data terms ask, a drag is Not now** (answer 3): the button's
  own answer, the same request, the handle kept. A close may return its
  promise, and the sheet stays away until it settles: one the node refused
  springs back with the node's words, as the button's tap leaves it. A drag
  while Accept is in flight waits for that answer and gives none of its own.
  Opened from Network after Accept, the drag closes them.
- **The identity sheet's drag is its ×** (answer 4): closing decides
  nothing, and the node's next word asks again; it still has no scrim close.
- **A sheet that does not drag draws no handle**: Sort albums by and Pick
  variant lost theirs and stay centred cards (answer 5; the reference's
  bottom sheet is not built). The full-screen sheets and the centred
  dialogs are as they were (answers 2, 6).
- **The tablet's cards draw no handle** (answer 7), as More's card: the
  head takes the handle's room, so the title stands where it stood, and the
  head still drags.
- Tests: `tests/test_sheet_drag_js.py` runs each family's opener as
  written on `tests/dom_page.js`, and counts the wired sheets against the
  ones the shell builds.

### A step at the queue's end sends nothing (2026-12-15)

PLAY-ENDS-1 (B-464). Next on the queue's last track, playing on HQPlayer
Desktop 6.4.2, showed "HQPlayer did not take Next: HQPlayer refused Next":
HQPlayer refuses its own Next at its last entry, with no words, and the
node's step on an in-step mirror sent it there, never asking whether a slot
followed. A tap a moment behind another device's, and the assistant's
`hqplayer_next`, met the same. The other outputs shared the cause: a DLNA
renderer's load past the end said "stopped" while it played on, the
browser output answered a refusal with no words.

- **Whether a step exists is the output's one judgement**
  (`PlayerBackend.beside`): the nearest slot that way the output holds or
  will hold — on HQPlayer a slot it refused is passed over, a pending one
  counts. None: nothing is sent, nothing refused, the track plays on, and
  the output says so (`next()` None). On HQPlayer, where no status has
  named its entry yet, or where its own advance since the last status read
  would change what the step does (onto the last slot, or past or before
  one it holds no entry for), the step reads where HQPlayer stands in its
  own command sequence — only there, never at each press; every branch of the step (a stopped spot, a press, a start waiting
  for its stream, a removal playing out) counts by the same judgement. Where
  the slot beside is one HQPlayer holds no entry for (the horizon's, a
  landed slot not yet handed, one whose bytes are away), Next is a tap on
  its row: a stream on its way waited for, one in hand handed with the
  queue from it; a horizon whose stream failed is passed over.
- **The status says it** (`at_end`, folded in where every status passes,
  `PlaybackManager._push_status`; said again after a queue edit that moves
  the end while the output's slot stays, judged at the track the status
  named where it sits now, never by its stale number — its number and the
  queue's version read from one view of the queue, the track kept in radio
  too — and set under the status lock so no newer status is overwritten).
  Never in radio, which refills ahead. Now Playing's and the mini player's Next are dimmed by it, and the
  browser output's lock-screen Next is taken away with it; the page counts
  nothing itself.
- **Previous stays enabled** on the first track: past its first 3 s it
  restarts the track on every output, as it did; within them, on HQPlayer,
  it now sends nothing (HQPlayer's own Previous went before), and on the
  renderers it restarts the track, as before.
- The route answers a step the output found at the end `{"ok": true,
  "end": true}`, from what the output did; the assistant says "The queue
  ends here: there is no track after this one." (Next) or "The queue starts
  here: there is no track before this one." (Previous within the first 3 s
  of the first track, on HQPlayer).

### A remote HQPlayer's stop names the rates, both ways out (2026-12-15)

PLAY-ENDS-1 (B-465). The owner's HQPlayer Desktop 6.4.2, driven from
another machine, SDM at 45.1584 MHz with the adaptive output rate checked,
stopped a 48 kHz stream at once: its log said "Requested filter not
possible with this rate combination 48000/45158400", then, after a
restart, "No suitable output rate for 48000"; at 49.152 MHz it played. The
node called it "a decoding problem": a provider's stream has no file row
and HQPlayer names a rate only once it plays, so the rate check had no
source, and on another machine it reads neither HQPlayer's log nor its
settings.

- The stream's rate is the one its bytes declare to HQPlayer (the media
  proxy's `source_rate`, a FLAC's STREAMINFO).
- Where the adaptive output rate is not known and no line was read, a stop
  is judged by both rules (`hqp_rate_check.stopped`) and said with both ways
  out, each under its "if": the rate to pick if HQPlayer picks the rate
  itself — the highest of the track's family it lists — and, if it does
  not, the fixed rate's fix (a filter described as Any; never the adaptive
  output rate turned on, which at the chosen rate is the stop the first
  "if" names). With the state not known and a line of HQPlayer's
  read that is not its "No suitable output rate", the adaptive rule is not
  said as a fact.
- A start that never sounded through a fault (`not_played`,
  `rate_refused`, `rejected`, `no_fetch`, `proxy_error`, `unreachable`) is
  logged as a warning.

### A node follows its LAN address as it moves (2026-12-16)

NET-ADDR-1 (B-473). On 2026-12-15 the master Pi's cable was pulled while its
Wi-Fi held the same network, and the master was off the internet for 86
minutes. Its renewal of 8801, 41 minutes on, asked the router from the
Wi-Fi's address for the cable's. The router, in secure mode, maps a port only
to the address that asks, and refused. The master takes no port but the one
it declares, so the router's lease of the cable's mapping then kept 8801 from
it for 45 minutes more.

- **A mapping names the address toward the router, read at each request**
  (`upnp_service.lan_address`), not miniupnpc's `lanaddr` of discovery
  (which stands in only where the control URL names the router by a host
  name that does not resolve; until 2026-12-21 no name was resolved).
  Where the default route leads to the router, that is the default route's
  interface address.
- **The node hears the default route's source move** (`lan_address.AddressWatch`).
  Linux hears netlink, macOS a routing socket, and Windows
  `NotifyAddrChange`/`NotifyRouteChange`. There is no timer. A burst is
  settled when every message queued has been read, and the routing table is
  read only then.
- **On a move:** the beacon goes out at once and the keeper finds the router
  again. It removes the node's mapping to the old address where the router
  lets it, maps the new address (the declared port alone), re-announces the
  DHT keys and asks the verdict. Where the router keeps the old mapping, the
  declared port is asked for at the instant the router names for that
  lease's end.
- **The lease is 10 minutes, renewed at 7.5** (an hour before), so the wait
  above is bounded at 10 minutes.
- **A router that maps only for good (UPnP 725) gets no mapping**: a
  permanent one would outlive any address the node leaves.
- **The DHT gate opening runs the keys cycle at once.**
- **The ARP step.** The Pi's second outage of that night was the kernel's
  ARP defaults: the cable's link had answered for the Wi-Fi's address, so
  after the cable was pulled the network answered the Wi-Fi's conflict probe
  with the cable's MAC, and NetworkManager dropped the Wi-Fi's address. The
  setup now offers `/etc/sysctl.d/90-sautium-arp.conf` where two links share
  a network.

### The command line never maps for good; one move is told once (2026-12-21)

NET-ADDR-2 (B-474, B-475, B-476), the follow-up to NET-ADDR-1.

- **`portmap map` asks for the node's lease and never for a mapping for
  good** (`--lease` is gone). `--keep` runs the node's own keeper, which
  follows the host's address as it moves. A permanent mapping outlives the
  command, and after a move it leads to whichever device gets the address
  next. Before, the command asked for a permanent mapping by default and
  `--keep` re-asserted it at the address of its start. A bridge-networked
  node's mapping now lives only while `--keep` runs.
- **One move, one telling.** The keeper tells a round only where the node
  stands somewhere new (the default route's source, the address its
  mappings name, the router, each as the round read it). A runtime says its
  keeper as it opens, so a move during the open is never told by both. A
  route back after none is told once, even at the same address, and a round
  with no route tells no move.
- **A control URL's host name is resolved** (AF_INET, once per discovery,
  as miniupnpc does for every request). That revises NET-ADDR-1's "never
  resolved": with no name resolved, an unheard move was renewed at the
  address of before on a router that maps any client.
- **A renewal reads the router's external address again,** and the DHT's
  peers seeing another address was to ask the verdict too. (The node heard
  those peers in the tests alone until 2026-12-25, DHT-SEEN-1. The verdict's
  local tell, which called a mismatch of the two addresses "cgnat", went the
  same day: P2P_NETWORK.md, "What the DHT's peers see".)

### A Play from Listening history goes on with that session (2026-12-20)

HISTORY-RESUME-1 (B-503). A Play or Resume on a Listening history card used to
archive the live queue and open a new session with the old one's origin and
name, so each resume added another card. The owner wants a resume to continue
the same session, and History ordered by the last listening. He weighed
deleting old cards and refused: History is life data, kept in the `.sbk` and
merged between devices.

- **The order is `ended_at`, no new column.** One session is the live queue
  at a time and a listen is only ever of the live queue, so the order of the
  ends is the order of the last listens. `listening_history` cannot give it:
  it has no session column, and one track sits in many sessions. The session
  a Play went on with is reopened (`ended_at` NULL) and is the first card
  while it plays (the walk starts there at `infinity`); a list started now
  still has no card until its archive. The card says nothing of when the
  list was first started: B-503 allowed a small line, and the owner declined
  it (2026-12-20) — listening history is about what was listened to, not
  when.
- **Its archive grows, never shrinks** (`sessions.grown_snapshot`). The slots
  it had stay where they were, a slot left out of the queue (removed, or not
  playable here now) included. Each queue slot takes a kept slot of its
  track. What the queue gained (a radio's batches, a track queued) follows
  them in the queue's order. A queue holding none of its tracks adds nothing.
  The stop moves to where the listen stopped, is cleared when the queue was
  heard out, and stays when nothing sounded (a Play that went no further
  than its start keeps the place to resume from). Placing gains in their
  queue position (a sequence alignment) was tried first and dropped: an
  alignment can place a slot twice, so two merges of one file would not give
  one answer.
- **`live_spans` (delta 124).** A reopened session's `started_at`..`ended_at`
  covers days it was not playing, but the artist kin's sittings leave out
  the listens inside a radio or mix session by that window. So the
  session keeps the spans it was the live queue; NULL is one span (every
  session never gone on with: no backfill, and an explicit-time insert of
  a test, an imported card or an older `.sbk` needs no default). The same
  spans are what the life merge unions.
- **The dedup window stays 30 s for a page's Play.** A Play from History names
  the session it goes on with, so a later Play of the live session from its
  page archives the queue into the session and reopens it. The open span
  just closed and the new one touch, so they stay one span: no card, no
  pause.
- **An imported card's Play opens a session of the node's own**, as before:
  those cards are projections rebuilt with the imported listens.
- **The life merge unions a session both machines went on with**: spans,
  first start, last end, this node's slots and then the other's besides, the
  later listen's stop. Each machine keeps its own slot order. Spans, ends,
  stop and the set of slots come out the same in either order, and a second
  merge changes nothing. A session that is the live queue here waits for a
  merge after its archive: the merge's transaction never holds the row the
  one writer archives next.
- **The kin reads a span with no range built per listen**: a session never
  gone on with is still read by `BETWEEN started_at AND ended_at`, once
  archived, and only one gone on with by `<@ live_spans`.
- **What it costs:** a card's ×N no longer counts History replays (they are
  one session now), and the kin's `sessions` mark moves once on every node
  (it now digests the spans).

### The node's own sound card that goes (2026-12-24)

OUTPUT-GONE-1 (B-600). A card that stopped asking for audio left Now Playing
at "playing", at the same second, for good. The stream was opened with no
finished callback, and nothing watched the count of frames it took.

- **What PortAudio 19.7.0 (the build in sounddevice's wheels) does, read from
  its source.** WASAPI: the stream's thread meets the error, calls the
  finished callback and ends. In shared mode that takes tens of milliseconds.
  In exclusive mode it may wait out its 10 s event timeout, and `abort` waits
  with it. ASIO: a driver that stops calling is not noticed at all, and the
  stream stays "active". Core Audio: the finished callback comes when the
  output unit stops. The unit may then go on by itself, on the system's
  default device (Apple's engineers, 2009; not tried on a Mac of today).
  A stream paused as its card went starts again without an
  error on WASAPI and ends before it asks for audio. An open of a card that
  went is refused as "Insufficient memory".
- **The finished callback is the event, the loop's tick the net under it.**
  PortAudio calls it for our own stops too, so each start and each stop of
  ours is numbered and only the end of the start that plays counts. The net
  counts the time no callback came while the state said playing, 5 s of it,
  one tick at most per turn: a machine that slept adds a quarter of a second.
- **The spot is held as a lost renderer's is**: stopped at the second
  reached, `resume` on the status, the listen kept (`away`), so the Play
  after it goes on with the same listen. It is said before the stream is let
  go, because the abort may wait on the dead card's thread.
- **The same card or none.** PortAudio lists devices once, as it starts, so a
  card that came back is not in that list. A loss or a failed open marks the
  list stale; the next Play reads the hardware anew and finds the card by
  host API and name, wherever it is numbered now. The index is read and
  opened under one lock. With "System default output" the card is the one the
  default was as Play was pressed: a seek or a rate change opens that one, and
  the person's next Play from a stop takes the default of the list as it is
  then: read anew once a card went, else as PortAudio last read it.
- **A stream declared over gives silence until it is let go.** Up to 8 s of
  the track are in the ring, and a unit that went on by itself would play
  them on the other card.
- **A close that fails keeps the stream's object.** Core Audio leaves the unit
  of a dead device as it is when its stop fails; the callbacks sounddevice
  holds for it must outlive it.
- **What no software sees:** a DAC switched off whose USB receiver the bus
  feeds, or one behind S/PDIF. The card is there, its clock runs, the sound
  goes nowhere.

## Known Gotchas

- **A database image's tag moves under the datadirs made from it.**
  `pgvector/pgvector:pg18` went from Debian bookworm (glibc 2.36, pgvector
  0.8.7) to trixie (glibc 2.41, pgvector 1.0.0) on 2026-12-08. A node that
  pulled the tag again — an image pruned, a fresh `up` on another machine —
  ran text indexes built in bookworm's order under trixie's, which PostgreSQL
  only warns of at each connection. Since 2026-12-19 (PG-IMAGE-PIN-1, B-511)
  every compose file names the database's image by its digest, a test holds
  every image to one, a node says such a drift at its start
  (`database.drift`), and leaving bookworm is a named step
  (`docs/RELEASING.md` § The database's image).

- **pgvector prints a negative zero as `-0`, and a JSON reader takes it for
  the integer 0.** A vector's text read with `json.loads` packs `-0` as
  `+0`: another byte than a seal made over `float()`'s `-0.0`. Until
  2026-12-15 (LYRIC-SEALS-1, B-463) the serve path read it so, and every
  lyric set with a component half precision rounds to -0 (about one chunk in
  2,600, some ten sets in 26k vectors) was dropped as "seal invalid" by every
  importer at every sync, while the holder's own `verify_all` held. A stored
  vector's text is read by `record_sig.vector_text_values` alone, wherever
  its bytes are sealed or served. halfvec and vector `=` hold `-0 = +0`, so
  `IS DISTINCT FROM` does not see a sign change of a zero either: the seal
  guards compare `vector_send`/`halfvec_send`, the stored bytes, since
  2026-12-21 (SYNC-SEAL-2, B-466, delta 128).

- **A write of segments with the triggers off leaves the seal counts
  behind.** Since 2026-12-11 (ANALYSED-SET-1, migration 108) the readers
  of "held", "first-hand sealed" and "owed a seal" read `embedding_seals`,
  which statement triggers on `embedding_segments` keep. A hand backfill
  that turns triggers off for speed (`session_replication_role = replica`,
  `DISABLE TRIGGER`) and re-nulls seals itself moves no count: the notary
  never wakes for those bundles, the carry still offers them, and no CHECK
  fires. End such work with `SELECT embedding_seals_recount();` (in
  autocommit) before `sign_audio.run()`.

- **The Docker image took the node's secrets.** `./backend` is the build
  context of both backend Dockerfiles and, bind-mounted, the running
  container's `/app`, and both copied the whole context (`COPY . .`); the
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
  (Corrected 2026-12-05: since 2026-11-30, IMAGE-PREBUILT, the CPU image,
  `backend/Dockerfile.mac`, copies no node code at all; only the CUDA image,
  `backend/Dockerfile`, built where it runs, still has `COPY . .`, and
  `backend/.dockerignore` is what keeps the node's files out of it.)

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
  is a peer exchange the stop ends too. Since 2026-12-09 (NODE-FIXES-4,
  B-293) the stop then waits, with no timeout, for the passes that run a
  model — the background loop, the analysis run — to finish the batch or
  track they are on (`main._join_passes`): a daemon thread still inside
  torch when the interpreter finalizes aborted the process (`terminate
  called without an active exception`, exit 134/139). Where the models run
  on the CPU that is minutes (a Pi's instrument track: 154–230 s), and the
  owner's word is to let it wait and say so: every stop path gives the
  backend one ceiling, 600 s (`desktop/node_stop.py`; the compose files'
  grace, the console's and the host agent's waits on compose, the
  launcher's), and the console, the agent's log and the Web UI's restart
  (where the models run on the CPU: the hardware answer's `stop_wait`)
  say why it waits.
  The loop's wait for the canon's lock while another canon run holds it (a
  scan's, a slice import's whole pass) ends at its stop too
  (`algo_canon(stop=…)`, `canon.wake_waiters`): the stop never waits out a
  run that is not the loop's. Windows' launcher stop is still a terminate,
  which runs no lifespan.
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
  backend start the launcher stops the backend a previous session left,
  reading every process's sockets (`service_manager._stop_left_backends`;
  until 2026-12-23 it stopped whatever held the web port, another person's
  program too). On a Mac every start failed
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
  5 s, until B-155 made the cancel end them): there the kill stays the
  bound. After the backend has ended, the launcher stops what it left
  running — a decode, an agent's call, which held the old wait for the
  whole tree — and waits for each process it kills, the macOS sleep
  hold's caffeinate included. A client that knows a
  stream's end by its own words takes a close before them for a drop: the
  chat's reply ends at its `done`, and a reply a stop cut short goes to
  the reattach (the run gone, the messages say whether it was kept). A
  handler's database error is said as a warning, its connection kept; the
  reconnect's sweep, which makes the connect whole, is made again on a new
  connection — and the listener waits through the selectors module, as
  every wait on HQPlayer does: `select.select` refuses a descriptor past
  1023. Since 2026-12-11 (LISTEN-LOUD-1, B-376) every LISTEN loop — this
  listener and `sync_walk.listen`, the asyncio loops' (the launcher's two,
  a Docker node's walk and slice cycles) — outlives only the database:
  a lost connection (an `OperationalError` or `InterfaceError`) is said
  once as a warning and made again after 1 s, doubling to 30 s; a sweep
  that failed on a connection that held comes again after 1 s as many
  times as the pool keeps idle connections (a restart's stale ones fail
  one sweep each — the main pool's count, 8), then doubling; a handler's
  database error that left the listening connection open — on the
  listener, the pool all in use too — is a warning, the connection kept;
  anything else is a bug, said with its traceback and reported once as a
  `listen.stopped` incident (support diagnostics). A handler's bug drops
  its channel alone — UNLISTENed, the other channels of that loop listen
  on: the launcher's own loop carries chat, support, identity and relay
  for different owners — and the loop's own bug (its connect, its sweep)
  ends the loop. Until then the asyncio loops (the launcher's own and
  `sync_walk.listen_notifications`) said every failure at debug and
  retried it every 5 s: a bug in the launcher's hung a test
  file 45 minutes, and on a launcher would have left its six channels deaf
  with nothing in the log. Since 2026-12-11 (LISTEN-NOTICE-1, B-379) the
  backend process's stops are the owner's to see too, whatever the
  diagnostics switch: More › This machine's Sautium group says what
  stopped, in plain words by the listener's name, with Restart Sautium
  (or, on a launcher, quit and start) and Support beside it, until the
  restart that brings it back — process state (`db_pool.listen_stopped`,
  the Library word `listeners`, told in-process: a NOTIFY would reach no
  listener that stopped), so nothing persists and nothing is cleared.
  Since 2026-12-11 (LISTEN-NOTICE-2, B-390) a launcher's own two loops
  (`launcher-p2p-listen`: chat, support, identity, relay;
  `launcher-sync-listen`: the sync triggers), which stop in the launcher's
  process, are said there too: the launcher NOTIFYs the whole set on
  `sautium_launcher_stopped` (`desktop/backend_serve.LoopsStopped`, one per
  launcher, every word the set as it is when sent, one at a time) and the
  backend holds it beside its own (`db_pool.launcher_stopped`) — no table.
  Each side says its word whenever its own LISTEN is made: the backend's
  `launcher-listen` asks on `sautium_launcher_ask` at each connect, which
  the launcher's loops answer, and each launcher loop tells at its own, so
  whichever connects second is heard by the first. A backend's start is
  told whatever the loops (`service_manager._backend_up`), and the backend
  announces itself only once its LISTEN is in place (the lifespan waits
  on `Listener.wait_listening`). A new P2PManager starts its loops anew:
  the set clears, and its first loop to listen says so. The payload is a
  closed set of loop names, each stop's channels, error class and moment,
  bounded and checked at the backend (`backend_serve.read_stopped`); a
  word that is not one is a warning, dropped. A Docker node has no
  launcher: its loops run in the backend and are recorded there.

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
  health goes through the pool in a thread; held by `tests/test_loop_db.py`
  since 2026-12-25, when some fifty functions still did: NODE-RUNTIME § The
  stack); the pool keeps eight idle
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
  still found by the idle check. Since 2026-12-22 it says what the tab holds
  as it opens, so a reconnect resumes the tab instead of priming it (the
  next entry). (2) A
  transport error says nothing about playback — the music keeps playing on
  the renderer — so player.js holds the last known state for a 10s grace
  before dispatching `disconnected` (mp.update treats that state as
  "nothing playing" and hides the bar; since 2026-12-22 not in the tab that
  is itself the renderer, which keeps its player). A successful reconnect always
  delivers a status message (the stream pushes current status on connect),
  which cancels the pending paint — so the paint fires only when the link
  has genuinely been down the whole window.
- **In the tab that plays, the element is the truth (2026-12-22, B-552).**
  The backend crashed under a playing tab and was back 13 s later. The tab
  played on from what it had buffered, and its Pause went through the node:
  "Playback unavailable" twice, then a 200 told to nobody, and the music went
  on for 26 s. Now the renderer tab's Pause, Play and Seek (the lock screen's
  too) act on its own `<audio>` at the tap and the node hears of them by the
  element's event, one path whether the node is up or not; the page shows the
  element's state, and a tab's events carry a count, so a tick that lands
  after the Pause made after it says nothing. They name the track by its
  identity, never by the slot number alone — an edit renumbers the queue under
  a tab — and the person's own word in the tab by name (`said`): `playing`
  comes after every rebuffering too, and only a person's Play or Pause ends a
  word kept for the tab or a start that waits. The page's `loading` ends with
  the sound, not with the status after it: its button spun over music that had
  begun and took no tap, or read as a Play. A node that restarted knew no
  slot, and the next Play from any page began its queue from the first track:
  the channel's address now says the tab's slot, second and state, and the
  node takes them over (`browser_backend.attach_tab`). A Pause, a Stop, a Seek
  or a volume said while no tab is attached is kept for the tab that comes
  back, as a start is, a newer word voiding it. Another page's Pause was told on
  the channel alone until 2026-12-27: a phone in a pocket, its channel dead and
  the node not knowing, played on, and every page read "playing" again a second
  after the press. A Play, a Pause and a Stop have a number now, larger for a
  later one, after a restart too, and the node owes the word until the tab says
  it has come so far (`took`, in every event and in the channel's address): it
  goes on the channel and in the answer to every event of a tab that has not,
  and the tab passes over a number it has come to. A flag for "a Pause not taken
  yet" was no substitute: a Pause to a tab already paused, which says nothing of
  it, stood over the person's next Play; one brought by the answer came again on
  a slow channel; and a Play had no flag, so it was lost. The person's own press
  in the tab is newer than any of these. A start told on such a channel was
  lost as well — the phone played the track before to its end, and the start was
  primed paused as the channel opened: since 2026-12-27 the answer to any event
  that names an earlier load brings the one that stands, and the channel's
  opening starts it. It comes twice on a channel that lives, in either order, so
  the page passes over a load it has, one older, and one made before a Stop it
  has come to. The 8 s from the node's return
  to the tab's were the stream's own backoff (1, 2, 4, 8 s, each failed
  connect about 2 s more on Windows): the first request the node answers after
  one that did not get through is an event of its own (`sautium:reached`,
  auth.js) and ends every stream's wait — once per outage, for two streams the
  node turns away would otherwise end each other's without a pause.
- **A start that waits and what sounds are two facts (2026-12-22, B-552).** On
  the browser output a tap on a slot whose stream had not landed said
  `loading` for a second: the tab's next `timeupdate`, of the track that still
  sounded, moved the node back to it, and the landing started nothing — a new
  streamed album over music likewise, the old slot number naming a track of the
  new queue. Now the node's slot is the start's, and what the tab sounds
  meanwhile is said beside it (`PlaybackStatus.sounding`): the page shows the
  start, the listen, its scrobble and the demo ledger follow the track that is
  heard. The tab's list is held back while the start waits (`waits`, the
  start's id: a Pause made in the tab with the link down drops that very start,
  never one tapped elsewhere since), as a DLNA renderer's armed next is; a phone whose channel is dead may go on by its own
  list before it hears so — that track is counted and the start stays next, for
  a phone silenced in a pocket closes its network and may never hear the start.
  A Pause, or a last slot whose stream fails, ends the wait on the track that
  sounds, or on nothing: the spinner no longer stays, and the reason is the
  stream's. That is a wait over something that sounds; over silence the wait is
  the tab's own (the next entry).
- **Over silence, the tab waits for the stream itself (2026-12-22, B-557).** A
  track that ended by itself before the next slot's stream had landed ended the
  album on the browser output: the node answered with a load that had no
  address, the element errored — and where a later slot was there already, the
  tab's list left the late one out and it was walked past. A start waiting at
  the node could not have helped a phone in a pocket: its landing is told on the
  channel, which is dead there. So a slot whose stream is still to come has an
  address too, `/api/player/media/queued/{track}`, signed as every media URL:
  the tab's list and the node's answers carry it (`coming`), the element opens
  it as any other, and the node holds that request — on no thread, by the lane's
  word (`BrowserBackend.stream_of`) — until the stream lands, then sends it on
  to the bytes. The slot is `loading` until the element plays, so nothing is
  counted meanwhile; a Pause in the tab is the element's own, and another page's
  holds the request, as its Stop, a start elsewhere or another tab ends it, for
  a dead channel tells the tab none of them; one whose request came to
  nothing (a stream that failed, a browser that gave the request up) says
  `failed`, and the answer starts the slot again or the next that opens. A start
  over silence goes the same way, and one that waits over a track that sounds
  goes to the tab in the answer to that track's end. Measured in Chrome: a page
  frozen while it waits loses the element's request with no event at all, so the
  page's return (`sautium:wake`, and the document's own `resume`) asks again. A
  load told on a channel that had died unnoticed is told again in the answer to
  the end, or the advance, of the epoch before; the tab knows one it has by its
  epoch. DLNA and HQPlayer waited rightly there (a park, the horizon); the
  built-in player walked past such a slot at a natural end, and now waits.
- **A stream's token is one process's own (2026-12-22, B-557).** After a restart
  under a streamed album any edit of the queue started the playing track over:
  the node looked for it by the tab's name for it, which held the token of the
  process before. The slot is now found by its item, a stream's name says its
  track beside its token, an edit tells the tab where the track it holds stands
  (`at`), and the tab gets this node's list as its channel opens: its own was of
  addresses that open nothing here, and the album ended at the next track. What
  it had fetched ahead goes on under the new names, with no wait.
- **A tab that comes back takes no output (2026-12-22, B-557).** The newest
  channel won, so a paused tab in its reconnect's backoff — a restart of the
  node, up to 30 s — took the output back from the page whose Play had begun the
  music meanwhile, and stopped it; a reload of an old tab did too. A person's
  pick alone claims it now (a tap on This device, a Play where no tab held it;
  `claims`, said with the channel's first try and no other); a tab that returns
  to an output given to another since is released, whether that one's channel is
  up or down (a phone in a pocket plays with none). After a restart nobody was
  given it: of the tabs that return, one that sounds goes before one that does
  not. It says its element's volume as well:
  a node just restarted said 100 whatever the tab played at, and one step down
  from there was a jump up; a page loaded again is told the node's.
- **The listen under a DLNA wait (2026-12-22, B-557).** A tap on a slot whose
  stream is on its way closed the old track's listen at the tap, though the
  renderer played it on until the stream landed. The status names it meanwhile
  (`sounding`, as the browser's), by the clock and the renderer's own word — its
  pause, its end, the RelTime read as the stream lands — and the listen ends
  where the track was heard to.
- **A start is asked for a track, not for a slot's number (2026-12-26, B-635).**
  A start waits its turn: on DLNA for the load before it, on the built-in
  player for a file being opened — seconds — and the queue is edited meanwhile.
  By the number it had, a tap played the track that had moved there, a landed
  stream was taken for another slot's, and a slot held for Play lay past the
  queue's end, where Play did nothing. The word names the track, and its slot
  is read as its turn comes; a tapped track gone by then starts nothing, a held
  one leaves what took its place, from its top. A Play, and on DLNA a landed
  stream the queue had gone on to, may come before the edit's word: each looks at
  the queue itself (2026-12-27).
- **The track that plays stays in the queue (2026-12-27, QUEUE-NOW-1).** The
  queue's page drew no × on it, and the server took it all the same: from a list
  drawn a moment before, or another browser's. HQPlayer and DLNA then played it
  to its end at no slot; the browser and the built-in player skipped at once, and
  after the queue's last track began the one before it from the top. The owner's
  rule, for every output: it is not removed; who does not want it presses Next.
  The manager judges it — the slot, never the track — by the item the status
  names, playing, paused or being opened, or by the start on its way; HQPlayer is
  read once more in the removal's own sequence. A stopped slot goes, and Play
  starts what took its place.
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
  Runner"), trading a wrong namesake for an outright wrong artist. (The photos'
  own search, until 2026-12-22.)
- **A comparison key of a-z0-9 alone makes every non-Latin name the empty
  string** (2026-12-21, B-543). The photo search's namesake check folded
  巫娜 and 陈悦 both to "" — two namesakes of one name, and 陈悦, with more
  followers, wore her row's photo. A key that compares names across
  catalogs keeps the letters and digits of every script
  (`streaming.base.norm_key`, the one such key; a name word by word, as
  "R.E.M." is not "Rem"), and a name it leaves empty ("!!!") compares by
  its own text, never as "". The genre and tag `name_key` columns,
  `hqp_library.label` and `gear_registry._name_keys` took a key of every
  script on 2026-12-22 (KEY-SCRIPT-2, `compare_key.py`), and so did the album
  match key (`discography.release_match_key`, below). The transliterating keys
  (`transliterate`, `ai_canon`) read the name into Latin first, on purpose.
- **A comparison key is one fold in two engines, over explicit code points**
  (2026-12-22, KEY-SCRIPT-2, B-546). Python and PostgreSQL each know letters
  by their own Unicode version (14 and 16 at the time), and PostgreSQL's
  `[[:alnum:]]` follows the database's character type besides: on a
  launcher's database it knows no letter outside ASCII. So `compare_key.py`
  writes the classes out, and its `sql()` is the text the migrations hold;
  138 code points whose folding is younger than Unicode 14 are read as a
  space on both sides. The test asks every code point of both engines on both
  kinds of database. Accents go from Latin and Greek letters alone: й, ї and ガ
  decompose too, and are letters, not и, і and カ with an ornament.
- **A name a tag gives is compared as it is spelt first, then with accents
  and punctuation aside: the whole, then the parts** (2026-12-23,
  NAME-SPELL-1, B-540). The reading of a whole name folded
  ("Sinéad O'Connor" found MB's "O’Connor"); the cut of a compound compared by
  `lower()`, so "U2 & Sinéad O'Connor" was an artist of its own. The fold
  alone is wrong too: a part's MBID is written where ONE artist bears it, and
  "Ascent" folds onto "Âscent" as well — the fold is asked only where nothing
  is spelt so. A node fed by slices holds a nomination to a premise and is
  woken by the slice's name, so all three change together, or one compound is
  cut on a dump node and whole on a slice node. And a wider comparison finds
  parts in a whole it did not before: "Lil' Jon & The East Side Boyz" is MB's
  band by an alias, and would have become "Lil Jon": an alias of an artist who
  is none of the parts names the whole (`match.respelt_whole`), one of a
  part's artist is a credit's redirect.
- **An album title is compared by letters of every script, and a title that
  names no album is nobody's** (2026-12-22, KEY-SCRIPT-2, B-547; the owner's
  yes the same day). `release_match_key` is `compare_key` over the title with
  its edition, its disc and its article off; it is "" only for a title that is
  nothing but those ("CD 1"), and a reader that joins by it takes "" for no
  match. "Диск 1" is read as "Disc 1". While it kept a-z0-9 alone, an artist's
  Cyrillic albums were one key: folders side by side joined as discs of one
  album, two albums of a folder were one copy, an album MusicBrainz does not
  know took another's release group and name, and a missing album counted as
  owned. The canon's word tests against MusicBrainz use `base_title` folded
  their own way (`canon.content._norm`, transliterating), never this key. No
  title of ASCII letters and digits changed its key (a test holds it), so a
  Latin library moves nothing.
- **A step that takes apart what a rule joined freezes the old rule**
  (2026-12-22, `album_titles_v1`, `canon/album_titles.py`). Its evidence is
  the pair: joined by the key of before AND apart by today's. What only today's
  key says is left alone, for it may be another rule's word or the owner's
  tags; so it never joins two cards ("Голоси (Диск 1)" and "(Диск 2)" stay two
  until read anew). The rating follows the album's id, which stays with the
  group it is minted from, else the group its MusicBrainz recordings are in,
  else the largest. A pile the folder rule would fold keeps a card two of
  its files name, and leaves one that a single song named. Where the old rule had numbered a folder's files anew no
  row holds their own numbers any more: the step marks them for the next walk
  instead of guessing.
- **An album's title is an input of its id, so it may not depend on which of
  its files came first** (2026-12-25, DISC-NAME-1, B-648). Two folders tagged
  "Harbour (CD1)" and "Harbour (CD2)" joined into one album, which was called,
  and keyed, by whichever disc the tag readers' thread pool handed over first.
  The title is derived from all the album's files now, by whatever changes
  them and in its transaction (`scanner.name_by_discs`), as the filetag genres
  and the credits are. A set named "Harbour" beside a plain "Harbour" of the
  same artist is one card of two copies, as two folders of one tag are. Such a
  rename frees the first disc's id, and the same import may mint it again for
  another folder: the import drops every row it had read once it renamed.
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
- **Bulk COPY into indexed tables is the slow path.** The MB dump loader
  copies each table without its indexes + PK/UNIQUE constraints and builds
  them after (sorted build ≫ per-row maintenance; the trigram GINs are
  the worst offenders). Since 2026-12-25 it copies into a table made in the
  same transaction, so `wal_level=minimal` (set in docker-compose + launcher
  db_init) skips WAL for the bulk write — and, `WITH (FREEZE)`, for what
  followed it: the first index build marked every page of a table as read, and
  under PG18's page checksums each marked page went into the log whole, the
  tables' 16 GB once more — and gives it the old one's place in a
  short transaction after: a failed COPY leaves the old table with its
  indexes, and a reader waits for the change of place alone: the TRUNCATE it did before held a person's Play
  for the whole COPY (B-626). A key is built on the new table before it takes
  the place, so a table is changed once and never stands without its key; the
  change of place waits for a backup under way (B-645, `docs/design/BACKUP.md`). A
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
- **Claude Code's npm `bin/claude.exe` is a placeholder until a script runs**
  (2026-12-15, AGENT-CLI-1, B-462). The package ships 500 bytes of shell
  text with no `#!` there; its postinstall puts the platform package's
  program in its place. A person's `ignore-scripts=true`, `omit=optional`,
  an x64 Node under Rosetta on Apple silicon (npm lays darwin-x64, the
  postinstall wants darwin-arm64) or a platform package that did not come
  all leave the placeholder with `npm ci` exiting 0, and exec refuses it:
  `[Errno 8] Exec format error` on the Mac launcher, read as "no evidence
  against the sign-in" until then. The launcher names the platform, runs no
  vendor script, and runs `@anthropic-ai/claude-code-<os>-<cpu>/claude`
  (`agent_login.native_binary`) after its `--version` answered. Codex has
  no script; its program is the platform package's `vendor/<triple>/bin/codex`.
- **Python's cyclic collector and Tk share no process unless one thread runs
  both** (2026-12-27, seen on a Mac). The collector works on whichever
  thread allocates next; a closed window's variable, image or font calls Tcl
  as it goes, and Tcl called from another thread waits for the Tk thread. A
  worker inside an `import` holds the interpreter's import lock for that
  moment, the Tk thread imports, and neither goes on: "All services
  running", no codes, a window that never answers. The launcher's process
  has the automatic collector off, and the window's timer collects
  (`LauncherApp._collect_garbage`).

## References

- `CLAUDE.md` — the rules and the pointers; `docs/README.md` — every document
- `P2P_NETWORK.md` — P2P design decisions and architecture
- `git log` — what was done, when, by whom
