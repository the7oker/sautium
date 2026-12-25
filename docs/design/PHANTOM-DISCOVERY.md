# Phantom Discovery — Music Beyond the Local Catalog

> **Status: largely SHIPPED — this file is now a design-rationale + status
> record, not an open proposal.** Live: Phases 0–3 (phantom artists, albums,
> tracks), the MB-anchored canonicalization foundation, missing-albums,
> phantom tracklists (`album_tracks`), CAA covers, phantom similar-artist
> discovery, the provider→HQPlayer streaming preview (D4 / Phase 6,
> shipped 2026-06-28), and source-agnostic listening tracking of streamed
> phantom plays (history/stats/scrobble + Home-shelf sessions, 2026-06-30).
> Phase 5 followed: the Discovery engine treats owned and phantom rows as
> corpus layers (`corpus=owned|phantom|all`, chosen as a bridge, not a WHERE
> filter), so phantom entities are searchable alongside local ones.
> Phase 4 was **superseded** rather than built: the skeleton does not travel
> as rows — the network ships MB slices, and each node mints its own phantom
> albums and tracklists from them (see D6). What does travel is the analysis
> hanging off those rows, through sync and carry.
> Stage C (text-similarity, D7) needed nothing of its own: a phantom artist
> with a Last.fm bio is embedded like any other (the bio only; tags are not)
> (`enrichment_embeddings.ArtistBioEmbeddingGenerator`) and the Discovery
> engine scores it through its `artist_bio` source (since 2026-07-01). The
> "Phases" table and "Design decisions" below are the original plan, kept for
> rationale; "Implementation status" records what actually landed.
> **Origin:** proposed 2026-06-01 by Valerii.
> **Relates to:** `DISCOVERY-SEARCH-ENGINE.md` (the engine that surfaces
> phantom entities alongside local ones), `backend/routers/covers.py` and
> `backend/api_cooldown.py` (the Deezer integration pattern + the global
> photo throttle).

## Goal

Turn Sautium from "a manager of *my* library" into "an engine that
discovers music I don't yet own, but that matches my taste."

Concretely: start persisting **similar artists that are absent from
the local FLAC catalog** ("phantom" artists), enrich them from
external sources, surface them in the UI as semi-transparent tiles
*after* the artists physically present in the library, and use them
as the basis for recommending material the user does not own.

A second, lower-risk payoff falls out of the same data-collection
work: for artists the user **does** own, fetch the full discography
and show **new albums the user is missing**.

## Vocabulary

- **Local (owned) entity** — artist/album/track with at least one row in
  `owned_files`: a file on this node's disk (`media_files`) or, since
  2026-09-27, a copy in the library of an HQPlayer the node drives
  (`hqp_library_files`).
- **Phantom entity** — an artist/album/track row that exists for
  enrichment/discovery purposes but has **no** `owned_files` row. Same
  table, same UUID space, no physical file.

## The architecture already supports this (schema is permissive)

Investigated 2026-06-01. The schema does **not** tie enrichment to
physical files — locality is enforced by *code*, not constraints:

- `artists` (`desktop/migrations/001_initial.sql`) has **no**
  `is_local`/`has_files` flag and **no** FK to `media_files`/`tracks`.
  An artist row can exist with zero tracks.
- `albums` has no FK to artists and no requirement for
  `album_variants`/`media_files`.
- `tracks` is referenced *by* `media_files.track_id`, not
  the reverse — a track with no file is legal.
- All enrichment tables — `artist_bios`, `artist_tags`,
  `similar_artists`, `album_descriptions` — FK only to the
  logical entity, never to a file, and all carry a `source` column
  for provenance.
- `similar_artists`: both `artist_id` and
  `similar_artist_id` FK to `artists(id)`; they require the artist
  **row** to exist, **not** any `media_files`.

**What enforces the bound today (the engagement gates):**

- `backend/lastfm.py` — since 2026-12-09 (LASTFM-LAZY-1) similars are
  fetched ahead for the TOP SET alone (`sql_queries.LASTFM_TOP_SET`: the
  artists of the last 90 days' listening, then of owned duration — a
  subset of the engaged), by the bio step's full fetch and by
  `backfill_similar` (the background `similar` step, how listened
  phantoms of catalog-less mode get theirs); any other artist's only
  when a person opens his page (`lastfm.ask_page`). Before, bio-time
  similars went to every owned artist and `backfill_similar` to every
  engaged one.
- `desktop/p2p/sync_queries.py` `gap_tracks_sql` — the sync walk's
  core is the engaged artists' tracks (the same predicate), the rest the
  phantom bulk; both are priced through the holdings filter. Imported Last.fm
  listens (2026-09-24) are completed listens and count.

### Why UUID v5 makes phantom→local seamless

`backend/uuid_utils.py` derives every shareable UUID
deterministically from the normalized name:

```
artist_uuid(name)         = uuid5(NS, "artist:{normalize(name)}")
album_uuid(title, artist) = uuid5(NS, "album:{normalize(artist)}:{normalize(title)}")
track_uuid(title, artist) = uuid5(NS, "song:{normalize(artist)}:{normalize(title)}")
```

