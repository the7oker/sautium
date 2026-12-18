# Sautium — Capabilities

_2026-09-29 · derived from the code at commit `c5613ce`, brought current by
hand in the commits since (last 2026-12-09) · regenerate by running
`CAPABILITIES-DOC-PROMPT.md` (private) against a newer commit._

What Sautium does, what it deliberately does not do, and what is planned.
The code is the source; the other docs are background. Where a doc and the
code disagree, the code is what this file records and § 14 names the doc.

## 1. Scope and vocabulary

- Paths are relative to `backend/` unless they start with `desktop/`, `mcp/`
  or `worker/`; routes are written in full.
- Every line carries where it is reached from: **[UI]** a control in the Web
  UI, **[AI]** an assistant tool, **[L]** the launcher, **[CLI]** a command,
  **[API]** a route with no control of its own, **[auto]** no control needed.
- **Node** — one installation, one account. **Owned** — a row in the
  `owned_files` view: a file on this node's disk or a copy in the library of
  the HQPlayer the node drives. **Phantom** — an artist, album or track the
  node knows and does not own; together they are **Beyond your library**
  ("Streaming library" until 2026-12-13).
- **Output** — where the sound goes (HQPlayer, local device, DLNA renderer,
  browser), chosen in the **Output picker** (More drawer › Audio output).
- Hardware tiers are Lite / Standard / Curator (`lite` / `standard` / `full`).

## 2. Library and metadata

- [auto] Indexes 11 extensions: flac, ape, wav, aiff, wv, tta, dsf, dff, mp3, ogg, m4a — `scanner.py: AUDIO_EXTENSIONS`
- [auto] Lossless is decided by extension, so an `.m4a` scans as lossy; its real codec is probed at play — `uuid_utils.py: LOSSLESS_FORMATS`, `streaming/local.py: _source_is_lossless`
- [auto] Tags read with mutagen (Vorbis, ID3, MP4): title, artist, album artist, album, genre, date, track, disc, label, catalogue number, ISRC; vinyl side notation (A1, B2) — `scanner.py: LibraryScanner.extract_metadata`
- [auto] A file without a title, or without artist and album artist, is skipped and counted — `scanner.py: import_metadata`
- [auto] Folder-aware albums: a loose mix folds into one album named after its folder, a box set splits per album tag — `album_identity.py: assign_dir_albums`
- [auto] An artist's loose tracks — a folder named after him or a bracketed mark (`[TR24]`), with no album of its own — are his one album "Other tracks", each folder a copy, last on his page; a copy MusicBrainz binds to one release leaves it as that album and stays out (since 2026-12-14) — `album_identity.py: assign_dir_albums`; `canon.content._lift`; `scanner.py: move_loose_tracks`
- [auto] CUE image + sheet → one virtual track per INDEX on one file; utf-8, cp1251, cp1252; multi-FILE sheets ignored — `cue_sheet.py: resolve_cue`, `parse_cue`, `read_cue_text`
- [auto] New music appears by itself where the library's mount delivers events (since 2026-11-17): a folder watcher over the OS's calls — inotify on a local Linux disk (a Pi, a Linux Docker bind), ReadDirectoryChangesW on a Windows volume, FSEvents on a macOS volume — queues each folder that changes, and the whole library at the node's start and when the OS says events were lost; not armed on Docker Desktop's bind of a Windows or macOS path, a network share or an unknown file system, nor past the watch limit — there "Scan for new" is the way. A file a writer still holds is read at its close — `library_watch.py`; `GET /api/settings/library` → `watch`
- [auto] A file the catalogue holds is read again when its stat (size, mtime, and the change time a tag editor that keeps the mtime still moves) differs from its last read's, its row updated in place: a changed title or artist moves it to the track its tags name, a changed album by the folder rule; a cue sheet edited with the image untouched is read again (since 2026-11-17) — `scanner.py: reread_metadata`, `move_albums`; `canon.identity.rehome_file_track`
- [auto] The folder is the unit of album identity: a file joins the copy its folder holds for its raw group, or its sibling disc folder's album, wherever the canon has moved it; a folder's shape is re-applied to its files as they arrive (since 2026-11-17) — `scanner.py: _Albums`, `_classify_dirs`
- [auto] An album whose own files declare positions that are not all here (a track or disc total) gets no canon decision from a watcher's scan; an explicit scan or the start takes it as it is (since 2026-11-17) — `canon/content.py: arriving_albums`
- [auto] The analysis takes only the whole file as it was read: a decode short of the length the header declares (not MP3), or of a file whose stat moved under it, is refused until the file is read again (since 2026-11-17) — `audio_analysis.py: check_whole`, `decode_as_read`; `media_files.decode_refused`
- [UI][L][CLI] Scans through one queue (since 2026-11-17: a request while one runs is queued, not refused; the CLI asks the running backend): scan, rescan with prune, cancel; incremental by each file's stat; "Scan for new" sets a copy none of whose files it found aside as away; a prune refuses an empty tree (an unmounted library); since 2026-11-26 the library is several folders (`library_folders`: added under the roots in the Web UI, in the launcher's window, named in `.env`), a scan walks the folders that answer and judges only them — a folder that does not answer is not connected, never away — and a folder leaves only by the owner's confirmed "Forget this disk and its albums" (`POST /api/settings/library/folders/{id}/forget`), a disk the library never had offered for one tap; since 2026-11-09 a Rescan ends with a plan — the files, tracks, albums and artists it would remove — and removes only at the owner's yes (`confirmDestructive`; the CLI asks unless `--yes`); a copy none of whose files a Rescan found is set aside as away (`album_variants.absent_since`: its rows, its album and the album's own rows kept, not playable, not analysed) and is present again when any walk sees one of its files, a copy one other copy of the same album holds whole (here and present — seen by that walk, or outside its folder and not away, since 2026-11-23 — or in an HQPlayer's library) is asked about apart ("copies"), away copies rank last wherever a copy is chosen and are not read (analysis, covers), and copies away are removed from the Library's Away row (a copy found again elsewhere, away too while it waits, at the Rescan's own question), asked the same way (`POST /api/settings/library/away/remove`); and a file that returns gets its analysis back by its fingerprint and duration, after the canon of every import (`provenance.relink_returned_files`, `canon.post_import.relink`) — `POST /api/settings/library/scan[?prune=true]`, `/scan/prune?plan_id=&remove=`, `/scan/cancel`; `desktop/launcher.py: _scan_library`; `cli.py: scan`; `scanner.py: plan_prune`, `prune_missing_files`
- [UI] Several copies of one album are variants of one album; the default tracklist takes each track's best copy, the variant picker pins one; a copy that does not open now (its disk out, its copy away) is offered only where no copy opens, or where the page pinned it (since 2026-11-30) — `GET /api/albums/{album_id}?variant_id=`; `routers/albums.py: _PICKED_FILES`, `get_album`
- [auto] Best copy = lossless, then sample rate, then bit depth; ahead of it, the copy the active output opens itself — `sql_queries.py: best_rip_order`, `owned_rank`
- [UI] Editions of one release group are separate albums under one release-group page — `canon/content.py: _split_album_editions`; `GET /api/release-groups/{group_id}`
- [auto] MusicBrainz canonicalization: recordings matched by title and duration, artists renamed to the canonical name and merged, collaborations split, release groups bound — `canon/content.py: resolve_artist`, `rename_to_canonical`, `merge_collisions`, `split_collaborations`
- [auto] It needs MusicBrainz rows on the node: the local dump, or per-artist slices fetched from peers; an artist the rows here name no candidate for waits for its own slice, and a dump's arrival makes every owned artist decide again (since 2026-12-01) — `canon/content.py: canonicalize_pending`; `mb_dump_load.py: _full_load`; `desktop/p2p/mb_slice_cycle.py: MbSliceCycle`
- [UI] Namesakes: one name mapped to several MusicBrainz artists splits the artist page — `GET /api/artists/{artist_id}?mbid=`
- [UI] Optional AI tier that picks among real MusicBrainz candidates for what the rules left, applying only its surest picks (a run "including names it was not sure of" applies the fairly sure too) and asking a name again only when what it is shown changes — `canon/ai_canon.py: ai_canonize_stream`; `PUT /api/settings/ai/canonization`, `POST …/canonization/run`
- [auto] Covers: embedded picture → image file in the folder → the Cover Art Archive's front of the album's release group (Last.fm's album image until 2026-12-09: its terms forbid storing it); stored as WebP ≤ 1024 px — `covers.py: resolve_cover_for_folder`, `TARGET_MAX_DIM`
- [auto] Phantom and HQPlayer-held albums take the Cover Art Archive front — `caa.py: fill_held_album_covers`; `GET /api/covers/caa/{rg_mbid}`
- [auto] Every outside cover the Web UI or a DLNA renderer shows — a Cover Art Archive front, a streamed track's provider art — is fetched and served by the node, from a fixed list of image hosts only; the browser asks no image host itself — `covers.py: ART_SOURCES`, `fetch_art`; `GET /api/covers/art?url=`; `static/app-shell.js: artSrc`
- [auto] Artist photos from the Deezer public API by identifier: the MBID his owned tracks credit, MusicBrainz's link to its Deezer page, else the search's namesake his albums point at (owned, then listened, then the phantom layer); picked again when the library moves, at the next showing (since 2026-12-18, PHOTO-ID-1) — `artist_photo.py: decide`, `resolve`, `recheck`; `deezer_photos.py: pick_linked`, `search_pick`; `GET /api/covers/photo/{artist_id}`
- [auto] Lyrics: LRCLIB (plain and synced), asked when a track plays or is opened, within LRCLIB's pace and `Retry-After` — `lrclib.py: ask`, `LrclibService`; Genius left the code 2026-12-11 (LYRICS-2)
- [UI] Lyrics for the whole library: the owner's switch (off by default) lets Background enrichment ask LRCLIB for every owned track — `routers/settings.py: set_lyrics`, `background_enrichment.py: _step_lyrics`
- [API][AI] Lyrics are served parsed (`synced_lyrics` as time + text) for owned files and read by the assistant; the Web UI shows none — `GET /api/player/lyrics/{media_file_id}`; `mcp/assistant_server.py: get_lyrics`
- [auto] Audio analysis per track: CLAP 512-d on 10 s windows (12 / 16 / 24 by duration), the track vector their normalized mean — `embeddings.py: balanced_k`, `EMBEDDING_ANALYSIS_VERSION`
- [auto] Stored features: bpm, key, mode, key_confidence, energy, energy_db, brightness, dynamic_range_db, zero_crossing_rate — `models.py: AudioFeature`
- [auto] Zero-shot scores: 8 moods, the vocal score, danceability — derived in the database from the segments a node holds, against label embeddings shipped with the release — `zero_shot.py`; `001_initial.sql: zero_shot_derive`
- [auto] Instruments: AST + PaSST ensemble over the whole track — `ensemble_instruments.py: InstrumentEnsembleTagger`
- [auto] Text embeddings (BGE-M3, 1024-d) of track metadata, lyrics, artist bios, genre descriptions — `text_embeddings.py`, `lyrics_embeddings.py`, `enrichment_embeddings.py`
- [UI] "Analyse library": the sonic pass (segments + features) on every tier, the instrument pass after it while "Recognise instruments" is on, then the text encoders — `POST /api/settings/library/enrich`, `/enrich/cancel`; `embeddings.py: sonic_pass`; `audio_analysis.py: instrument_pass`
- [UI] "Recognise instruments": the owner's switch for the instrument pass and the tagging of streams, on by default for Curator and Standard, off for Lite, with this machine's estimate of what is left — `PUT /api/settings/library/instruments`; `analysis_pace.py: estimate`
- [auto] Last.fm per artist: bio, top 30 tags, listeners, up to 20 similar artists (engaged artists only); genre descriptions — `lastfm.py: enrich_artist`, `backfill_similar`, `enrich_genre`
- [auto][CLI] Similar artists computed on the node (since 2026-12-09, ARTIST-KIN-1): for an owned artist its neighbours in the library (sound, MusicBrainz tags, language, era, mood) and those not in it (MusicBrainz genres, era, language), and the stated links (recorded with, member, plays songs by, played together), each with the reason its tile names; a not-owned artist's on its page's first open; Last.fm's list only where ours has no ranked row — `artist_kin.py: run_round`, `KIN_SQL`; `cli.py artist-kin`
- [auto] Gender: MusicBrainz's word — a person's gender, a group's singers' voice (since 2026-12-10) — else the bio's she/he; vocalist from the bio — `mb_artist_word`, `mb_artist_voice` (001), `lastfm.py: _update_artist_gender`, `_update_artist_is_vocalist`
- [UI] An album page shows a description where one exists; today they come with the cold-start picks and travel in a share file — nothing fetches or writes a new one — `routers/albums.py: _album_description`; `seed_import.py: apply_seed`
- [UI] Last.fm listening history import: walk, resume, sync, remove imported — `lastfm_history.py: start`, `remove_imported`; `POST /api/profile/lastfm/history/sync`, `/remove`
- [UI] ListenBrainz account (since 2026-12-05): connect by the user token (pasted through the credential box, checked with ListenBrainz), replace it, disconnect; each said as a change report — `PUT`/`DELETE /api/profile/listenbrainz`; `listenbrainz_auth.py`
- [UI] ListenBrainz listening history import: the whole history once through ListenBrainz's export (its status asked on ListenBrainz's schedule, a restart resuming the same export), later listens by `/listens`, sync, remove imported — `listenbrainz_history.py: start`, `remove_imported`; `POST /api/profile/listenbrainz/history/sync`, `/remove`
- [auto] Imported scrobbles and listens are placed on canonical tracks and become listens (`source = 'lastfm'` or `'listenbrainz'`); a ListenBrainz recording MBID places one only on a track here that carries it — `canon/scrobbles.py: run_pass`, `_bind_by_recording`
- [auto] ListenBrainz listen counts rank popular tracks and the popularity sort — `routers/artists.py: get_artist`
- [UI] Background enrichment loop: lyrics (only under Lyrics for the whole library) → bios → genre descriptions → similars → text, lyrics, bio embeddings → canon → discography; one switch — `background_enrichment.py: _NETWORK_STEPS`, `_LOCAL_MODEL_STEPS`; `PUT /api/settings/sync`
- [UI][AI] Offline databases: MusicBrainz dump (7.5 GB archive, 21 GB of tables) and ListenBrainz statistics (22 GB archive, 2 GB of tables); download, update, delete, automatic update — `POST /api/settings/{musicbrainz|listenbrainz}/update`, `/delete`; `mb_dump_load.py: TABLES_GB`; `lb_dump_load.py`
- [UI] Artist page: albums with five sorts (release year, time listened, popularity, recently added, A–Z), Missing albums, top 5 popular tracks, similar artists — `discography.py: ALBUM_SORT_EXPR`; `PUT /api/settings/albums-sort`
- [UI] Missing albums: MusicBrainz albums and EPs the owner lacks, without compilations, live, remix, DJ-mix, demo — `discography.py: _ALLOWED_PRIMARY`, `_DISQUALIFYING_SECONDARY`
- [UI] Genre page: description, popular tracks, the first 60 artists with the count of all; See all brings the rest — `GET /api/genres/{genre_id}`, `/{genre_id}/artists`

