# Discovery — Modular Search Engine (v2)

> **Status:** BUILT — `backend/discovery_engine.py` is the engine described
> here (tools, sources, bridges, corpus-aware composition; vector floors/ceils
> calibrated from live score distributions 2026-07-02). Phases 0–2 and 4–6 are
> in; what remains is listed in §Phasing — what landed. This file stays the
> rationale: why the design is shaped this way.
> **Supersedes:** the v1 brief (2026-04-28). v1 assumed two axes
> (target × dimensions), owned-only results, track-grain genre, and no
> cross-script search. All four assumptions are wrong now — see below.
> **Scope:** this engine **replaces the entire search layer** — the five
> `discovery.py` endpoints, the `search.py` functions, **and** the MCP search
> tools (`mcp/assistant_server.py`: `search_semantic/similar/artists/albums/`
> `tracks/genres/lyrics`, `play_similar`). One search core; Discovery UI and
> the AI agents are both clients of it.

## Why a rewrite

The search layer is **three parallel implementations of the same filters**:
`discovery.py::_filter_clauses`, `search.py::_apply_filters`, and the MCP
tools' own SQL — already diverging (`instruments ?|` vs `?`, different key
sets). Adding one dimension means touching all three. This is the forbidden
"two parallel patch sites" anti-pattern, tripled.

Beyond duplication, four structural problems:

1. **Result-entity mismatch.** `Vocal+Female` (two artist-level filters)
   returns hundreds of *tracks*; the user wants the *female vocal artists*.
   Target entity must be selectable, with lower-level filters promoted via
   `EXISTS`/aggregation.
2. **Owned-only is obsolete.** Sautium is not bounded by the physical library
   (phantoms from similar-artists discovery + streamable tracks). Today: 37 000
   owned tracks vs **2.96 M phantom**; the network will only grow this.
3. **No cross-script search.** Canonicalization renames artists to their native
   script (Cyrillic, CJK). There is no way to find `Высоцкий` from a Latin
   keyboard. No romanized form exists anywhere in the DB today.
4. **Must scale.** 3 M rows now, plausibly 100 M as the P2P network grows. The
   engine must lean on indexes + query-time narrowing, not Python post-filtering.

## Core principle — the engine is a structured API, not a parser

The engine accepts **already-structured** parameters:
`(target_entity, relevance_sources + seeds, filters, corpus)`. It does **not**
parse natural language. Intent decomposition — turning *"romantic saxophone
with female vocals"* into `semantic_text="romantic saxophone"` +
`filter(instrument=saxophone, gender=female, vocalist=vocal)` — is done by the
**AI-chat**, which is just another client. The two first-class clients:

- **Discovery UI** — chips/inputs fill the structured params directly; an
  optional free-text box feeds the semantic source.
- **AI agents (MCP)** — the LLM decomposes the user's phrase and calls the
  engine with structured params.

A composite query is natively `hard filters ⊕ optional semantic text`. The same
contract serves chip-mode (precise) and phrase-mode (via chat) — the only
difference is who filled the fields.

## The four axes

The v1 brief had two axes. Reality has four, and their **independence** is the
architecture.

### Axis 1 — Entity target

`artist` · `album` · `track` *(+ future: `stream-hit`)*. Each declares in an
**entity registry**: primary key, name field, default ordering, base SELECT/FROM
joined to its dependencies, and how it surfaces a representative cover /
`media_file_id` for tile rendering.

### Axis 2 — Relevance source (where the score comes from)

A **relevance-source registry**. Each source produces a query vector or a
fuzzy score and has a **coverage** (which rows it can possibly match).
Crucially, coverage is a **row property** (is this row enriched?), **not** an
ownership property — see Axis 4.