A phantom artist and the *same* artist once its FLAC is later ripped
collapse to **one** UUID. Enrichment collected on the phantom
auto-attaches to the real files on import — no migration, no
dedup. Phantom→local is an **upgrade, not a conflict**. The same
holds for phantom albums/tracks.

## Design decisions

### D1. Local vs phantom: derive, don't denormalize (initially)

There is no `is_local` flag. Two options:

1. **Derived** — `EXISTS (SELECT 1 FROM track_artists ta JOIN
   media_files mf ON mf.track_id = ta.track_id WHERE ta.artist_id =
   a.id)`. Always correct, nothing to maintain.
2. **Denormalized `is_local boolean`** on `artists`, maintained by
   the existing post-import classifier hooks
   (`_update_artist_gender` / `_update_artist_is_vocalist`).

**Decision: derive first** (CLAUDE.md "push computation into SQL",
"trust internal guarantees"). Expose `is_local` as a computed field
in API responses so the renderer can dim phantom tiles. Add the
denormalized flag only if profiling shows the EXISTS is hot on a
real screen.

Note the **natural safety**: almost every existing query already
JOINs `track_artists`, so phantom artists do **not** leak into
search/stats/Discovery by default. The work is the *opposite* —
deliberately *including* phantoms on the Similar-artists and Genre
screens.

### D2. Eager vs lazy enrichment: artist eager, albums/tracks lazy

Eagerly enriching full discographies explodes:
`~2550 local artists × ~20 similar × ~10 albums × ~10 tracks` ≈
millions of phantom rows and an enormous external-API bill.

- **Background enrichment stores only**: the phantom **artist** row +
  `artist_bios` + `similar_artists` links + `artist_tags`. Cheap,
  bounded.
- **Albums/tracks of a phantom are fetched on demand** when the user
  opens that artist's screen, then cached.
- **Bound the graph to 1 hop from engagement**: similars are fetched
  only for artists with an owned file or a completed human listen. No
  *unconditional* recursion — a minted stub becomes a seed only when a
  human completes a listen on it, so expansion is linear in listening,
  never combinatorial (that is the trap).

### D3. External sources

| Need                    | Primary            | Why |
|-------------------------|--------------------|-----|
| Bio / summary           | Last.fm            | Already integrated; good prose. |
| Albums + tracklists     | **Deezer**         | Already integrated (`routers/covers.py`), public JSON API, no OAuth, normalized titles, album art. |
| Canonical release IDs   | MusicBrainz        | Release groups distinguish an album from its reissues/deluxe editions; free, no auth. |
| Listening counts        | ListenBrainz       | `lb_recording` / `lb_artist` per MBID (CC0, lower bounds), from the statistics dump or P2P slices — since 2026-09-20; Last.fm's `track_stats` is gone. |

Last.fm tags/tracklists are noisy and duplicated — **do not** use
Last.fm for tracklists. Streaming services are intentionally **not**
data-storage sources (their ToS restrict retaining metadata); they
appear only in the *preview* path (D4), never the *metadata* path.

Reuse the **global throttle + cooldown** already protecting Deezer
in `routers/covers.py` — Deezer/Last.fm ban the IP under concurrent
load. (See `backend/routers/covers.py`; do not remove that throttle.)

### D4. Phantom preview: audition through the user's own chain

A phantom track has no file, so it cannot enter the queue as a `file://`
URI. Instead of a passive deep-link to a streaming service, the preview
routes the audio into the user's own hi-fi chain: audition transport is
**provider-based** — a `StreamProvider` fetches the audio, the in-memory
proxy serves it to the output (HQPlayer, DLNA or the browser), and Now
Playing tracks it like any owned file. YouTube ships in core; DRM
providers are bring-your-own and out of tree (`backend/streaming/`).
Preview quality is flagged in the UI (lossless / lossy) so it is never
mistaken for the local hi-res experience. Shipped 2026-06-28; the earlier
virtual-cable / live-input design is superseded.