## 3. Search and discovery

- [UI][AI] One search engine, four result blocks (artists, albums, tracks, genres) — `GET /api/discovery/search?target=`; `discovery_engine.py: TOOLS`
- [UI] Scopes: names and titles (trigram, cross-script), artist bios, sound (text → audio), lyrics — `discovery_engine.py: TOOLS["text"]`, `["bio"]`, `["sound"]`, `["lyrics"]`
- [UI] Filters: BPM range, key, mode, vocalist, gender, danceable, energy, instruments, genre, artist, and since 2026-11-17 the release-year range and the quality tier — `routers/discovery.py: discovery_search`, `_engine_filters`; `sql_queries.YEAR_GATE`, `QUALITY_GATE`
- [UI] "Similar to now playing" as a filter that composes with the others — `discovery_engine.py: TOOLS["seed"]`, `_SEED_SCORE`
- [API][AI] Corpus `owned | phantom | all`; the Web UI never sends it, so its searches run on `all`, owned first at equal relevance — `discovery_engine.py: _corpus_clause`, `_TIE_BREAK`
- [UI] Paging: artists and albums scroll along their row, tracks by "Show more", genres unpaged — `routers/discovery.py: discovery_search` (`limit`, `offset`)
- [UI] MusicBrainz scope: search the whole catalogue, a tap mints the artist's discography as phantoms — `GET /api/discovery/mb-search`, `POST /api/discovery/mb-mint`
- [auto] A non-ASCII sound query is translated to English on the node (MADLAD-400, CTranslate2 int8, CPU); never on Lite — `translation.py: QueryTranslator`; `hardware_profile.py: translation_available`
- [UI] "Shuffle your library": an endless mosaic of random owned albums — a way to browse, not a queue mode — `GET /api/discovery/shuffle`
- [UI] Similar tracks on Now Playing (7 rows, owned and phantom mixed); tap plays, "+" queues — `GET /api/player/similar/{track_uuid}`; `track_similarity.py: similar_tracks`
- [AI] Play similar: a fixed list from the same scorer replaces the queue — `POST /api/player/play-similar`
- [UI] Radio: a station from the track that is playing; batches of 10 seeded from the track playing at refill time, no track twice in a station; streamed tracks (at most 4, each played whole, never a 30 s excerpt) only while the owner's switch "Radio and Play similar" (`radio.streamed`, Beyond your library; off by default since 2026-11-22) is on, which Play similar follows too — `POST /api/player/radio/start`, `/radio/stop`; `routers/player.py: _radio_build_batch`, `_radio_played`; `playback/manager.py: set_radio_mode`
- [UI] Similar albums shelf on owned and phantom album pages — `GET /api/albums/{album_id}/similar`; `album_similarity.py: compute_similar`
- [UI] Home: Favourite artists (listening time, 90-day decay), Recommendations (nearest in sound to the last 60 days of listening, rebuilt when a listen lands), New in my collection, Listening history — `routers/home.py: get_favourite_artists`, `_rank_recommendations`, `get_new_in_library`, `get_listening_history`
- [UI] A past listening session can be played or queued again: the only restorable list — `POST /api/player/play-session`, `/queue-session`; it shows where its listen stopped (a blue dot, the track and its second; since 2026-11-25) and Resume plays it from there, a tap moving the dot — `session_tracks.stop_seconds`; `playback/tracker.py: stop_in`
- [UI] An album from the chosen track: "▶ From here" in a row's "+" bar on the album page queues the whole album and starts at that track — `start_track_id` on `POST /api/player/play-tracks`, `/play-entities`, `/play-phantom-album`
- [UI][AI] Previous restarts the track past its first 3 s, else goes to the track before — every output, the lock screen and the assistant alike — `playback/manager.py: PlaybackManager.previous`
- [UI][AI] At the queue's ends a step sends nothing (since 2026-12-15, B-464): Next on the last track the output holds or will hold leaves it playing, the assistant saying the queue ends there; Previous on the first track restarts it past its first 3 s; within them HQPlayer stays as it is (the assistant saying the queue starts there), and a renderer, the browser and the built-in player restart it. The status says where the queue ends (`at_end`, never in radio, which refills ahead), and Now Playing's and the mini player's Next are dimmed by it, the lock screen's Next gone with it — `playback/base.py: PlayerBackend.beside`; `playback/manager.py: _at_end`; `static/app-shell.js`, `static/player.js: nextAt`
- [UI][AI] Lyrics are searchable by meaning (BGE-M3 over lyric chunks, the node's own and peers' sealed vectors, over a halfvec HNSW index) — `discovery_engine.py: TOOLS["lyrics"]`; `mcp/assistant_server.py: search_lyrics`