| Source | Mechanism | Grain | Today's coverage |
|---|---|---|---|
| `name-latin-fuzzy` | trigram + levenshtein on `name_latin` | artist/album/track | all rows (once backfilled) |
| `clap-text` | CLAP text→audio cosine (HNSW) | track | rows with a CLAP vector |
| `clap-seed` | CLAP **track-vector**→audio cosine | track | rows with a CLAP vector |
| `lyrics-vector` | BGE-M3 lyrics cosine, MAX over chunks | track | rows with lyrics embeddings |
| `bio-vector` | BGE-M3 artist-bio cosine | artist | artists with bio embeddings |
| `genre-desc-vector` | BGE-M3 genre-description cosine | genre | genres with desc embeddings |
| `composed-text-vector` | BGE-M3 over composed track metadata | track | **built, currently unread — see below** |
| `browse` | no relevance, default ordering | any | all rows |

`clap-text` and `clap-seed` are **the same vector-KNN path** with a different
*origin* of the query vector (encode-text vs read-the-playing-track's-vector).
They must be unified, not two functions. `clap-seed` is the "context overlay"
feature: take the playing track's CLAP vector, apply dimension constraints
(`key`, `genre`, …) → *"more like this, but in a minor key / in genre X"*.

### Axis 3 — Dimensions (hard filters)

A **dimension registry**. Each declares: entity level, SQL clause template
(named params), kind (`exact`/`range`/`set`/`aggregable`), required joins
(lazy), and a promotion strategy (how it filters when the target is a higher
level — typically `EXISTS`).

| Dimension | Level | Notes |
|---|---|---|
| `vocalist` | artist | `artists.is_vocalist`. **The only reliable vocal signal** — the zero-shot vocal class read "instrumental" for 35 848 of 37 515 tracks while it was stored; since 2026-11-10 no class is stored, and since 2026-11-11 none is derived either: on a library of ~41 000 tracks the derived vocal score (`zero_shot_scores`) does not separate singing artists' tracks from instrumental ones (AUC 0.67, medians 0.038 against 0.014), so it stays a number. |
| `gender` | artist | `artists.gender`: a person's gender, a group's singers' voice (since 2026-12-10; the chip reads "Voice") — `apply_mb_artist_facts`, DATABASE_ARCHITECTURE |
| `bpm_min/max` | track | `audio_features.bpm` (99.8% populated) |
| `key`, `mode` | track | 100% populated |
| `energy` | track | `energy_db` buckets low/mid/high (100%) |
| `danceable` | track | `zero_shot_scores`, the `danceable` label at `zero_shot.DANCEABLE_MIN` (0.48 since 2026-11-11: the threshold at which the gate passes the share of a ~41 000-track library the stored value passed, 0.79) — derived from the track's segments since 2026-11-10, so present wherever segments are |
| `moods` | track | `zero_shot_scores` (derived from the track's segments since 2026-11-10; a mood is present at its own threshold, `zero_shot.MOOD_MIN[key]`, 0.048..0.089, set 2026-11-11 so that each gate keeps the share of a ~41 000-track library the stored value passed), fixed 8-label set ("happy and upbeat", "sad and melancholic", "energetic and intense", "calm and relaxing", "dark and ominous", "romantic and dreamy", "aggressive and angry", "mysterious and atmospheric"). A tool in the engine registry; not exposed by the endpoint or the UI. |
| `instruments` | track | `track_instruments.instruments` JSONB `?|` (the instruments record, apart from the features since 2026-11-10). **Sparse by catalog nature** (54% empty — ambient). Valid filter where present; pair with `clap` for recall. |
| `genre` | **album** | **album-grain now** via `album_genres` (track_genres dropped). `EXISTS (album_genres ⋈ genres)`. Present on phantoms too (mb source). |
| `year` | album | `albums.release_year` (`sql_queries.YEAR_GATE`, the CLI's `--year-from/--year-to` too; bound in the endpoint and the UI since 2026-11-17) |
| `quality` | track | the best copy in `owned_files` (`is_lossless` + `sample_rate` + `bit_depth`, `sql_queries.rip_quality`): lossy / lossless-or-better / hi-res, `sql_queries.QUALITY_GATE`, since 2026-11-17. A phantom has no tier (below) |

### Axis 4 — Corpus layer

`owned` · `phantom` · `streamable`. **Orthogonal** to the other three.

- **Ownership is derived, never a flag**: owned ⟺ `EXISTS owned_files` — the
  view over `media_files` (a file on this node's disk) and `hqp_library_files`
  (a copy held in an HQPlayer's own library, since 2026-09-27). Phantom
  track ⟺ no `owned_files` (hangs off `album_tracks`). Phantom album ⟺ no
  `album_variants` (carries `cover_url`, `musicbrainz_id`).
- **Signal presence is a row property, not a corpus property.** A phantom row
  *can* have a CLAP vector / lyrics / features — it gets them via streaming
  auto-enrichment (incl. lyrics) and, since the 2026-08 network run, P2P sync
  and carry. The engine JOINs on
  vector/feature **presence**, never on ownership. Today's signals happen to be
  mostly on owned rows (+~515 preview-analyzed phantoms on 2026-07-01); that is a data
  snapshot, not a design boundary.
- **Corpus is an explicit search control** (`owned`/`phantom`/`all`), not an
  engine decision. **Default `all`**; fall back to `owned` only if testing shows
  weak performance at scale.
- **A vector source filters by corpus and gates inside its KNN** (since
  2026-12-13, OWNED-KNN-1): the index walks on past the rows they refuse,
  where it once kept the owned share of the nearest N and lost the owned
  matches behind a network's nearer vectors (PROGRESS § "Embeddings &
  search").
- Every result carries an `owned`/`phantom` attribute; the UI dims phantoms
  (already semi-transparent). Output is **mixed and ranked by relevance**, not
  split into separate blocks — the user wants the best results; the limit +
  ranking handle volume.
- **Flood** (e.g. `key=C minor` → hundreds of equal-relevance rows) is an
  *under-constrained-query* problem, not a corpus one — restricting to owned
  doesn't fix it (owned alone still floods). The fix is letting the user narrow
  (add genre, …). The engine must provide a **stable secondary tiebreak**
  so order is sane before narrowing (as built: owned first, then the target's
  own order — § "Combination").
- **What he owns and is NAMED by what was typed goes first** (since
  2026-12-25, SEARCH-WORDS-1): under `all`, a names search puts it before
  anything he does not own, an exact name included (§ "Combination").

## Cross-script search (transliteration)

Canonicalization renames artists to native script; there is **no romanized form
anywhere in the DB** today. We generate it.

- **New field `name_latin`** on `artists` (and a Latin search form on
  `albums.title` / `tracks.title` — transliterate **all** entities; phantom
  growth is gradual, same as artists) + a **GIN trigram index** on it.
- **Bidirectional phonetic bridge via symmetric normalization** — the *identical*
  `latinize()` function is applied at **write time** (into `name_latin`) and at
  **query time** (to the query string); matching is plain `pg_trgm` +
  `levenshtein` over `name_latin`. This is the Lucene/Elasticsearch/Solr
  textbook recipe.
  - `мадонна` → `madonna` (0 edits to "Madonna").
  - query `Vysotskiy` ↔ stored `vysotskiy` (from `Высоцкий`) — exact / 1-edit.
- **Stack** (all permissive — the installers carry the dependencies, so GPL is
  disqualifying): **`anyascii`** (ISC) as the universal symmetric folder
  (BGN-phonetic Cyrillic + perfect accented-Latin fold), with script-dispatched
  CJK overrides **`pypinyin`** (MIT, Chinese) / **`cutlet`** (MIT, Japanese
  Hepburn) / **`koroman`** (MIT, Korean RR). CJK is **first-class** — the
  open-source audience may be majority-Asian. Reject `Unidecode`/`pykakasi`/
  `transliterate` (GPL) and `PyICU` (heavy native build, ISO-9 default,
  kanji-as-Chinese). No in-DB transliteration (`icu_ext` exists but is VOLATILE,
  ISO-9, and mis-handles kanji).
- **Romanization standard = BGN/PCGN English-phonetic** (`я→ya`, `х→kh`,
  `щ→shch`, `-ий→-y`). Reject ISO-9/GOST (diacritics break trigram tokenization;
  4-5 edits, beyond the `levenshtein≤2` gate). Fuzzy absorbs intra-family
  variance (`ya↔ia`, `y↔i`, `shch↔sch` — 1 edit each).
- **One canonical `name_latin`** for Cyrillic/accented-Latin (fuzzy collapses
  the ≤2-edit variance). **Multiple forms** only for **CJK**, where variants are
  *different words* (中田 = Nakata **or** Nakada) that fuzzy cannot bridge —
  a one-to-many alias table fuzzy-matched alongside `name_latin`.
- `name_latin` is **the base search channel for all scripts** (one code path);
  the original `name` contributes a precision bonus on native-script exact
  match. (Open: the original-`name` trigram may become redundant.)

### Domain split — the engine READS the field; scan/canon FILLS it

The engine never transliterates; it only queries `name_latin`. Population is a
**separate domain**:

- **Algorithmic transliteration** (the stack above) is the **base layer** — it
  works with **zero external dependencies**, so search functions without
  MusicBrainz. This is mandatory.
- **Canonicalization** is the **enrichment layer**. MusicBrainz's human-curated
  locale-tagged Latin aliases are the ideal precision source for hard CJK names
  — but MB is optional (the dump isn't loaded on every node), so it enriches
  `name_latin` **only when present, never as a dependency**. Canonicalization
  will keep evolving (future: P2P canonicalization for nodes that don't want to
  download MB).

Refactoring scan/canon to populate `name_latin` is done **as part of this engine
work** (the implementer understands the requirement best), but it stays
architecturally in the scan/canon domain, not the engine.

## Tools, sources, and score composition

The engine is driven by **search tools** — one per UI control (text search,
Vocalist, Gender, Energy, Instruments, …). Each tool declares its **sources**
and its **targets** (entities its results can resolve to). Active tools union
their targets; for each target the engine JOINs every active source in and
builds one query. `Tool = { sources: [Source], targets: [entity...] }`.

A **source** carries a score contract — this is how heterogeneous signals mix:

    Source = {
      score_sql,      # SQL expr → raw score in [0,1]  (e.g. similarity(a.name_latin, :q))
      floor, ceil,    # normalization bounds (below)
      weight,         # importance in the cross-tool sum
      is_gate,        # binary filter: 0/1, pure WHERE, contributes no rank
      level, needs_join, bridge_hint,
    }

**Normalization — calibrated per-source min-max, NOT rank fusion.** A raw `0.5`
means different things per source (CLAP text→audio rarely exceeds 0.4; BGE
text-text easily hits 0.7), so raw scores aren't comparable. Each source declares
two empirical bounds and maps to a shared scale:

    norm = clamp( (raw − floor) / (ceil − floor), 0, 1 )

`floor` = the relevance threshold (already de-facto our per-search
`min_similarity`); `ceil` = the typical "strong match" (≈90th percentile of good
matches). After norm, `0.5` means the same everywhere. This keeps **magnitude**
(an exact name match → `norm 1.0` dominates) and is stable across queries (bounds
are empirical, not per-query min-max). RRF (rank fusion) was rejected: it discards
magnitude and exists for black-box systems whose scales you can't see — we own our
sources, so calibrating is strictly better.

**Combination (two levels):**

    norm_i   = clamp((raw_i − floor_i)/(ceil_i − floor_i), 0, 1)
    tool_rel = GREATEST(norm over the tool's relevance sources)   # OR within a tool
    final    = Σ_tools  weight_t × tool_rel_t                      # sum across tools
       WHERE  Π(gates)=1  AND  each relevance raw ≥ its floor
       ORDER BY mine DESC, final DESC, final_uncapped DESC, is_owned DESC, <tail>, id
       -- mine: a names search under corpus=all, the row owned and its own name
       --   or title holding every word typed, or beginning with it (Source.whole)
       -- <tail>: the atom (a track for names, sound, lyrics and the seed; an
       --   artist for bio) by its name; a level above it by its matched
       --   children's count, then its own order: an artist by its tracks, a
       --   genre by its albums, an album newest first, then title

`mine` is a key and no score (`discovery_engine._mine`, since 2026-12-25): the
dominance cut divides by the best score of all, wherever its row stands, and a
container's lift from its tracks' titles never sets it. Each retrieve branch cuts
its top K in the same order. On a level above the atom a tool that reads both the
row's name and its tracks' titles takes the better of the two, never their sum.

The ceiling makes ties: every match past it is 1.0 (the bio source's [0.47, 0.57]
held 145 artists at 1.0 for "singer" on a library's copy of 2026-11-30, B-269).
Since 2026-12-06 (DISCOVERY-RANK-1) a tie of `final` is ordered by
`final_uncapped` — the same sum with each norm left uncapped,
`GREATEST(0, (raw − floor)/(ceil − floor))` — so the calibration never decides
who is first; `final` alone still combines the sources and draws the dominance
cut. It is computed only where a relevance source's `ceil` is below 1.0: a query
of lexical sources alone orders its ties as before, owned first, then the tail.

Everything is SQL-expressible (`clamp` = LEAST/GREATEST), so scoring, filtering,
and ordering stay in the query — no pulling rows into Python to sort. **Calibrating
`floor`/`ceil` is a separate, iterable layer (Phase 2): constants in the source
registry, tuned from the real score distribution — not an architecture change.**

## Bridges — how a source reaches a target

A source lives on some table; the target is another entity. The engine connects
them through **bridge joins** from a **static, corpus-aware edge registry** — NOT
an auto-path over the FK graph. Why static: `track↔album` has TWO edges —
`album_tracks` (phantom; 1 hop) and `owned_files→album_variants` (owned; 2 hops).
An FK-graph BFS picks the shorter `album_tracks` and silently loses **87% of owned
tracks** (only 4 972 / 37 000 owned appear in `album_tracks`). Topology ≠ semantics:
the FK graph doesn't know `owned_files` is owned-only and `album_tracks` is
phantom-only. So edges are declared explicitly with corpus semantics; path
composition (shortest, dedup of shared tables) runs BFS over the declared edges.
`corpus` therefore **selects a bridge** (owned→owned_files, phantom→album_tracks,
all→both), not just a WHERE filter. Any path through `owned_files` is owned-only,
so a file-level tool (quality) is physically inapplicable to phantoms. It came back
on 2026-11-17 as a track-level gate over the track's own copies, not a
two-source tool: a stream's tier is the serving provider's, decided at play time
(the demo channel, a lossless provider), and the database holds
none per track, so a phantom passes no quality gate.

**`corpus='all'` branches only at the `owned_files` boundary, not the whole query.**
The owned/phantom split is LOCAL — only `track↔album` differs; `artist↔track`,
`artist↔album`, `album↔genre` are corpus-agnostic. So compose a **shared CTE head**
(the corpus-agnostic prefix — e.g. the matching album/artist ids) and **two thin
tails** off it (owned via `owned_files`, phantom via `album_tracks`), UNION'd — the
head computes once. UNION vs LEFT-JOIN-both for the tails is decided by `EXPLAIN`,
not theory. A deferred option: extend `album_tracks` to owned rows too, making
`track↔album` a single corpus-agnostic 1-hop and removing the split — at the cost of
duplicating the owned link (`owned_files` keeps the physical edition). Not needed if
the CTE-head/tails path performs.

## `composed-text-vector` decision (revive vs delete) — still open

`text_embeddings` (36 955 rows on 2026-07-01, ~all owned tracks; BGE-M3 over
`title+artist+album+year+lossless+genres+top-10 artist tags`) is **built and
HNSW-indexed but read by nothing** — only its builder references it. It is the
**only per-track vector combining genres+tags+year**, so it can match *"German
synth-pop, 80s"* where CLAP (sound), bio (artist-level) and genre-desc
(genre-level) cannot. **Lean: revive it as a relevance source**, but review its
composition (`lossless` is semantic noise). **Resolve when finalizing the
relevance-source set** — delete only if bio + genre-desc prove to cover it.

## Phasing — what landed

| Phase | Scope | State |
|---|---|---|
| **0** | **Transliteration + `name_latin`** — field + GIN trgm index, `latinize()` dispatch, backfill (`backend/backfill_name_latin.py`), wired into scan/canon population. | ✅ shipped (also `title_latin` on albums/tracks) |
| **1** | **Engine skeleton + registries** — tool registry, source registry with the score contract, bridge registry, query builder. | ✅ shipped |
| **2** | **Unify vector sources** — `clap-text` + `clap-seed` (one path), `lyrics`, `bio`; absorb `_similar_by_track_embedding`. | ✅ shipped; the floors/ceils are calibrated constants now |
| **3** | **Entity targets `artist`/`album`** — cross-level promotion (EXISTS / aggregation). | ✅ targets shipped. **Open:** album/track title aliases (CJK multi-form + human file tags) — copy the `artist_name_aliases` pattern to `album_title_aliases` / `track_title_aliases` (separate FK-CASCADE tables, **not** a polymorphic `name_aliases` — poly loses the FK and canon rewrites album/track UUIDs — and **not** a `text[]` column — `gin_trgm_ops` needs a normalized/unnested table) |
| **4** | **Corpus layers** — owned/phantom/all as a bridge choice, mixed ranking, owned attribute, stable tiebreak. | ✅ shipped (`corpus` defaults to `all` on the endpoint, `owned` on the assistant's catalog tools; since 2026-12-13 a place whose switch in Beyond your library is off — `place=discovery\|assistant` — gets `owned` whatever it asks) |
| **5** | **Absorb all clients** — `discovery.py` and the MCP search tools on the engine. | ✅ for Discovery and the assistant's search tools. **Open:** `search.py` still carries `_apply_filters` for the CLI's search-text, search-similar and search-features |
| **6** | **UI** — genre and instrument dimensions, composite chip+text. | ✅ shipped; the year range and the quality tier are bound in the endpoint and the UI since 2026-11-17. **Open:** no corpus control in the UI (the endpoint defaults to `all`, and to `owned` while the asking place's switch in Beyond your library is off — `place=discovery|assistant`, since 2026-12-13); the `moods` tool is registered in the engine and reachable from neither the endpoint nor the UI |

Also open: the `composed-text-vector` decision above — `text_embeddings` is
still built and still read by nothing.

## Out of scope (first iteration)

- Pagination beyond `limit`.
- Real-time index (DB is fast enough at current scale; revisit near 100 M).
- Saved searches / smart playlists.

## Constraints

- **Push computation into SQL** — filtering, ranking, scoring, top-N, text
  normalization all in-query. Transliteration is the one write-time exception
  (it's normalization, not matching; matching stays in SQL).
- **No third filter implementation** — the dimension registry is the single
  source of truth; `_filter_clauses` and `_apply_filters` both die.
- **Don't migrate the JSONB** (`instruments`) — `?|` already works. The moods
  left it on 2026-11-10: they are derived rows now (`zero_shot_scores`), not
  stored analysis.
- Browse mode (no relevance source) must stay useful — default ordering per
  entity lives in the entity registry.

## Reference — current-state files

- `backend/discovery_engine.py` — the engine (registries, composition, bridges).
- `backend/routers/discovery.py` — the endpoints, now thin over the engine;
  `_filter_clauses` is gone.
- `backend/search.py` — `search_similar_tracks` / `search_by_text` /
  `search_by_features` and `_apply_filters`: the remaining pre-engine filter
  site, reached from `cli.py` only (the engine borrows its vector helpers).
  A clause on the file (`--lossless`/`--lossy`) sits inside the LATERAL that
  picks a track's file, within the HNSW walk (since 2026-12-13,
  CLI-FILTERS-1, B-423).
- `mcp/assistant_server.py` — the `search_*` tools, which call the engine
  through `/api/discovery/search` and carry `corpus`; `play_similar` goes to
  the two-tier track scorer (`backend/track_similarity.py`) instead.
- `backend/static/app-shell.js` — the Discovery filter UI.
- `backend/text_embeddings.py` — builder for the still-unread
  `composed-text-vector`.