**The demo policy (2026-09-17).** The core channel is an acquaintance
tool, not a free replacement for a streaming service: a track streams
from it in full at most **once** — the listen is spent when playback
passes 90 % (`demo_plays`, life data: backed up and merged, never synced),
whether the database takes the row then or, away, once it is back, and
whatever uuid the canon has given the track since it was queued (since
2026-12-25) — and from then on the track does not stream here: its row reads "Heard
in full — it streams once", dimmed, and an album all of whose tracks are
spent says "Heard in full" in its header. Until 2026-12-21 a 30 s excerpt
of the Deezer catalog played instead (the core `deezer_preview`
provider); PREVIEW-OUT-1 removed it — Deezer's terms let its recordings,
excerpts too, be heard only through its Widget — and with it the `[30s]`
marks. A node with no demo channel (no runtime for it, no plugin) streams
nothing beyond the library and says so. A bring-your-own full-length
provider is not limited. Every phantom album page wears `[demo]`. The ledger governs
what is FETCHED — the resolve leaves the spent channel out of the
track's chain, the proxy refuses it at fetch time, and the spent buffer
is dropped when its listen ends — the slot that played it is spent: the
fetch lane never fetches it again unasked, its row as any played row
(since 2026-12-18, B-479); a replay or Previous onto it asks anew, as the
same track queued again ahead does, past the demo channel — from a
provider not limited where its chain holds one, else it reads "Heard in
full". What an
output has buffered for itself (a browser blob, a renderer's cache) is
beyond reach by design.

### D5. Acquisition: "Buy on Bandcamp", not a wishlist

A wishlist needs its own management surface, and at $5–10/album on
Bandcamp the friction of "save for later" is not worth a new screen.
Replace the wishlist concept with a direct **[Buy on Bandcamp]**
action on phantom album/track tiles. Acquisition is one click, not a
list to curate.

**The link is resolved, not searched (2026-09-17).** A search deep-link
keyed on artist + album often landed on nothing, and there is nothing
better to ask Bandcamp for: its official API serves labels and merch
partners only, and the site — search, album pages, all of it — answers
a non-browser client with a bot challenge. MusicBrainz carries the
exact page as a release-URL relationship (~800k Bandcamp urls; the
importer userscript is how most independent releases enter MB), so the
dump keeps three tables filtered to `*.bandcamp.com` (`mb_url`,
`mb_l_release_url`, `mb_l_artist_url`; a slice node receives them in
the artist's v3 slice) and the album endpoint answers `buy.state`:

- `album` — the release group's own page (earliest-dated release,
  `/album/` over `/track/`, so every node picks the same link);
- `artist` — no release link, but a credited artist has a Bandcamp
  page: the link is the shop's `/music` grid, never the root MB stores,
  because a root redirects to whatever release the artist featured
  (Buy then "opened a different album");
- `absent` — the local facts cover the record and name no page: the
  button is disabled;
- `unknown` — the facts are not here yet (a carried phantom whose
  artist's slice has not landed, a record newer than the dump): the
  search fallback stays.

Bandcamp is the only store kept. MB links other download shops under
the same generic relationship types (Beatport, 7digital, a few thousand
HDtracks pages in three URL generations), but one store means one
button state, and the space a store allowlist would save is under a
percent of the dump — the saving that matters is filtering `url` at
all (22M rows → 0.8M).

### D6. P2P propagation is the multiplier

The strongest leverage: phantom enrichment **propagates over the
Sautium network** instead of every node hammering Deezer/Last.fm.
One node enriches an artist's discography; every peer receives it on
sync. This is a genuine network-effect moat.

> Revised 2026-09-19: this holds for audio analysis and the canon layer
> only. Last.fm answers — bios, tags, similars, stats, genre descriptions —
> are node-local (Last.fm's API terms do not allow redistribution), so every
> node fetches its own; the network effect is the analysis.

> Revised again: it propagates, but NOT the way this section proposed. The
> structural rows never enter the sync inventory. Two mechanisms replaced
> that plan, and the split is deliberate:
>
> - **The skeleton is replicated as source material, not as rows.** A dump
>   node answers an artist name with raw `mb_*` rows — the matched artists
>   plus their whole discography subtree — signed under its own key
>   (`desktop/p2p/mb_slice_queries.py`). The requester inserts them into its
>   own `mb_*` tables and runs the ordinary canon pipeline, so it *derives*
>   the same phantom albums and tracklists instead of trusting a peer's
>   version of them. ListenBrainz counts replicate through a second,
>   separate slice family on the same pattern.
> - **The analysis rides sync and carry**, keyed on track UUIDs that already
>   exist locally: segments, audio features, instruments and recording bindings. Carry's
>   answer rule states the invariant — *"structural categories are never
>   asked for (the skeleton is already here, MB-canonical)"*
>   (`sync_queries.wanted_tracks`) — and "a recording this node has no row
>   for is a recording it never cared about" is what keeps a push from
>   minting anything.
>
> Why this is better than importing rows: identity stays derivable (every
> node computes the same UUID v5 from the same MB facts), a peer cannot
> invent an album into your catalogue, and the `source='p2p:<nodeid>'`
> trust-but-verify apparatus below is unnecessary for structure — only the
> analysis needs seals, and it has them.

### D7. Text embeddings give phantoms semantic search for free

Phantoms have no audio, so no CLAP embedding is possible — but a
**BGE-M3 text embedding from bio + tags is**. That makes
"find me ambient artists I don't own" work via text similarity even
without audio. This feeds the Discovery
engine: a phantom is just another row the engine can target and
score (`DISCOVERY-SEARCH-ENGINE.md` §4).

## Streaming: the switch and the demo channel

The records behind CLAUDE.md's rule "Streaming is a demo channel; an
excerpt is nothing" — moved here from CLAUDE.md on 2026-12-05. The audition
itself is D4 above.

### Streaming follows Discover new

**Streaming follows Discover new**, the master switch of Beyond your
library (since 2026-11-19):
`streaming.service.follow_switch` brings the providers, yt-dlp's build and
its refresh loop up and down with `discovery.phantom_layer`, at the start
and when the switch moves; `STREAMING_PREVIEW_ENABLED=false` is a
deployment's own off, never a second switch for a person, and so is
`STREAMING_PREVIEW_ANALYZE=false` (a line of every compose file since
2026-11-30): a stream still plays, and the node neither analyses its
audio nor fetches and embeds its lyrics.

### Streaming is a demo channel, and an excerpt is nothing

**Streaming is a demo channel, and an excerpt is nothing.** The core
provider (YouTube, `manifest.demo_limited`) streams a track in full at
most ONCE — the listen is spent past 90 % (`demo_plays`, life data;
`backend/streaming/demo.py`) — after which the track does not stream
here (the reason `heard`: "Heard in full — it streams once"). A
bring-your-own full-length provider is never limited. The host serves no
excerpt (since 2026-12-21, PREVIEW-OUT-1; provider contract 4): a manifest
that says `excerpt` is refused at registration and a fetch that returns one
is a failed link, so a track streams in full or not at all — the core's
30 s excerpt provider (`deezer_preview`) and the Deezer catalog resolve
behind it left the tree that day (the resolve lives on in the bring-your-own
module that used it). The ledger has no settings toggle — it is the
product's legal posture, not a preference. A stream's transcodes
(`data/transcode_cache/stream/<token's hash>/`) go when its bytes leave the
proxy's RAM — the budget, or its listen spent — and the proxy's start
sweeps them all: none outlives its buffer. A stream the enricher
takes waits for its analysis on disk (since 2026-12-01, MODELS-RUN-1):
`data/stream_spool/`, beside the transcode cache and never its LRU's
victim, 2 GiB, its files the node's own, opened by no route, token or way
in of the queue — analysis's input and nothing else, fingerprinted where it
lies — and gone at its job's end.

### Which listing stands for a track

**A wrong upload is worse than none** (since 2026-12-22, SEED-COVER-1 and -2):
its audio plays as the album's, is analysed, and the analysis is signed and
shared, while a miss is a row that says it does not stream. So a listing must
stand for the track by its own words. Before, a channel carrying the artist's
name passed any upload near the track's length: of the seed's 571 tracks 498
resolved, 31 of them to a concert, an instrumental or another song.

**Every word is accounted for** (`backend/streaming/video_title.py`). A word of
the listing's title is the track's, or its artist's, its album's or its
channel's name, or what is written on any release ("Official Audio", "2011
Remaster"), or a credit's; one left over names another piece or another
recording, foreseen or not ("(8D Audio)", "Coming Home" for "Home"). A word or a
number of the track's title that the listing lacks refuses it too ("Dream" for
"Dream (Part 1)"). A name explains the words that spell it whole, or a part of
the title made of nothing else. A listing that says less than our title must be
closer to its length: a slip in one word, the album's name before ours or a
"(Single Version)" left out. A work's long title is held by its numbers, its key
and its movement's name. A title with no word to read ("#3", another script) is
taken where the artist's channel holds most of the album that way. What names
another track of the album is that track.

**An album is read as one** (`youtube._Album`), in this order:

1. the title, as above;
2. the take: "live", "remix" and their like are refused unless the track says
   them or the album is one. It is a concert when most of its rows' uploads on
   the artist's own channel say so: "At Folsom Prison" is, *Live Through This*
   is not. (So a studio album the artist's own channel holds only live, near the
   same lengths, is misread; each way tried to tell it cost more true concerts.)
   An album of remixes or instrumentals, by its title, never takes the
   original;
3. the length;
4. the channel: the artist's, his name read in whole words ("Air" is not in
   "Fairground") and no word that it plays him over ("Karaoke"), or one the
   album vouches for, which holds two of its titles in two videos — a label's or
   an archive's, never a stranger's own songs of the same names;
5. one video is one row's. Of two rows of one title the nearer in length takes
   it; where that does not tell, two uploads of one channel are two tracks, and
   a row without one goes without.

A row without a source asks further, a round at a time: the artist's alternate
name, the album's other rows, its own title with the album's name. A lone tap
whose pick is in doubt asks the other rows first. A row whose search got no
answer asks for nothing more, and **a refusal** (HTTP 403 or 429, a bot check)
**pauses every search of the node** by the shared cooldown (`api_cooldown`,
source `youtube`), told on the notices as any source's pause. At most eight searches are under way in the process, twenty listings to each, one
page as ten were.

Measured 2026-12-22 on recordings of YouTube's answers, a pick read by its
listing and none listened to: the seed, 498 → 537 found of 571, wrong 31 → 1
(the old bundle's own data); 55 albums outside it, 529 → 590 of 667, wrong 35 →
0, doubtful 9 → 5. What is refused though right is mostly a title that says more
or less than the catalog's. A whole album costs as many searches as before (600
against 579 for the seed); a tap on one track of an album not yet seen costs
more, 4.8 on the seed against 2.3. `tests/test_youtube_match.py` replays nine of
the albums.

### A stream that is another title's audio

The matcher reads words and a length, so a wrong upload can still pass it, and
before 2026-12-22 more did. Since 2026-12-23 (WRONG-REC-1) the audio itself is
asked, before anything is computed from it (`provenance.create_stream_source`).
A stream is refused when all of this holds:

- a search chose it: its provider states a matcher's revision. An item of a
  catalogue is that catalogue's word for the title, and one recording goes by
  several names (a translation, the venue in place of "live");
- its print and that of a source held under another track of the same primary
  artist are one material (`desktop/p2p/material.py`), and that source was made
  here: a peer's word of what a title sounds like stops nothing;
- the two titles cannot be read as each other (`video_title.one_title`: a take,
  a part left out, another script), and the two tracks share no MusicBrainz
  recording;
- the other title fits its own nearest catalogue length better by more than a
  second (`FITS_BETTER_S`). The print says that the two are one audio, never
  whose; the lengths say whose. An own file is its title's whatever a catalogue
  lists, and a stream within a second of its own length is never refused.

A refused stream gets no source row and no analysis, and one `info` line names
both titles. The item the provider served is kept in `stream_refusals`, so the
same video is not decoded for that track again; a refusal goes with the source
it was found to be. It writes nothing of the listener's: the play counts as any
play does. The wrong title that came first is not found this way, nor a stream
whose true title is not held here. On a copy of the master of 2026-11-30 the
rule meets 12 of the 806 streams from YouTube, and in 4 of them the other title
was here first: those it would have stopped (read by titles and lengths, none
listened to). Asked of the catalogue providers' streams too, it would have
stopped two more, both right.

A stream's source row names its item and the matcher's revision
(`analysis_sources.provider_ref`, `matcher_rev`; provider contract 5:
`FetchedAudio.source_id`, `ProviderManifest.matcher_rev`, both optional), so a
later matcher can judge what an earlier one took. `youtube.MATCHER_REV` is
raised with every change of what the matcher accepts. Rows from before name
neither. Both columns stay on this node (P2P-SYNC-INTEGRITY, tier 3).

### Key modules

- `backend/streaming/youtube.py` — The demo channel's provider: the resolve (above) and the download, by yt-dlp's own build (`ytdlp_release.py`), given up after 120 s without a byte and never for its length (since 2026-12-23; whoever waits for it waits the same way, `proxy.wait_ready`)
- `backend/streaming/video_title.py` — What a video's title and its channel's name say of the recording it holds, read against the track asked for: pure text, no search
- `backend/streaming/demo.py` — The demo policy: the `demo_plays` ledger (one full demo-channel listen per track), the resolve's per-track provider order, the proxy's fetch-time gate (`link_admissible`), the status observer that spends the listen past 90 % and drops the spent buffer

## UI

- **Artist screen → Similar artists**: render local similars first,
  then phantom similars as **semi-transparent tiles** (the `is_local`
  field from D1 drives the dim state).
- **Genre screen**: same — locals first, phantoms dimmed after.
- **Phantom artist screen**: bio + (lazily-fetched) albums/tracks.
  **No transport/Play** (nothing local to play). Instead:
  - `[▶ Preview → HQPlayer]` (D4),
  - `[Buy on Bandcamp]` (D5).
- **Local artist screen → new releases**: a "New albums you don't
  own" shelf, diffed from the fetched discography (see Phase 1).
- **Where it shows is the owner's, place by place** (since 2026-12-13,
  PHANTOM-PLACES-1, B-425): More › Beyond your library holds a switch per
  place (`phantoms.<place>`): Home's Favourite artists and Recommendations,
  Now Playing's Similar tracks, the artist page's Similar artists, Missing
  albums and Popular tracks, the album page's Similar albums, the genre
  page's artists, Discovery (its search's corpus and MusicBrainz), Radio and
  Play similar (`radio.streamed`, one row: both draw from
  `_radio_streams()`), the assistant. A place's value is Discover new AND
  its own switch (`routers/settings.phantoms_shown`), answered in the query
  before its cut — off, the place lists owned rows filled from the library,
  never a short list — and the vector ones keep their owned gate inside the
  HNSW scan (`hnsw.iterative_scan = relaxed_order`, OWNED-KNN-1's pattern).
  Listening history and the queue have no switch: they hold the owner's own
  acts. A page of music he does not own, opened from a link, opens whole
  (its Missing albums and Popular tracks); only its neighbours follow their
  switches. The assistant's raw SQL is gated by its prompt alone (the
  owner's answer Q5): its search tools keep to the library, and
  `mb_resolve` answers `kept_to_library`. The page's stream says the
  switches (`phantoms`); a page showing a place whose value moved asks it
  again and redraws only where the answer differs.

## Phases

| Phase | Scope | Risk | Why this order |
|-------|-------|------|----------------|
| **0** | Add derived `is_local` to artist/genre/similar API responses; render dimmed phantom tiles (no phantoms exist yet → no visual change, but the plumbing lands). | low | De-risks the renderer before data arrives. |
| **1** | **New albums for *local* artists.** Fetch full discography (Deezer + MusicBrainz) for owned artists, diff vs `albums`, surface "missing albums" shelf. | low | Validates the album/track source on *known* artists; immediate value; no phantom rows yet. |
| **2** | **Phantom similar artists (eager).** Relax the owned-only filters in `lastfm.py`; background-enrich phantom artist + bio + tags + similar links, bounded to 1 hop from local. | med | Core feature; bounded by D2. |
| **3** | **Phantom albums/tracks (lazy).** On phantom-artist-screen open, fetch + cache discography. | med | Storage-safe via laziness. |
| **4** | ~~**P2P propagation.** Relax sync inventory joins; `source='p2p:*'`; post-import handling.~~ **Superseded** by MB slices + carry — see D6. | med | Network effect; depends on phantom data existing. |
| **5** | **Phantom semantic search.** BGE-M3 text embeddings for phantoms; wire into Discovery engine. | med | Depends on Discovery engine landing. |
| **6** | **Provider→HQPlayer preview (D4).** | high | Most uncertainty; ship last, after open questions resolved. |

## Implementation status

**Phase 1 — shipped (2026-06-01).** New albums for local artists,
Deezer-only with heuristic dedup. Hybrid freshness model as designed:
background monthly + fetch-on-view daily, gated by `artists.last_album_sync`.

- Schema: `artists.deezer_id`, `artists.last_album_sync`, `albums.cover_url`
  (+ `idx_artists_last_album_sync`). Staged in `001_initial.sql` and the ORM.
- `backend/deezer_discography.py` — Deezer client (search + paginated albums).
- `backend/discography.py` — `release_match_key` (heuristic reissue/own
  collapse), `sync_artist_discography` (idempotent, persists phantom
  albums via `album_artists` + `cover_url`, never clobbers owned rows),
  `fetch_new_albums`.
- `backend/background_enrichment.py` — `_step_sync_discographies`, scope =
  artists listened-to in 6mo with stale data, 20/batch, shares the Deezer
  cooldown with photo lookups.
- `backend/routers/artists.py` — GET returns `new_albums` + `new_albums_stale`;
  `POST /{id}/sync-discography` is the daily-gated fetch-on-view refresh.
- Frontend — dimmed `.is-unowned` "Missing albums" shelf after Albums
  (the artist's releases absent from the catalog, not just *new* ones),
  amber "Buy" → the MB-resolved Bandcamp page (D5; a search only while the
  facts are not local, disabled when they name no page), in-place stale
  refresh (no flicker).

**Observed on first run (the iteration signal):** `release_match_key`
collapses reissues/editions cleanly (remaster + deluxe → one row; live
stays distinct), and the owned-skip is exact. The open problem is
**release-type noise**: Deezer labels DJ-mixes, compilations, live and
remix albums all as `record_type: 'album'`, so a prolific artist's shelf
mixes genuine studio albums with "fabric presents…", "Late Night Tales",
"… Remixed", "… Tour (Live)", and VA compilations the artist merely
appears on. Title-keyword filtering is fragile (legit albums use those
words). The clean fix is **MusicBrainz release-group `primary-type` /
`secondary-types`** (Album vs Compilation/Live/Remix/DJ-mix/Soundtrack) —
not for dedup (Deezer match-key handles that) but for *classification*.
This is the concrete, evidence-backed case for adding MusicBrainz as the
next iteration, deferred until we decide it's worth the second client.

**Phase 1 rebuilt on the MB dump — shipped (2026-06-12).** The "next
iteration" above landed as a full source swap once the local MusicBrainz
dump + canonicalization (`artist_mbids`) matured: Deezer dismantled
(`deezer_discography.py` deleted, `artists.deezer_id` dropped, 2994
Deezer-era phantom rows purged), discography now derives from
`mb_local.fetch_album_release_groups` for **canonized artists only**.

- **Classification solved at the source:** primary type ∈ {Album, EP};
  any disqualifying secondary type (Compilation/Live/Remix/DJ-mix/…)
  drops the group. `Soundtrack` deliberately passes — an artist-credited
  film score is a first-class studio release (VA soundtracks never enter:
  the fetch is per artist credit).
- **Own-check is two-channel:** release-group MBID equality
  (`albums.musicbrainz_id`, exact) + `release_match_key` title fallback,
  including MB *release* (regional/variant) titles — a dirty owned tag
  often matches a regional release title rather than the group's name.
- **Sync is a reconcile, not an append:** upsert newly-missing groups,
  unlink rows that stopped being missing (ripped since / MB reclassified
  / revoked canonization), GC unlinked phantoms, clear a stale external
  `cover_url` once an album becomes owned. Phantom rows now carry
  `albums.musicbrainz_id` = the rg MBID; across artists the rg MBID is
  the identity (a collaboration synced from the other member only gains
  an `album_artists` link).
- **Covers: Cover Art Archive, zero server-side fetching.** The CAA
  image API is explicitly unlimited, so `cover_url` stores the canonical
  `…/release-group/{mbid}/front-500` URL and the browser resolves it
  (tile `onerror` hides a 404). No throttle apparatus at all. (Since
  2026-08-30 the node fronts it for the browser's cache,
  `/api/covers/caa/{rg}`; since 2026-10-25 the browser asks no image host
  at all — a provider's art comes through `/api/covers/art` too. Deezer's
  catalog art, which the node may keep no copy of, the page loaded from
  Deezer's CDN for a day; since 2026-12-21, PREVIEW-OUT-1, the core names
  none, and a Deezer cover a phantom was minted with became its group's
  CAA front, else none — db_migrate's `preview_out_v1`.)
- **Background step re-enabled** (`_step_sync_discographies`): pure
  local-DB work now, 50 canonized artists per batch, oldest-stale first.
  `python /app/discography.py` backfills the whole canonized set.
- **Year:** `release_year` is NULL until a dump refresh loads the newly
  staged `mb_release_country`/`mb_release_unknown_country` tables
  (`first_year` = MIN release date; `release_group_meta` lives in the
  *derived* dump archive the loader doesn't stream — checked against
  `ExportAllTables`).

**Stage B — phantom tracklists — shipped (2026-06-12).** Phantom albums
now carry their canonical MB tracklist as first-class `tracks` +
`track_artists` rows linked through the new **`album_tracks`** junction
(album_id, track_id, disc, position, recording_mbid; PK = album/disc/
position slot). Owned albums keep the authoritative
`album_variants → media_files` chain — a track is *owned* iff it has
`media_files` (`owned_files` since 2026-09-27: a file here or a copy held
at the HQPlayer), mirroring the album discriminator, and a later rip
collapses onto the same `track_uuid` row (gains files, no migration).

- **Canonical release pick:** among `fetch_release_tracklists(rg)` —
  Official status first, then most complete tracklist, then lowest gid
  (deterministic re-pick). `mb_local.fetch_release_tracklists` now
  returns per-release `status`.
- **Idempotent persist:** `execute_values` batches; tracks ON CONFLICT
  DO NOTHING (never clobber an owned title), slot upsert on the PK.
  Re-syncs skip albums that already have a tracklist.
- **Reconcile extended:** orphan phantom tracks of the artist are
  deleted; enrichment rows cascade. "Orphan" is one rule for every
  deleter of tracks (`canon.identity.ORPHAN_TRACK_SQL`, 2026-09-24): no
  file, slot, analysis, lyrics or life data — a listened phantom loses its
  album, never its listens.
- **Reload guard:** a pg advisory lock (`MB_LOAD_LOCK_KEY`) is held by
  `stream_load` for its whole pass over the tables; the sync try-locks it
  and returns `status="mb_loading"` (not stamped) — without this, a
  view mid-reload would derive an empty discography and strip the
  artist's shelf. Cross-process by design (DB-level).
- **Flood gates** (the albums-leak lesson applied to ~770k phantom
  tracks): Last.fm track-stats candidates, lyrics batch (already
  media-joined), BGE-M3 text-embedding candidates, assistant-prompt library
  count, `library_stats.total_tracks` — all gated on
  `EXISTS media_files` (on `owned_files` since 2026-09-27; `library_stats`
  by migration 029; the Last.fm track-stats step left with `track_stats` on
  2026-09-20). P2P sync inventory is safe by construction
  (tracks rows are never synced; enrichment is requested for the
  importer's local tracks only).
- **Index drift fixed live:** `idx_track_artists_artist_id`,
  `idx_album_artists_artist_id`, `idx_similar_artists_similar` (001
  declared them; the live DB pre-dated the lines).

## Artist canonicalization (MB-anchored) — a foundation this feature needs

Surfaced while hardening discography (2026-06-01). The discography
owned-check and the planned phantom-similar work both assume a *clean
canonical artist identity*. Two things break that:

1. **Collaboration mis-normalization.** Sautium's Pass2 keeps ad-hoc
   collabs ("GMO & Dense", "DJ Snake & Lil Jon") as single `verified_band`
   rows because its Last.fm check only splits when a component clears
   `>=1000 listeners` — niche artists never
   do. Deezer/MB have no entity for such combos, so a blind name search
   returns the wrong artist → risk of attributing a wrong discography.
2. **Non-canonical names fragment identity.** Diacritics ("Tomas Dvorak"
   vs "Tomáš Dvořák"), abbreviations ("H. Mancini" vs "Henry Mancini"),
   transliterations ("Vladimir Vissotski" vs "Владимир Высоцкий"), and
   distributor junk (case, "(garbage)" suffixes — observed in the wild on
   Sundial Aeon releases) each yield a different `artist_uuid`.

### Decisions

- **North star = canonical UUID for sync.** Identity stays name-derived
  `uuid5(normalize(canonical_name))` — available immediately and syncable
  *without* waiting for the slow MB phase, and it still works when MB has
  no match. `uuid5(MBID)` was **rejected**: most names are already correct
  (so we'd gain nothing for the majority and lose the no-MBID case).
  Display script (Latin vs Cyrillic) doesn't matter; an alias table can
  carry variants later if anyone objects.
- **MB is the authority, used asynchronously — never blocks sync.** MB's
  signal is *structural* (entity exists or not) and threshold-free, so it
  works for niche artists where Last.fm's listener count fails. Verified
  live: "GMO & Dense"/"DJ Snake & Lil Jon" → MB empty (collab); "Simon &
  Garfunkel" → score-100 Group (real). MB **aliases** bridge the
  non-canonical names: "Tomas Dvorak"→Floex(alias Tomáš Dvořák),
  "Vladimir Vissotski"→Владимир Высоцкий, "H. Mancini"→Henry Mancini.
  So MB resolution is a **4-in-1**: collab split decision, canonicalisation,
  duplicate merge, and the MBID the discography classifier needs.
- **The owned-album overlap is the confidence anchor**, not a flat score%.
  A candidate MB artist is the right one iff its release-groups overlap the
  Sautium artist's owned albums (by `release_match_key`). This disambiguates
  same-name artists (3× "Tomáš Dvořák" → only the one whose release you own)
  and blocks false merges. Gates are **action-specific**: store-MBID /
  diacritic-rename → overlap≥1 + decent score + clear runner-up gap;
  **merge** two rows → both overlap-verified to the same MBID; **split** a
  compound → MB-empty for the whole name + every component resolves.
- **Auto-act only at high confidence; leave the rest as-is.** No review UI
  (the user may not know the right answer either). Uncertain → no-op, marked
  attempted so we don't re-query.
- **An alias table (1:1, synced) as the convergence layer** was the first
  cut's answer: collab 1:many decomposition in `artist_members`, identity
  name-derived, the dirty→canonical map shared over P2P. It lasted a week
  (below).

### What landed

The alias table of the first cut (`artist_aliases`, 2026-06-02) was
replaced a week later by the MBID model (2026-06-09): `artist_mbids`, 1:N —
one name-derived artist can map to several MusicBrainz entities — with the
MB-canonical name kept per MBID. The background pass is the `backend/canon/`
package (2026-06-18), which replaced `normalize_artists.py`; the read-only
audit that preceded it (`mb_audit`, with `mb_apply` and `mb_canonicalize`)
had no caller left and was removed on 2026-11-07. Nothing of it is synced as
rows: a node without the dump receives MB slices and derives the same
identities from them (D6), which is what "one node's MB resolution spares
every other node the lookup" became. Since 2026-11-07 such a node re-makes
every merge, rename and mint a slice nominates on MusicBrainz's own answers,
asked by MBID (`backend/canon/confirm.py`, `backend/mb_answers.py`).

## Risks

- **Volume explosion** — mitigated by D2 (artist eager, albums/tracks
  lazy, 1-hop bound). Never recurse the similarity graph.
- **External rate limits** — phantom discographies come from MusicBrainz
  (the dump or its slices), not Deezer, since 2026-06-12 (7c4adc60);
  Deezer is asked for nothing since 2026-12-22 (PHOTO-FREE-2). **Log
  what was skipped** — silent truncation reads as "fully enriched"
  when it isn't.
- **P2P data poisoning** — structure never travels as rows: each node
  mints it from MB slices verified against their authors (D6), and
  analysis arrives only under its author's seal through the import gate.
- **Phantom leakage into local-only views** — audit any query that
  does *not* JOIN `track_artists`/`media_files`; those are the only
  places phantoms can wrongly appear (playback, stats, "your
  library" counts). Most existing queries are naturally safe.
- **D4 quality/ToS** — the core channel is a demo: one full listen per
  track (since 2026-09-17), then nothing (since 2026-12-21; a 30 s excerpt
  until then); a full-length provider is bring-your-own and out of tree.
  Preview quality is flagged in the UI.

## Out of scope

- **P2P transfer of audio.** Not a capability of this project and
  not a planned one. Phantom discovery stands on its own — enrichment,
  preview and buy.
- Recursive similarity graph (similar-of-similar) — see D2.
- A streaming service as a *metadata storage* source — D3.

## References

- Schema: `desktop/migrations/001_initial.sql` (`artists`, `albums`,
  `tracks`, `media_files`, the enrichment tables, `similar_artists`, the
  `owned_files` view).
- Locality filters that were relaxed in Phase 2: `backend/lastfm.py`.
- UUID formulas: `backend/uuid_utils.py`.
- Sync inventory joins (structure stays out by design, D6):
  `desktop/p2p/sync_queries.py`, `backend/routers/sync.py`.
- Slice replication, the mechanism that replaced Phase 4:
  `desktop/p2p/mb_slice_queries.py`, `desktop/mb_slice_client.py`.
- Playback path: the assistant's play tools take track UUIDs
  (`mcp/assistant_server.py` — `play_track`, `play_album`, `play_all`), so a
  phantom track plays through the same tools as an owned one.
- An outside source's pace and pause: `backend/routers/covers.py`,
  `backend/api_cooldown.py`.
- Discovery engine that surfaces phantoms: `DISCOVERY-SEARCH-ENGINE.md`.