## 4. Beyond your library

- [auto] Phantoms are minted from MusicBrainz discographies, Last.fm similar artists, the MusicBrainz search and the cold-start picks — `discography.py: sync_artist_discography`; `lastfm.py: _store_similar_artists`; `mb_discovery.py: mint`; `seed_import.py: apply_seed`
- [UI] The layer is the owner's switch ("Discover new"); removal is one explicit, confirmed action — `PUT /api/settings/phantoms`; `POST /api/settings/phantoms/prune`
- [UI] Where it shows is a switch per place (since 2026-12-13): Home's Favourite artists and Recommendations, Now Playing's Similar tracks, the artist page's Similar artists, Missing albums and Popular tracks, the album page's Similar albums, the genre page's artists, Discovery's search and MusicBrainz, Radio and Play similar, the assistant; off, the place lists owned music, filled from the library, and Discover new off is every place off — `PUT /api/settings/phantoms` (`places`); `GET /api/settings/phantoms/places`; `routers/settings.py: phantom_places`, `phantoms_shown`
- [UI] A phantom album or track plays and queues like an owned one — `POST /api/player/play-phantom-album`, `/play-phantom-track`, `/queue-phantom-album`, `/queue-phantom-track`
- [auto] Core ships two providers: the demo channel — a provider whose manifest carries `demo_limited`, governed by the demo policy in the next line — and the catalogue's 30 s excerpt — `streaming/service.py: init`; `streaming/base.py: ProviderManifest` (`demo_limited`); `streaming/deezer_preview.py: DeezerPreviewProvider`
- [auto] Demo policy: a track streams in full from the demo channel once (spent past 90 %), then as the excerpt; no setting turns it off — `streaming/demo.py: CONSUMED_FRACTION`, `consumed`, `link_admissible`
- [auto] An excerpt is never analysed and never a listen or a scrobble — `streaming/enrichment.py: PreviewEnricher`; `playback/tracker.py` (`item.excerpt`)
- [auto] A bring-your-own provider is a module the owner installs; core discovers it and knows nothing else about it; lossless providers are asked before lossy ones — `streaming/loader.py: load_external_providers`; `streaming/service.py: providers_preferred`
- [UI] A provider may step aside by its own word — an account that can no longer serve what the provider is for: it stays registered and is not asked, its notice carries the module's words and a Check again — `streaming/base.py: SteppedAside`, `StreamProvider.stepped_aside`; `streaming/service.py: providers_aside`; `routers/settings.py: post_stream_provider_check`
- [auto] Each track resolves to a fallback chain of providers, cached for an hour — `routers/player.py: _resolve_waterfall`, `_CHAIN_TTL_S`
- [auto] Streamed audio is analysed like a file and signed against the stream's own fingerprint, when the catalogue length confirms the recording — `streaming/enrichment.py`
- [UI] Badges: Demo on the album, 30s on an excerpt row, the streamed quality — `GET /api/player/phantom-availability/{album_id}`
- [UI] Buy: the album's or the artist's Bandcamp page, from MusicBrainz relations — `routers/albums.py: _buy_link`
- [auto] A streamed listen is tracked and scrobbled like an owned one — `playback/tracker.py`

## 5. Playback

- [auto] One canonical queue on the node; an output renders it or mirrors it — `playback/queue.py: CanonicalQueue`; `GET /api/player/playlist`
- [UI] Play replaces the queue (a track, an album, a session); "+" adds Next or End, placed by the server — `POST /api/player/play-track`, `/play-tracks`, `/play-album`, `/queue-tracks` (`position`), `/play-entities`, `/queue-entities`
- [auto] Every replace archives the previous queue as a listening session (origin album, track, radio or mix) — `playback/sessions.py: rotate_session`, `_SESSION_ORIGINS`
- [UI] Queue sheet: jump, play/pause on the playing row, long press to restart a row, drag to reorder, remove — `POST /api/player/jump`, `/reorder`, `/remove`
- [UI] Transport: play/pause, previous, next, seek on the progress bar; no stop button (the route exists) — `POST /api/player/play`, `/pause`, `/previous`, `/next`, `/seek`, `/stop`
- [API] Volume routes exist for every output; the only volume control in the Web UI is ±1 dB on the HQPlayer screen — `POST /api/player/volume`, `/volume/up`, `/volume/down`
- [auto] Switching the output keeps the queue and the place in it: the new output takes the track at the second the old one was at, and plays on when the old one played (a play press through the play gate) or holds it paused; HQPlayer, and the browser until the tab that chose it claims it, hold it as a resume spot ("Stopped at … — Play resumes here"), and one HQPlayer found playing at the attach keeps its own place; the listen in progress goes on across the switch (`tracker.carry_listen`) — `PlaybackManager.spot`, `PlayerBackend.resume_at`; `routers/settings.py: put_output_prefs`. Each slot is re-read for the new output, and a copy it cannot open is streamed — `playback/substitute.py`; `QueueItem.play`
- [auto] The queue survives a restart under every output, at rest unless HQPlayer plays it on — HQPlayer's own files among it since 2026-12-10 — and where its listen stopped with it (B-353); a stop kept while HQPlayer still sounded is dropped when HQPlayer's first word after the start, or after its return from out of reach, is not a slot of ours playing — a slot of ours paused is the stop there, and a return HQPlayer says it restarted at keeps it unless it shows another controller's play (B-355, B-356) — `playback/manager.py: _persist_queue`, `playback/tracker.py: heard_before`
- [auto] A queued file that leaves the library (a rescan's prune, a superseded CUE image) moves its slot to a live copy of the track, else to the track itself, streamed; a queued file of a copy that is away moves to a present copy of the track, else keeps its file as its origin and streams (since 2026-11-09; a stream since 2026-11-24, before it the slot opened the missing file); a queued file under a music folder that does not answer — its disk pulled, its root not mounted — streams likewise, or waits where this node streams nothing, and is its file again when the folder is back (since 2026-11-24: `scanner.gone_prefixes`, `PlaybackManager.reach_changed`, the routes' 409 `not_here`); a queued file held at an HQPlayer whose path its library no longer lists takes that HQPlayer's other copy of the track, else a rip here, else the track (since 2026-12-10, B-357); the persisted queue is re-bound on restore — `playback/manager.py: rebind_files`, woken by the `media_files` and `hqp_library_files` delete triggers (`032_files_removed_notify.sql`, `103_hqp_files_removed_notify.sql`), a Rescan that sets a copy aside and an import while copies are away; `playback/queue.py: rebind_origins`
- [auto] Status reaches every tab over one event stream — `GET /api/events`
- [auto] Listens are recorded per track identity; Last.fm scrobble after half the track or 4 minutes — `playback/tracker.py: _SCROBBLE_MIN_SECONDS`
- [UI] ListenBrainz submission at the same point, with now-playing at a listen's start, behind the person's switch (off by default): an outbox sent on events, MBIDs and the length with it — `listenbrainz_submit.py: queue`, `drain`; `PUT /api/profile/listenbrainz/submit`
- [auto] Lock-screen metadata and play, pause, previous, next (none at the queue's end) — browser output only — `static/player.js: _mediaSession`, `nextAt`

| Output | Gapless | Seek | Volume | Exclusive mode | Formats and transcoding | How it is found |
|---|---|---|---|---|---|---|
| **HQPlayer** `playback/hqp_backend.py` | yes (declared) | yes | dB | — | HQPlayer opens what it is handed: a `file://` path on this machine, a stream from the media proxy anywhere else; `.m4a` is transcoded to FLAC, a CUE slice is a cached FLAC cut; never lossy (`streaming/local.py: TRANSCODE_FORMATS`) | network scan — `<discover/>` on UDP 4321 (`hqp_library.py: discover`) — or Add device by address |
| **Local device** `playback/local/backend.py` | yes (declared); seamless at equal rate and channels, a short gap when they change | yes | percent, 100 = untouched samples | yes — WASAPI exclusive | ffmpeg decode to PCM; no DSD, no resampling; never lossy (`playback/local/engine.py`) | PortAudio devices over WASAPI, ASIO, Core Audio (`playback/local/devices.py: _HOSTAPIS`); a natively run node only |
| **DLNA** `playback/dlna_backend.py` | no (declared); the next track is armed with `SetNextAVTransportURI` and a renderer's own gapless advance is followed | yes | percent | — | the original bytes where the renderer's sink list names the format, under any of its spellings; else a FLAC of the whole file (DSD as 24-bit / 88.2 kHz PCM), failing that Opus 192k; Opus 192k / 96k by choice where the list names Ogg; a list that says nothing gets the choice as made; a CUE slice is a FLAC cut (`playback/dlna_backend.py: _tier`, `streaming/transcode.py: flac_path_for_file`) | unicast SSDP sweep of the LAN (`routers/player.py: _unicast_sweep`), or Add device by address, which keeps the renderer listed |
| **Browser** `playback/browser_backend.py` | no (declared) | yes | percent | — | the original bytes over a signed URL, the browser decodes what it can (`routers/media.py`); Opus 192k / 96k by choice | "This device": the tab that selects it becomes the renderer, a newer tab displaces it |

- [UI] Output picker: rescan, Add device by address (HQPlayer probed first), forget a device, exclusive-mode toggle, output quality; one row per renderer (its UDN), where the last scan reached it, every other address it was pinned or chosen at kept as a fallback; every renderer chosen as the output kept with the ones added by address (`output.dlna_pinned`) and listed at once after a restart, each asked directly at the scan's start and its answer told mid-scan (`running.kept`), a change of the kept ones told to every open picker (`listed`), gone only by its Forget (since 2026-12-10, B-369: `_look_kept`, migration step `dlna_kept_v1`), which asks in the row's place with the chat row's confirm bar (Cancel where the × was), the forgotten row held still in its place for the visit (since 2026-12-11, B-370: `_forgetRenderer`; the Undo toast and `/outputs/dlna/restore` removed); the scan's course and end said in place (since 2026-12-01: its phase and the addresses asked of the total among the Library's words as `outputs` and in GET `/outputs`'s `scan`, `routers/player.py: scan_said`, `_ScanCourse`), every address a renderer is remembered at asked directly, and a renderer or a registered HQPlayer the last scan did not reach listed, dimmed, not answering now; the renderer or HQPlayer already driven, picked again, stays as it is — `POST /api/player/outputs/scan`, `/outputs/add`, `/outputs/dlna/remove`; `PUT /api/settings/output`; `routers/player.py: _dlna_rows`
- [auto] A renderer that moved networks (a phone from Wi-Fi to a tunnel and back) is attached again where it answers: at once when a scan reaches it there, else by the next Play; meanwhile a toast says "Connecting to ‹renderer›…" (since 2026-11-14; on Now Playing before), and the track resumes at its second — `PlaybackManager.renderer_reached`, `ensure_active`; `playback/dlna_backend.py: _create_device`
- [UI] Output quality for DLNA and the browser: Lossless, Opus 192k, Opus 96k; applies from the next track — `streaming/transcode.py: OPUS_BITRATES`
- [auto] A seek in an Opus stream is the renderer's own Seek where it seeks one (seen to, and remembered per renderer), else the stream loads again from the second — `playback/dlna_backend.py: seek`, `_seeks_opus_to`, `_remember_opus_seek`

## 6. HQPlayer

Controlled:

- [UI][AI] Transport, through the mirrored queue — the assistants' too, through the backend's routes — `playback/hqp_backend.py: HqpBackend`; `hqplayer_client.py: play`, `pause`, `stop`, `next`, `previous`, `seek`, `select_track`; `routers/player.py: _transport`
- [UI] Mode (PCM / SDM), rate, dither / modulator, matrix profile — `POST /api/hqplayer/config` (`ConfigRequest`)
- [UI][AI] The filter of HQPlayer's 1x slot (44.1 and 48 kHz sources), of its Nx slot (88.2 kHz and above) or of both; a favourite, and the assistant told no slot, set the slot in use — the playing track's, else the one Play would start, both with an empty queue — and the assistant says which slot it set (since 2026-12-05, B-264) — `POST /api/hqplayer/filter` (`FilterRequest`, `routers/hqplayer.py: set_filter`); `hqplayer_set_filter(filter_name, slot)`
- [AI] Shaper and matrix profile by name, by the screen's own path — `mcp/assistant_server.py: hqplayer_set_shaper`, `hqplayer_set_matrix_profile` → `POST /api/hqplayer/config`
- [UI][AI] Volume: ±1 dB steps in the Web UI within HQPlayer's `VolumeRange`, steps and an exact level for the assistant; a volume HQPlayer holds fixed (Direct SDM) rests the buttons with the reason, and a step it refuses is told under the row in its words — `POST /api/hqplayer/volume`; `hqplayer_set_volume`
- [UI] Favourite filters: starred in the filter picker, one tap to set the slot in use, the chip lit while both slots hold its filter — `POST /api/hqplayer/favorites/filter`
- [AI] Convolution on and off — the assistant only, no control in the Web UI — `hqplayer_set_convolution` → `POST /api/hqplayer/config`
- [AI] Parametric-EQ preset written as a Room EQ Wizard file the owner loads into the Matrix Processor — `generate_eq_preset`; `eq_generator.py: save_eq_preset`; `GET /api/eq/presets`, `/download/{filename}`
- [auto] A DSP change waits out the build HQPlayer answers nothing in, refusing what someone sends meanwhile (409) while background work (a stream's landing at the horizon, a re-bind, an output switch's Stop, a start that met the build) waits for its end — a person's queue edit meanwhile is refused as busy, and resumes the entry of the queue it played only if HQPlayer came back stopped (another controller's entry gets nothing; on a playlist that is no mirror the resume is a start of a play press) — `playback/hqp_backend.py: change_dsp`; `playback/hqp_link.py: BuildWatch`, `through`
- [UI][AI] A start under way: from a play intent, or HQPlayer's own advance, until HQPlayer sounds the entry, the status says `starting`, the transport button of Now Playing and the mini player spins and takes no tap, and a Play or a tap of that track sends HQPlayer nothing more — `playback/hqp_backend.py: _start_under_way`, `_starts_already`; `static/app-shell.js: transportBusy`
- [UI][AI] The play press: Play, a tap, Next or Previous on a playlist that is no mirror hand HQPlayer the queue again in the background — the route answers at once with the track it will start (`starts`), the status says "HQPlayer is taking the queue again", and the newest of the play intents made meanwhile is the one that starts — `playback/hqp_backend.py: _press`, `pressing`; `routers/player.py: _transport`, `jump`
- [auto] One link per HQPlayer: one request at a time on one connection, whoever asks; what was left for later is dropped once a newer intent supersedes it; another HQPlayer retires the old link; the node stop lets everything waiting on HQPlayer go at once — `playback/hqp_link.py: HqpLink`, `SUPERSEDED_BY`, `choose`, `close_all`
- [auto] A queue edit HQPlayer could not take — an add it left unanswered, an HQPlayer gone — lands in the queue all the same, the mirror marked lost, and HQPlayer gets the queue back once it answers again (what lies behind the entry it reads, or the whole queue) — `playback/hqp_backend.py: queue_append`, `lose_mirror`, `_reconverge`
- [UI][auto] A streamed track takes its place in the queue at the tap (since 2026-11-22); HQPlayer holds the queue up to its horizon — the first slot still on its way — each landing there is an add at the playlist's end, an HQPlayer that plays out the last slot it holds waits on the horizon (Now Playing "loading"), and an owned m4a or a CUE slice not cut yet waits there the same way, prepared in the queue's order — `playback/hqp_backend.py: _horizon`, `_extend_horizon`, `_at_horizon`; `playback/substitute.py: Lane`
- [UI][auto] A slot the HQPlayer driven cannot open — one whose stream failed, one it refused while it took the rest — stays in the queue as a gap (a file of another HQPlayer's library, or one that left the library, streams there since 2026-11-22), faded in the queue sheet with why on a line of its own (a tap says the output's words), never handed to it; the queue is the same on every output, and a copy that came back is handed over at the next mirroring — `playback/hqp_backend.py: gap`, `_Layout`, `Entry`; `GET /api/player/playlist` (`gap`), `POST /api/player/jump` (`refusal`)
- [UI] Found on the network by its own discovery datagram; every HQPlayer the owner picked is kept, aliases of this machine are one — `hqp_library.py: discover`, `register`, `address_key`
- [auto] On this machine it is handed paths, anywhere else streams; nothing to configure — `playback/hqp_backend.py: _stream_mode`
- [UI][CLI] Library import: an HQPlayer on another machine lists its library (`<LibraryGet/>`), which joins the catalogue as album variants; first import previewed, then sync, rescan, forget, cancel; re-synced when its hash moved — `hqp_library.py: sync`, `forget_missing`, `request_sync`; `POST /api/settings/library/hqp-sync`, `/hqp-rescan`, `/hqp-forget`, `/hqp-sync/cancel`
- [auto] An entry HQPlayer plays that is not in the queue (its own window, another controller) is external playback from its first tick, and nothing is tracked against it; the playlist canary only marks and logs the drift — `playback/hqp_backend.py: _playing`, `_judge_mirror`
- [UI][API] A benchmark run cut short whose put-back the owner's own change superseded: one notice, and a line on the HQPlayer screen, naming what still holds the run's test values (now → before the run) and a volume left at the bottom of the range for the owner to raise — until they changed it all, or a new run opened its row; in another mode, the knobs the measured mode still keeps, by its name — `playback/hqp_benchmark.py: left_notice`, `left_on`; `hqplayer.run_left`
- [UI][API] A benchmark run HQPlayer went away under (it closed, reset or refused the connection), put back whole once it answered again showing what a box that just booted shows — stopped, reading no other controller's entry (else it is judged as any run cut short), with one notice that Sautium lost the connection to HQPlayer during the run of that date and the settings from before it were put back — its volume lowered when it came back louder than the owner's, raised only from the run's own level, else left and said with its level — gone once seen or when a new run opened its row — `playback/hqp_benchmark.py: restored_notice`; `hqplayer.run_restored`
- [UI][API] A benchmark run whose put-back, or its own end, could not read or set back the mode it measured — HQPlayer busy, or at rest and not letting it: one notice that the settings of that mode are not checked yet, until they are judged at HQPlayer's nearest rest or a new run's start, before that run reads the owner's selection; and while a check leaves HQPlayer in that mode, one notice naming where it was found, until it is back there — `playback/hqp_benchmark.py: unchecked_notice`, `stayed_notice`, `check_measured`; `hqplayer.run_unchecked`, `hqplayer.run_stayed`
- [UI][API] Benchmark: muted test noise through the settings of the current mode that no listen or earlier run measured (the other mode on request), the owner's own setting first and last, each modulator (PCM: filter) climbing from DSD256 (PCM: 8×) while it keeps up and stepping down at once where it does not (a rate a neighbouring rate answers for is not measured), the filters held back while the owner's own setting does not keep up, each source at its own rate family, a combination HQPlayer stops at Play recorded as refused, a setting whose build keeps HQPlayer silent is waited out and measured with its start time, one still building after 10 minutes recorded as never started — while HQPlayer answers, only once a setting that started earlier in the run starts again (neither asked again); the output lent for the run and everything put back — `playback/hqp_benchmark.py`; `GET`/`POST /api/hqplayer/benchmark`, `/benchmark/cancel`
- [UI] CUDA offload of an HQPlayer on another machine, said once (one here is read from its settings) — `PUT /api/hqplayer/cuda`

Read-only:

- [UI][AI] Product, version, platform, engine, the lists of modes, filters, shapers and rates, the DSP speed factor — `GET /api/hqplayer/state`; `hqplayer_client.py: get_info`, `get_state`
- [UI][API] Why a play did not play: every play intent on the HQPlayer output traced (what the slot was handed as, every command with HQPlayer's own answer, ten seconds of status, the start heard on HQPlayer's meter stream, the media proxy's requests for that file) and judged — unreachable, played, too slow, another controller, a media-server error, never fetched, refused, not played; a toast that stays until closed or resolved, with its Why? (since 2026-11-14; a tag on Now Playing before) and, for a refused rate combination, "HQPlayer settings" opening the picker to change, the HQPlayer screen's Diagnostics, the `hqplayer.failing` notice after three alike; HQPlayer's own log read on demand (a Desktop's file on this machine, an Embedded box's `/log` page) — `playback/hqp_diagnostics.py`; `GET /api/player/diagnostics/hqplayer`, `/{attempt_id}`, `/log`
- [UI][AI] A refused DSP change or command quoted in HQPlayer's own words — `hqplayer_client.py: HQPlayerClient.refusal`, `last_errors`; `POST /api/hqplayer/config` (`failed`)
- [auto] DSP samples: every listen leaves HQPlayer's processing speed for what it runs, keyed by build, setting and source, with a rollup per key — `playback/hqp_load.py: Sampler`, `write`
- [UI] How each filter, modulator and rate runs on this HQPlayer, as a mark in its picker (ok / tight / too slow, the speed, never a guess) — `GET /api/hqplayer/state?dsp=1` (`headroom`); `playback/hqp_load.py: headroom`
- [UI] The peak meter for setting gain: the true peak per channel at HQPlayer's volume and adaptive gain, before its limiter — rebuilt by the node from the source HQPlayer streams on its meter port — on an analog needle in a sheet opened from the Volume row of the HQPlayer screen, with its own ±1 dB, OVER, Max and HQPlayer's Limited count; HQPlayer's meter port is open only while a page shows the sheet or a play's start window wants it (the diagnostics hear the start on it) — `playback/hqp_meter.py`; `PUT /api/hqplayer/meter`; `meter` messages on `/api/events`; `limited` on the player status

Not implemented — searched over `backend desktop mcp`, only the definitions match:

- `hqplayer_client.py: get_inputs`, `set_repeat`, `set_random`, `forward`, `backward`, `volume_mute` have no caller: no route, tool or control (`grep -rn 'set_repeat\|set_random\|get_inputs\|volume_mute'`)
- No `set_input`, no output-device or NAA switching, no controller hand-off (`grep -n 'set_input\|set_output' hqplayer_client.py` → 0)

## 7. Assistant and MCP tools

- [UI] Two selectable agents, Claude Code and OpenAI Codex, each driving the same MCP servers; API providers (Anthropic, OpenAI, an OpenAI-compatible endpoint) as the alternative; the AI screen offers a CLI agent only where the install carries its CLI or the launcher can install it — the CPU image (the Pi's, the Mac's) carries both or neither, by its `ASSISTANT_CLI` variant (both since 2026-12-01; Claude Code alone before) — and a pick restored from another node's settings says why it is not there (since 2026-11-30) — `claude_code_runner.py`; `codex_runner.py`; `providers/__init__.py: _init_providers`, `carried`
- **48 MCP tools** — `mcp/assistant_server.py`: 42 functions (`grep -c '^@mcp.tool'` → 42) and the six rows of `hqp_assistant.TOOLS`, registered from that table:

| Area | Tools |
|---|---|
| Search (7) | `search_tracks`, `search_similar`, `search_semantic`, `search_lyrics`, `search_artists`, `search_albums`, `search_genres` |
| Catalogue and player (3) | `get_track_info`, `get_lyrics`, `get_player_state` |
| MusicBrainz and dumps (5) | `mb_resolve`, `mb_dump_status`, `mb_dump_download`, `lb_dump_status`, `lb_dump_download` |
| Playback on the chosen output (6) | `play_track`, `play_album`, `play_similar`, `play_all`, `build_playlist`, `add_to_queue` |
| HQPlayer transport (9) | `hqplayer_play`, `_pause`, `_stop`, `_next`, `_previous`, `_get_status`, `_volume_up`, `_volume_down`, `_set_volume` |
| HQPlayer DSP (8) | `hqplayer_get_settings`, `_get_dsp_state`, `_set_filter`, `_set_shaper`, `_set_convolution`, `_list_matrix_profiles`, `_get_matrix_profile`, `_set_matrix_profile` |
| HQPlayer filters and modulators (6) | `hqplayer_filter_facts`, `_compare`, `_differs_only_in`, `_ab_pair`, `_host_fit`, `_atlas_link` |
| EQ (1) | `generate_eq_preset` |
| Gear (3) | `gear_advisor_report`, `gear_system_report`, `gear_add_candidate` |

- [auto] A second, read-only PostgreSQL MCP server gives the agent the database. It, the assistant's own server and the API providers' `execute_query` log in as a role that reads the catalogue and nothing else — no settings, keys, conversations, friends or P2P ledgers — writes no table and creates nothing, on the launcher and on Docker; the backend ends the role's sessions when the agents' turns are over and at every start, and cancels `execute_query` at its deadline — `desktop/db_init.py: ASSISTANT_READS`; `desktop/config_manager.py: mcp_servers`, `generate_mcp_config`; `claude_code_runner.py: write_docker_mcp_config`, `library_turn`
- [auto] The API providers get 41 tools of their own, `execute_query` among them — `tools/definitions.py`
- [auto] Play tools take track UUIDs, so a phantom plays through them; `build_playlist` assembles a queue without starting it — `mcp/assistant_server.py: play_all`, `build_playlist`
- [auto] The `hqplayer_*` tools refuse while another output is selected and while the benchmark holds HQPlayer; a transport or DSP tool also while its link refuses people — a build, one it did not finish, a silence — in the link's own words, and a reading tool that asks HQPlayer while HQPlayer builds (one that reads the state route also through a build it did not finish). They read HQPlayer and command it through the backend's routes, so the MCP server keeps no connection of its own — `mcp/assistant_server.py: _hqp_gate`, `_hqp_state`, `_hqp_transport`; the six filter and modulator tools through one route of their own, which refuses while HQPlayer builds and reads on through a silence or a build it did not finish — `routers/hqplayer.py: _assistant_read`
- [auto] The six filter and modulator tools say what HQPlayer lists and what Sautium published of its measurements (the shipped atlas file, an entry once its release has a date — never the node's own copy), side by side and never ranked, and how each runs on this HQPlayer as measured here; both surfaces call one route — `hqp_assistant.py`; `routers/hqplayer.py: assistant`
- [UI] Chat: sessions, a streamed reply that survives a dropped connection, tiles and track rows in replies that open and play — `POST /api/chat/sessions/{id}/messages`, `GET …/stream`; `static/app-shell.js` (blocks `artist`, `album`, `tracks`)
- [auto] The assistant asks what is playing — the selected output, the track, a page of the queue — with `get_player_state`, whose names and titles come marked as data; no prompt carries them (since 2026-11-19). It is not told which screen is open — `assistant_queries.py: player_state`; `outside_text.py`
- [auto] A turn is capped at 150 s. A Claude Code turn may use the assistant's own MCP servers and nothing else: no built-in tool exists, the user's own servers and connectors never load, and a tool outside that list is refused — `claude_code_runner.py: _tool_flags`. A Codex turn runs in a read-only sandbox with approvals refused, only the assistant's servers pre-approved, its shell and web tools off — `codex_runner.py: _base_flags`, `_DISABLED_FEATURES`
- [auto] Chat titles, mix names and the AI canon tier are text in, text out: Claude Code and the API providers offer the model no tool; Codex offers no MCP server, shell or web, and keeps only the tools its harness cannot drop, inside its read-only sandbox; the canon tier never runs on Codex. A Claude Code call carries the data in its system prompt, where the CLI reads no file it names; every Claude Code call reads its system prompt from a file and a chat turn's message from stdin, so no variable text rides the command line (since 2026-11-19; Windows caps it at 32,767 characters, which the prompt alone had passed). A mix is named only by the provider the owner picked, so with no pick it stays "Mix" — `providers/__init__.py: complete_text`; `claude_code_runner.py: call_claude_code`; `routers/chat.py: picked_provider`
- [UI][L] Agent sign-in without a console, from the Web UI or the wizard — `desktop/agent_login.py: AgentLogin`; `POST /api/settings/ai/claude/signin`, `/ai/codex/signin`

## 8. Gear advisor

- [UI] The audio chain: add by brand and model with autocomplete, 15 categories, statuses own / want / sell / previously owned, notes — `POST /api/profile/gear`; `routers/profile.py: VALID_STATUSES`; `GET /api/gear-models/search`
- [auto] A new model is researched by the agent with web search: specs, technologies, measured caveats, community praise and criticism — `gear_research_worker.py: _persist_specs`, `_persist_caveats`, `_persist_sentiment`
- [UI] A failed research never retries by itself; Retry and Refresh are the owner's — `POST /api/gear-models/{id}/retry-research`
- [L] Measurement registries: AutoEq headphone responses reduced to five band deviations, spinorama loudspeaker scores; refreshed by the launcher's update check — `gear_registry.py: import_autoeq`, `import_spinorama`; `POST /api/gear-models/registry/refresh`
- [UI][AI] System analysis, a pair matrix: headphone out → transducer (SPL headroom, damping, driver ceiling), line out → line in (bridging, level, gain staging), amp → speakers (headroom, load, damping), cartridge → phono stage, cartridge → tonearm — `gear_pairs.py: _pair_hp_transducer`, `_pair_line`, `_pair_speaker`, `_pair_phono`, `_pair_tonearm`; `GET /api/profile/gear/system`
- [auto] Community synergy researched per pair and shown beside the checks, never deciding the verdict — `gear_research_worker.py: research_pair`
- [UI][AI] Upgrade advisor: where owned electronics have measurably plateaued, candidates by price with what each improves; no merged score — `gear_advisor.py: _plateau_diagnosis`, `_candidates`; `GET /api/profile/gear/advisor`
- [UI] A registry entry becomes a "want" in one tap — `POST /api/profile/gear/registry/{entry_id}/want`

## 9. Network, identity, chat, sync, backup

- [auto] Identity is derived from its pair: username + NFKC(password) → Argon2id (t=8000, 128 MiB) → Ed25519, once, in the background — the account exists before its key, signed into by its sign-in hash; the same pair gives the same node anywhere — `desktop/node_identity.py: derive_seed`; `desktop/identity_birth.py`
- [UI] An identity moves as its identity file (the key, its certificate and proof, the retired keys; an optional passphrase), by the machine's own hands — Settings › Export/Import identity…; `./sautium identity export|import`; `desktop/identity_file.py`
- [UI] Changing the name or password is a new key; the retired one signs the notice friends re-key on — `POST /api/auth/change-identity`; `desktop/node_identity.py: rotate_identity`
- [auto] Identity certificate from the Worker, by proof of work or by email; the proof is mined in the background — `desktop/p2p/birth_cert.py: ask_certificate`; `desktop/p2p/identity_pow.py: pow_mine`
- [UI] Email verification, optional — `POST /api/p2p/email/send-code`, `/verify-code`
- [auto] Peers are found on the BitTorrent DHT, on the LAN (the launcher, and a Docker node on the host's network) and through the Worker's directory — `desktop/p2p/dht_service.py: DHTService`; `desktop/p2p/lan_discovery.py`; `desktop/p2p/node_hints.py`
- [auto][CLI] The router maps the peer port by UPnP (the launcher, and a Docker node on the host's network); PCP only from the command line — `desktop/p2p/upnp_service.py`; `desktop/portmap.py` (`map --pcp`)
- [auto] A node nobody can reach holds wake streams to relays; any reachable node can be a relay — `desktop/p2p/chat_client.py: _peer_relay_manager` (both runtimes); `GET /api/relay/wake-stream`
- [auto] Sync pulls sealed analysis: CLAP segment bundles, audio features and instruments; the track vector is derived locally — `desktop/sync_client.py: CATEGORIES`, `_import_segments`
- [auto] Carry pushes analysis nobody asked for yet, track ↔ recording bindings with it — `desktop/p2p/sync_walk.py: _push_to_carrier`; `desktop/p2p/sync_queries.py: CARRY_CATEGORIES`
- [auto] A carrier publishes what it would take, so the offer reaches past what it holds or does not know, rarest first — `desktop/p2p/sync_queries.py: build_carry_filters`, `carry_filters_answer`, `_carrier_takes`; `GET /api/sync/carry-filters`
- [auto] A peer's holdings arrive as a Bloom filter — `desktop/p2p/bloom.py`; `GET /api/sync/holdings`
- [auto] Sync runs on events and a timer; there is no sync button — `desktop/p2p/sync_walk.py: dispatch_loop`, `interval_loop`
- [auto] Every record is signed by its author, batched into a Merkle tree and timestamped; an import drops what does not verify — `sign_audio.py: sign`, `stamp`; `desktop/sync_client.py: _verify_enrichment`
- [auto] MusicBrainz and ListenBrainz data travel as signed slices, per artist name and per artist MBID — `desktop/p2p/mb_slice_queries.py`; `desktop/p2p/lb_slice_queries.py`
- [UI] Network settings: sharing, relay role, sync interval, rare-artist keys, carry budget; their switches elsewhere since 2026-12-08 — background enrichment on This machine, re-analysis of synced audio on Library, diagnostics on Support — `PUT /api/settings/sync`
- [UI] Friends by invite code, invite link (token with rights, uses, expiry) or email; rename, pin, block, delete — `POST /api/p2p/friends/add`; `POST /api/p2p/tokens`; `POST /api/p2p/invite-by-email`; `PATCH /api/p2p/friends/{id}`
- [UI] Whoever added your code by plain code waits in Friends for one click, Add back, or a dismissal — `GET /api/p2p/friend-requests`; `POST /api/p2p/friend-requests/{id}/add`; `desktop/p2p/chat_wire.py: take_add`
- [UI] Chat is end-to-end encrypted text, delivered directly or through a relay — `desktop/p2p/chat_service.py: encrypt_envelope`; `POST /api/relay/forward`
- [auto] The admission gate prices strangers' requests in work; it ships in `shadow` — computed and logged, nothing charged — `desktop/p2p/pricing.py: Pricer`; `routers/settings.py: _DEFAULTS` (`p2p.gate_mode`)
- [UI] Support diagnostics, on by default, one switch: content-free event reports, and a bundle only on a signed, single-use warrant; conversations, logs and playback traces only with the person's tick on the request sheet, per warrant; one worker sends on either runtime, a Docker node since 2026-11-21 with its host agent's facts and logs — `desktop/p2p/diag_worker.py: DiagWorker`; `backend/diag_node.py: collect`; `desktop/p2p/diag_protocol.py: SCOPES`, `CONTENT_SCOPES`; `POST /api/settings/support/requests/{id}`
- [L][CLI] Backup: one encrypted `.sbk` per node, keyed on the node's own seed (format v2, since 2026-11-26) — nothing typed; opened by a node that holds that key or keeps it among its retired keys; MusicBrainz and ListenBrainz tables left out — `python -m backup create|inspect|restore|selftest`; `desktop/node_backup.py: BackupWriter`, `EXCLUDED_TABLE_PATTERNS`
- [UI] "Back up now" in the Web UI (since 2026-11-19): the same backup CLI as the backend's child, nothing typed, the file kept on the node — no route serves it — and the owner's confirmed "keep the newest" — `POST /api/backup`, `/cancel`, `/keep-newest`; `backup_job.py`
- [L][CLI] Restore replaces a database that holds own data only on `--replace`, keeping the old one — `desktop/node_backup.py: restore_database`
- [L][CLI] Share export and import of sealed analysis for another collector; scopes analysed, engaged, owned, named artists or albums — `python -m backup export|import`; `share.py: SCOPES`
- [L][CLI] Merge of one's own life data from another machine's backup — `python -m backup merge`; `life_merge.py: LIFE_TABLES`
- [auto] A new node starts with curated picks, imported once through the sync gate — `seed_import.py: ensure_bundle`, `apply_seed`

## 10. Platforms, hardware tiers, remote access, auth

- [auto] Docker: four compose files — NVIDIA GPU, the same run from a WSL shell, Apple Silicon (CPU), Linux arm64 such as a Raspberry Pi 5 (CPU) — `docker-compose.yml`, `docker-compose.wsl.yml`, `docker-compose.mac.yml`, `docker-compose.pi.yml`; the two CPU ones share `backend/Dockerfile.mac`, on the release image's Ubuntu 22.04 base
- [L] Windows installer (per user, Windows 10+) and macOS bundle (macOS 12+, needs Homebrew); the first launch checks out the newest signed release, verified against the payload's own key list — `desktop/installer/sautium.iss`; `desktop/build_macos.py: MIN_MACOS`; `desktop/windows/bootstrap.py`; `desktop/macos/bootstrap.py`
- [CLI] Linux (a PC or a Raspberry Pi) has a console setup instead of an installer (since 2026-11-19): `./sautium` checks the machine, takes the newest signed release, reads the birth preset off the machine, writes `.env` and the music roots, pulls or builds the image, installs the host agent, starts the node and shows its setup code as a QR; `status`, `roots`, `pair`, `identity export|import`, `hqplayer`, `update`, `remove` — `scripts/setup.py`; `desktop/machine_tier.py`
- [L] The launcher runs PostgreSQL, migrations, the backend and the P2P layer, restarts a crashed backend, holds off idle sleep — `desktop/service_manager.py: start_all`, `_watch_backend`; `desktop/utils.py: keep_awake`
- [L] Setup wizard: welcome, identity (or restore from a backup), AI provider, Last.fm, Music catalogue, summary — `desktop/wizard.py: SetupWizard.steps`
- [L] Self-update takes signed release tags only (SSH signatures by a key on the installed tree's list, a touch and the PIN for a security key, only a release that descends from what is installed, never a lower version; a rewritten history is refused and needs a reinstall); hand edits in an installed tree are set aside as a patch; a Docker node does not update itself — `desktop/updater.py: survey`, `reset_to_release`, `is_managed_install`; `desktop/release_verify.py`; `scripts/release.py`
- [auto] Hardware tier is detected, never picked: CUDA ≥ 7.5 GiB or MPS ≥ 23 GiB is Curator, ≥ 5.5 / ≥ 15 GiB Standard, the rest and every CPU-only machine Lite; under 12 GB of RAM drops one tier — `hardware_profile.py: _auto_tier`
- [auto] A tier decides what the node computes (pre-warm, thread caps, whether instruments are recognised by default), never what it stores — `hardware_profile.py: _PREWARM`, `instruments_by_default`
- [UI] Sign-in by account password, by a pairing code, by a sign-in link a paired browser made (since 2026-12-13), or by creating the account on a fresh node with the setup code it wrote at its start; sign out of this device (the browser forgets the token; nothing is revoked, since 2026-12-06) or of every other device — `POST /api/auth/login`, `/pair`, `/create-account`, `/logout-all`; `static/auth.js: signOutHere`
- [UI] Profile › Add a device: one way on every node (since 2026-12-13, B-424): as it opens it makes a sign-in link and shows this node's addresses carrying it as QR codes, each with its URL and a Copy — one use, five minutes, one at a time (opening it again ends the one before; closing it ends nothing), bound to the token of its making (Sign out › "All other devices" ends it), its use (with the address the node sees) said on every page, never a word for a change of who the node is — `POST /api/auth/sign-in-link`; `device_auth.py: mint_link`, `take_link`; `static/app-shell.js: openDeviceLinksSheet`
- [L] The pairing code reaches a phone as a QR code or link from its host — the launcher's window, a Docker node's console (`./sautium pair`, `python -m pairing`), the link printed under the QR — never as text to type: 140 bits, valid 5 minutes, never burned; wrong codes are a notice, an older link the node minted not one (its last 1 024 kept across a restart, since 2026-12-01) — `desktop/launcher.py: _draw_pairing_qr`; `device_auth.py: PIN_GROUPS`, `PIN_TTL_SECONDS`, `pin_refused`
- [UI] A new password (setup, change, the launcher's wizard) is offered a drawn phrase first and shows the time one GPU would take to find it; under an hour it is refused, under a year kept only on the person's word; an existing account is told its time once at a sign-in — `desktop/password_strength.py`; `device_auth.py: check_new_password`, `told_once`; `static/auth.js: newPassword`
- [auto] Every request is signed (HMAC-SHA256, 60 s window) with a device token that is derived, never stored, and checked again once the body is in, before the request runs; a change that outlasts a sign-out asks it once more at its write, in one step with every sign-out (both since 2026-12-14); an event stream, an agent's sign-in under way and a Last.fm connection under way end with the token that started them (since 2026-12-14) — `auth_hmac.py: HMACAuthMiddleware`, `REPLAY_WINDOW_SECONDS`, `_token_ended`; `device_auth.py: current_token`, `act_under`, `on_grant_change`; `routers/auth.py: act_as_signer`; `serving.py: streams_follow_grant`
- [auto] Credentials cross the network in a box to a key the node signs; the browser pins the node on first sign-in and asks before accepting another — `device_auth.py: open_channel`; `static/auth.js: askNodeChanged`
- [auto] Media for the browser rides signed URLs valid 4 hours — `media_urls.py: _TTL_SECONDS`
- [auto] A request whose Host is not the node's own is refused; a named front is added by setting — `auth_hmac.py: host_allowed`; `SAUTIUM_ALLOWED_HOSTS`, `SAUTIUM_HOST_IPS`
- [L] Tailscale, when it is up, gets a second QR code and its peers are included in the output scan; Sautium does not install or configure it — `desktop/utils.py: get_tailscale_ip`; `routers/player.py: _tailnet_peers`
- [UI] Notices and the guidance trail name what needs the owner: a missing music mount, missing media tools, a silent provider, a cooling-down source; an output to choose, a library to analyse — `routers/settings.py: _notices_state`, `_guidance_state`
- [auto] The Web UI installs to a phone's home screen; it works online only — `static/site.webmanifest`
- [auto] Layouts: phone below 600 px, the tablet frame from 600 px; each scaled from its base width (360, 818, and 1280 from 1024, held from 1920) — `static/tokens.css` (`--layout-mode`, the root's three lines)
- [auto] The interface is English; the assistant is told the OS language and opens in it — `desktop/os_locale.py: resolve`; `assistant_prompt.py: _describe_user_language`

## 11. Absent by design

| Not built | Reason | Evidence |
|---|---|---|
| Transfer of audio or files between nodes | "Not a capability of this project and not a planned one" — `PHANTOM-DISCOVERY.md` § Out of scope | `grep -rnE 'add_torrent\|create_torrent\|add_magnet' desktop backend` → 0; libtorrent serves the DHT only |
| Logins to streaming services, decryption, bulk retrieval of a catalogue | a capability that must stay out of the tree — `CLAUDE.md` § Public repository rules | core registers two providers — `streaming/service.py: init` |
| Unlimited streaming of music not owned | the demo ledger is "the product's legal posture, not a preference" — `PHANTOM-DISCOVERY.md` § Streaming: the switch and the demo channel (the rule: `CLAUDE.md` § Enrichment Pipeline Conventions) | no setting reads or bypasses `demo_plays` |
| Several users or profiles on one node | "one node, one account" — `SECURITY.md` | `user_profile` is one row (`CHECK (id = 1)`); `grep -E '\buser_id\b\|\baccount_id\b'` over the schema and Python → 0 |
| Last.fm data and lyrics' text over the network | Last.fm's API terms; lyrics are copyrighted text — `P2P_NETWORK.md` § Last.fm data is node-local, `BACKUP.md` § Data classes; a lyric's vectors travel without it since 2026-12-12 (§ Lyric vectors) | no pull handler for either — `desktop/p2p/sync_queries.py: PULL_HANDLERS` (`lyrics-vectors` serves vectors and the text's hash only) |
| TLS on the Web UI | a certificate a phone trusts cannot exist for a LAN address — `SECURITY.md` | `entrypoint.py` serves plain HTTP |
| A sync button | the sync runs itself — `P2P_NETWORK.md` § Layered sync flow | `grep -rniE 'sync now\|trigger_sync'` → 0 |
| A hardware-tier picker | detection must be good enough on its own — `HARDWARE-TIERS.md` § 4 | `GET /api/settings/hardware` reads the tier; its PUTs (`/hardware/models`, `/hardware/models/kept`) set the owner's model switches and `DELETE /hardware/models/cache` removes the downloaded models, never the tier |
| HQPlayer connection form, mount mode, path mapping | the address says how files reach it — `docs/HQPLAYER_INTEGRATION.md` | `desktop/migrations/031_hqp_no_mount_mode.sql` |
| Auto-resume after an HQPlayer restart | "deliberately not done" — `docs/HQPLAYER_INTEGRATION.md` | HQPlayer, back and stopped, gets the queue at its first answer; the play press starts it |
| Social feed, gamification | anti-patterns — `POSITIONING.md` | — |
| Voice interface, selective sharing, browsing or searching a friend's library, shared queues, friend recommendations, provider search, creator profiles | "dropped as no longer intended", commit `a2ef382` (2026-09-21), confirmed 2026-09-29; reason: not documented | the invite-token right `can_search` stays in the protocol and is offered nowhere |
| Repeat | the Radio toggle took its place on Now Playing (2026-05-26); reason: not documented | `grep -n -i -w 'repeat' static/*.js static/index.html` → no control |
| DSD output and resampling in the local engine | reason: not documented | "No DSD. No resampling" — `playback/local/engine.py` |

## 12. Absent, planned

| Not built | Planned in |
|---|---|
| HQPlayer input selection, output and NAA switching, controller state and hand-off | `HQPLAYER-EMBEDDED-DECISION.md` (private) |
| A native mobile app, as a DLNA client | `MOBILE-APP-CONCEPT.md` (private) |
| Lyrics on Now Playing — the button is in the page, hidden and unwired | `static/index.html` ("Parked until the lyrics sheet is wired up") |
| A level meter for the local and browser outputs | `docs/HQPLAYER_INTEGRATION.md` § Meters for the other outputs |
| A desktop layout mode | `INFORMATION-ARCHITECTURE.md` § Layout modes (reserved, not designed) |
| Moods as a search filter — the engine has the tool, nothing reaches it (the year range reached the UI on 2026-11-17) | `DISCOVERY-SEARCH-ENGINE.md` § Phasing (open) |
| A peer's audio chain and taste match on their profile | `INFORMATION-ARCHITECTURE.md` § Profile (Phase 2) |
| Gear research shared between nodes | `INFORMATION-ARCHITECTURE.md` § Backend work required, item 12 |
| The trust fabric: recompute ladder, flag reports, local standing, karma | `P2P-SYNC-INTEGRITY.md` (status header) |
| The admission gate charging (`enforce`) | `P2P-SYNC-INTEGRITY.md` § Pricing formula v1 (a release decision) |
| A lyrics dump among the Offline databases | `INFORMATION-ARCHITECTURE.md` § More drawer |
| A recovery key for backups; a "backup is old" reminder | `BACKUP.md` § Open questions |
| A volume control for the local, DLNA and browser outputs — the routes exist, the Web UI has none | no design doc yet; the owner's decision of 2026-09-29 (`POSITIONING.md` § 9) |
| Album descriptions written by the agent from the facts it finds, on request, and shared between nodes — the way gear research works | no design doc yet; the owner's decision of 2026-09-29 (`gear_research_worker.py` is the model) |

## 13. Absent, undecided

Searched with `git grep -niE <pattern> -- backend desktop mcp worker scripts`
(docs, vendored files and lock files excluded); no decision is recorded in
any doc.

| Not built | Pattern | Result |
|---|---|---|
| Crossfade | `crossfade\|cross-fade` | 0 |
| ReplayGain, volume levelling | `replaygain\|r128\|loudnorm\|ebur128` | 0 |
| M3U / PLS / XSPF import or export | `\.m3u\|m3u8\|\.pls\b\|xspf` | 0 |
| Saved and smart playlists | `smart.?playlist\|saved.?playlist`; `playlist` in `desktop/migrations` | 0; 0 — `/api/player/playlist` is the live queue |
| Queue shuffle, Clear queue | `shuffle` | 71 hits, none in the queue or the player: the Discovery mosaic and unrelated code. Both were drawn in the 2026-04 blueprint |
| Sleep timer | `sleep.?timer` | 0 |
| Tag editing | `\.save\(\)\|write_tags\|tag.?edit` | 0 — mutagen only reads |
| CD ripping | `cdparanoia\|cd.?rip\|libcdio` | 0 (the matches are the words "CD rip") |
| AirPlay, Chromecast, Bluetooth outputs | `airplay\|chromecast\|googlecast\|raop\|bluetooth` | 0 |
| Multi-room grouping | `multi.?room\|party.?mode\|group.?play` | 0 |
| Offline downloads to the phone; a service worker | `offline.?download\|serviceWorker` | 0 |
| CarPlay, Android Auto | `carplay\|android.?auto` | 0 |
| Podcasts, internet radio | `podcast\|internet.?radio\|icecast\|shoutcast` | 0 (one comment) |
| Ratings, likes, Last.fm "love" | `\brating(s)?\b\|track\.love\|\.love\(` | 5 hits, all electrical ratings in the gear specs |
| A graphic or live equalizer | `equalizer\|graphic.?eq` | 0 — EQ is a generated file for HQPlayer |
| Keyboard transport shortcuts | `Arrow(Left\|Right)\|MediaPlayPause` in `static/` | 0 — Escape and Enter only |
| Lock-screen controls for outputs other than the browser | `mediaSession` | `static/player.js` only, inside the browser renderer |
| Interface languages other than English | `i18n\|gettext` | 0; `ui.language` exists with nothing that writes it |
| Stop generation in the chat; message feedback | `feedback` in `static/app-shell.js` | 3 hits, all comments: no control for either, though `POST /api/chat/messages/{id}/feedback` exists |
| Last.fm disconnect | routes of `lastfm_auth.py` | no route |

## 14. Discrepancies between the docs and the code

Open rows only. What was settled on 2026-09-29 is applied: the docs were
corrected, and the code defects this pass met were fixed (the missing
import behind the HQPlayer library sync, the unassigned cover URL, an
album's "+ Queue → Next", the announce port of the macOS compose file).

| Doc | Says | Code | Open question |
|---|---|---|---|
| `docker-compose.mac.yml` against `docs/DOCKER.md` § Quick Start | a Docker node on macOS is a full node | aligned with `docker-compose.yml` on 2026-11-09 (the peer and media ports, the identity, certificate and slice mounts, the WAL lines), checked by `tests/test_supply_chain.py`; not yet started on a Mac | start it on a Mac that can test it |
| `docs/design/INFORMATION-ARCHITECTURE.md` § Screen inventory, row "Profile (viewing other)" | a peer's profile opens from the chat header or the friends list | the screen exists, nothing navigates to `#profile/<prefix>`, and its "Add as friend" button has no handler (`static/app-shell.js: renderProfileOther`) | wire it, describe it as not reachable yet, or remove the screen |
| `docs/design/INFORMATION-ARCHITECTURE.md` § Discovery structure | Danceable as a filter | the "No" chip is accepted and ignored (`routers/discovery.py: _engine_filters`) | postponed 2026-09-29: whether the chip is needed at all is undecided |
