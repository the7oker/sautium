"""Bring this node's database to the running code's version.

Runs at backend startup (main.py lifespan, before anything serves) on every
node — the Docker master as much as a launcher install — so a code update
is never applied to a database on an older schema or an older identity
rule. Two layers, one tracking table (`_schema_migrations`):

  1. Schema deltas — `desktop/migrations/NNN_*.sql`, applied by the same
     runner the launcher uses (`desktop.db_init.apply_migrations`). A
     database that got its schema before this surface ran the runner (the
     master, 001 by hand) adopts 001 as applied first.
  2. Data migrations — Python, keyed by marker rows (no file): the identity
     rule (`uuid_utils.IDENTITY_RULE`, `identity_rule_v{N}`) re-normalizes
     every uuid5 entity through `canon.migrations.renormalize_identities`
     when the recorded rule is older than the code's. Idempotent, so a fresh
     node just records the marker; a node with old-rule data is rewritten
     here, before it can mint on the new rule beside old rows — unless the
     records step below fails closed: the rewrite sheds every seal, which
     that step reads, so it waits too (the `migration.waiting` event), the
     node mints on the new rule beside old rows meanwhile, and the rewrite's
     later run merges them. The rewrite's shed of every seal is re-sealed by
     the node's own sign_audio cadence. The
     play-stats step (`play_stats_derived_v1`) re-derives `local_play_stats`
     from `listening_history` once, the day the table became a function of
     it (backend/play_stats.py) instead of counters kept in place. The
     sub-floor step (`sub_floor_analysis_v1`) drops the node's own analysis
     of material under provenance.MIN_MATERIAL_SECONDS, computed before the
     floor existed (2026-09-18). The listen-times step (`listen_times_utc_v1`)
     moves the starts a launcher's tracker wrote as naive local time back to
     the instant they meant (play_stats.repaired_start, 2026-09-24). The
     variant-group step (`variant_raw_group_v1`, 2026-11-17, LIBRARY-WATCH)
     writes each copy's raw title (unwritten before 2026-09-28) and album
     credit as the folder rule makes them of its rows' tags
     (scanner.backfill_variant_groups), for copies made before they were
     kept: the rule finds a folder's copy by them. The
     scrobble step (`scrobble_title_key_v1`) reopens every waiting
     imported-scrobble name once, the day titles came to be compared by a
     folded key (accents, typography, a store's annotation — 2026-09-24), and
     once more (`scrobble_credit_v1`, 2026-12-24, IMPORT-PLACE-1 B-623) the day
     a credit came to be read as a file's tag artist is ("A & B" is on the
     track a file tagged so is on): nothing is removed, a name still
     unplaceable waits on.
     The support step (`diag_scrubbed_v1`) scrubs what was kept for support
     before its text was: the node's events, the master's received reports
     (no path, address or email — 2026-11-03). The consent step
     (`diag_consent_v1`) makes every bundle staged and not yet sent count for
     nothing, the day the person came to decide on the content scopes
     (2026-11-04): an earlier release's carried the events' log tails
     unasked; the warrant is collected again on its next delivery, under the
     new rule, and one the switch withdrew is closed.
     The slice step (`slice_authors_v1`) dropped what slices of a key the
     release did not name had left behind, the day a slice came to count
     only under its author (2026-11-03); its code went on 2026-11-07, when
     any dump holder came to author slices — the nodes that ran it keep the
     marker. The master step (`master_stub_bound_v1`) binds the support
     contact still waiting unbound to the master's own key, the day a contact
     came to carry its key's fingerprint (2026-11-07). The origins step
     (`slice_origins_v1`) marks the slice blobs kept before a blob came to
     carry its origin by the rules a fetch reads now: those that name the
     imported history (for ListenBrainz, any artist neither owned nor played
     to the end here) serve the node alone from then on, on a node without
     the family's dump (2026-11-14). The slice-records step
     (`slice_records_cut_v1`) cuts once what a node kept of who asked which
     artists: the contact rows of the requests about artists, a dump node's
     builds kept under a requester's spelling, and each kept build's moment
     of first ask, left to the day (2026-11-14). The rebuild step
     (`slice_rebuild_v1`) rebuilds a node's catalogue rows once from the
     slices it keeps, under the import's rules of that day — a slice's own
     subtree only, its rows of their columns' kinds, an artist or a group one
     row per MBID — and indexes the slices kept before the subject index, on
     a node without the dump (2026-11-07). The records step
     (`analysis_records_v4`) is the cutover to a record version per kind —
     features v4 without the zero-shot and instrument fields, instruments a
     v1 record of their own, segments untouched (2026-11-10): with the
     node's keys it keeps the features no other key sealed and no imported
     source holds, deletes the rest with their instruments, sheds every
     features seal left for the notary to sign them anew, splits the grids
     another key sealed whole under a first-hand row back onto its imported
     twin (one with a segment of this node's or an unsealed one deleted),
     joins the source rows from before the material groups, and deletes the
     unsealed grids under imported rows of tracks with a file here; it fails
     closed — no marker — while no key resolves and seals stand on records
     no imported source holds, and the seed waits for it. It runs first of
     the data steps: the seals are how it tells this node's records from
     another author's, and the identity re-normalization sheds every one.
     The labels step
     (`zero_shot_labels_v1`) loads the release's zero-shot label embeddings
     (backend/zero_shot.py) and scores every bundle of segments the node
     holds, its own and imported, the day moods, the vocal score and
     danceability came to be derived from the segments instead of analysed
     (2026-11-10); from then on the triggers on embedding_segments keep the
     scores.
     The bindings step (`track_mbids_v2`, 2026-11-18, CANON-CLASSICAL) is the
     cutover to the track_mbid record v3, the matcher's methodology inside
     its signed bytes (record_sig.MATCHER_VERSION): every imported binding is
     deleted — they come again from their authors, a newer methodology's
     replacing an older's — and the seals of the node's own are shed, for
     the notary to sign them in v3 under the methodology they were made by
     (1). The `imported` flag tells the two apart, so no key is read. The
     canon step (`canon_classical_v1`, the same day) wakes every owned
     artist's canon (last_mb_sync cleared): the matcher changed for the whole
     library (a lengthless recording no duration evidence, the numeral rule,
     the positional tier), and canonicalize_pending takes them by its
     watermark, resumable as it is. `canon_cost2_v1` (2026-12-01) wakes them
     again for the matcher's third methodology (MATCHER_VERSION 3: a
     candidate's track whose recording MusicBrainz credits otherwise, a
     grouped album's own tracks first in the re-pick and the track layer's
     per-file stamp); no binding is deleted — an imported one of 2 gives way
     to one of 3, never the node's own, which the canon restates as it
     applies. The files' re-read under the new reader
     needs no step: a row an older reader read less of (scanner._READ_BY_OLDER,
     under TAGS_READ_REV) is a changed file to the next scan, and on a mount
     that sends no events the watcher's start queues one until a walk of the
     whole folder has read it under it (library_watch.start, scanner.reread_due). The composer read
     (CREDITS-1 step 2b, 2026-11-21: TAGS_READ_REV 2; a placeholder none
     and a comma list its writers, 2026-11-22: 3) reaches every node the
     same way, and an HQPlayer's library by its own revision
     (hqp_endpoints.library_read_rev under hqp_library.LIBRARY_READ_REV: its
     next sync reads it whole, the attach's check included) — no step
     either, and no library hash is cleared: the hash is how a library that
     moved to a new address is known. The comma rule of LIBRARY-FIXES-1
     (2026-11-23: MB rows held turn or keep whole however they came; a
     two-part value whose first part is one word is one name on a node
     without the dump; a generational suffix joins its name) reads no file
     differently, so it is a derive, not a re-read: `composer_commas_v1`
     derives once the comma tracks it would now credit otherwise
     (credits.rederive_commas). The leftovers step (`tracklist_leftovers_v1`,
     2026-11-24, PI-NODE-2D) removes once the albums a removed copy left
     behind while no tracklist slot said who wrote it: those with no copy, no
     release group, not imported and with no imported slot — their slots,
     then those slots' tracks that nothing else refers to, then the albums,
     and nothing else (an artist left credited by nothing stays, as a minted
     similar does). Rows the owner sees, so it is
     his yes for this one named step (the same day), not a rule: from then on
     a removal took the slots its files' tags wrote itself
     (album_tracks.source, scanner.drop_tag_slots) — until those rows went
     altogether (delta 093, CARRY-BY-ID-1, 2026-12-08). It needs no column of
     that delta — a leftover's slots have no file, so the delta's backfill
     leaves every one 'mb', and the step takes them whatever they say — and
     runs after the schema deltas like every data step, before the seed.
     The occurrence step (`track_occurrences_v1`, 2026-11-26, CANON-TRACKS-1)
     splits once the tracks two positions of one tracklist shared — a box's
     two "Pulses", eleven "[untitled]", a release's three "I. Allegro" —
     before a title's place among them was an input of the id
     (tracks.occurrence, delta 080): the copies' later positions move to
     their own tracks with their analysis and listens, a copy held in part
     is completed from the medium its files are bound to, the slots follow
     (canon.occurrence). The twins step (`copy_twins_v1`, the same day,
     retired 2026-12-02 by CANON-SYNC-1: a file's identity reads no other
     copy) folded once the owned tracks that were one performance. The
     composer step (`composer_commas_v2`, the same day) derives
     once the comma tracks whose last `&` / `and` is now the list's
     (credits._parts, B-136); the composers left holding nothing go by the
     derive's own sweep. The third (`composer_commas_v3`, 2026-12-14,
     COMPOSER-SORT-1) derives once the comma tracks the rule now names
     otherwise — a one-comma value whose turned name the node knows (an
     artist row something besides a credit holds, or another file's
     composer) is that name; "Sir" and "Dame" join their name as a
     generational suffix does ("Bax, Arnold, Sir"); a first part a
     lower-case particle begins is one surname ("de Falla, Manuel") — and
     then gives the credits derived before delta 120 the names they were
     written from (track_credits.written; credits.fill_written), where a
     track's credits are what a derive would write: the same artists, or
     names the same folded (an accent the canon merged). A credit the canon
     moved otherwise keeps NULL and resolves by name, as before. The MB
     facts step (`mb_facts_wake_v1`, 2026-12-01, NODE-FIXES-2 B-215) wakes
     once the owned artists a pass stamped before
     their MB facts were here: every one on a node holding the dump (a load
     woke none until then), those whose name no slice has answered on a node
     fed by slices; from then on a dump's arrival wakes every owned artist
     (mb_dump_load) and a pass stamps no artist its rows name no candidate
     for while its slice is unanswered (canon.content.canonicalize_pending).
     The provider step (`ai_provider_name_v1`, 2026-12-01, WEB-STREAMS-1
     B-227) renames once a pick stored under the Anthropic API's old name
     (`ai.provider` = 'claude', the Web UI's until 2026-05-21) to its
     registry's, `anthropic`: every reader takes the row as it is stored.

Right after the schema deltas, once per database, the birth preset
(`birth_preset_v1`, _apply_birth_preset): the switches a node's setup chose
for the machine it read (SAUTIUM_BIRTH_PRESET=nano — no models, no streaming
library, no relaying; since 2026-11-22 a node born Nano passes on what it
holds, like every node; =models_off — a launcher's, that one switch), written only where the owner's row does not
exist, before the seed step reads the streaming library's switch.

Then, once per database, the HQPlayer an install older than the Output
picker drove (`hqp_choice_v1`, _save_hqp_choice): its choice — the
environment's HQPLAYER_ENABLED or a saved host, with no `output.type` — is
saved as the picker would have saved it, so that "chosen" is the saved rows
alone from then on and no default address is ever dialled (2026-11-22).

Then, once per database, the HQPlayer libraries imported before the
registry (`hqp_synced_v1`, _stamp_synced_libraries): a row holding a library
hash and no sync time takes its first sighting as that time, the day
"imported" became the sync time (2026-12-02, HQP5-COMPAT-1: an HQPlayer 5's
library has no hash to say it).

Then, once per database, the renderer last chosen as the output
(`dlna_kept_v1`, _keep_last_renderer; DLNA-REMEMBER-1, 2026-12-10, B-369)
joins the renderers the node keeps (`output.dlna_pinned`), the day every
renderer chosen came to be kept: before it, one the owner switched away from
left the Output picker at the next start until a scan found it again.

Then, once per database, the library's folders (`library_folders_v1`,
_library_folders; LIBRARY-FOLDERS-1, 2026-11-26): the one folder a node read
until then becomes the first rows of `library_folders`. A node with roots
had every folder its owner chose as a row of `library_roots`, the newest the
folder: read newest first, the newest is a folder, and an earlier one is a
folder where the library holds a copy under it and it lies neither in a kept
folder (then it is part of it) nor around one (the owner narrowed to the
newer: its other copies are "Elsewhere", forgotten by the owner) — two
sticks chosen in turn are two folders, the first one's albums no longer
away; `library_roots` is dropped. A launcher's folder (MUSIC_LIBRARY_PATH,
written from its config.json) is its first row; a setup node's .env folder
is made sure of at every start besides (library_root.apply). Copies left
under no folder are counted and said.

Two repair steps of CANON-SYNC-1 (2026-12-02) touch the node's own analysis
alone. `off_grid_v1`, after the records' cutover, re-points each own grid
whose segments run past its source's windows to the track's shortest
first-hand file row they fit, its seals shed for the notary, and deletes one
that fits none; `stream_off_length_v1` deletes the own records of a stream
whose declared length fits none of the lengths its track is listed at.
`file_identity_v1` (the same day) puts every owned file on the track its
identity names — the file and MusicBrainz alone — and wakes the owned canon.
Two more of CANON-SYNC-1C (2026-12-05) follow it, before the seed:
`phantom_group_fold_v1` folds this node's own phantom mint of a release group
into the imported row (a seed's, a share's) that holds the group alone
(B-262), and `phantom_slot_names_v1` puts the phantom slots minted before the
mint took its recording's name on the track that name keys, from names the
node holds (L-c). Since CANON-SYNC-1D the fold drops the mint's slots where
the imported row holds a tracklist, and `folded_mint_slots_v1` (2026-12-05)
drops the ones an earlier fold had moved (B-267 (a)). `slots_off_owned_v1`
(CANON-SYNC-1E, 2026-12-05), after the slot names, sends every phantom slot
of another recording off the owned track it sits on to its own key — what
0.3.4's identity replay carried along, and what no file move ever reached
(B-267 (d) as a state): a node reaches one state from 0.3.3 and from 0.3.4.
`copy_slots_v1` (COPY-SLOTS-1, 2026-12-07, B-299) only wakes the owned
artists of the albums with a copy that hold a tracklist MusicBrainz wrote:
their canon pass and its settle put the slots on the copy's tracks and take
back a minted group the apply had cleared. The step removes nothing; the
next signing pass's materializer laid the copy's `tag` rows that broke such
a numbering past its last place, taking only a second place of a track the
numbering holds (rows it derives, on no page: an owned album's page is its
files) — until delta 093 (CARRY-BY-ID-1, 2026-12-08) took the `tag` rows and
the materializer with them.

The bio step (`lastfm_bio_stubs_v1`, 2026-12-05, P2-CODE-1 B-27) takes once
the text of the Last.fm bios that were none — an artist Last.fm knows and no
one wrote about is answered with its link line alone, which was stored and
embedded as a bio — and their chunks (_clear_bio_stubs).

The folded-ask step (`lastfm_folded_ask_v1`, 2026-12-11, LASTFM-MBID-1 B-407)
marks once every artist Last.fm answered under a typographic spelling of his
name, which it is no longer asked by (lastfm.asked_name): a `reask` row in
external_metadata makes each of his calls due again (_mark_folded_asks).

The Genius step (`genius_lyrics_removed_v1`, 2026-12-11, LYRICS-2) takes
once the lyrics a Genius scraper fetched, with every lyric vector that may
be made of them, and puts each track whose lyrics were Genius's alone back
to "no lyrics yet" for LRCLIB (_remove_genius_lyrics): the owner's yes for
that named step, the day Genius left the code.

The lyric text step (`lyrics_text_hashes_v1`, 2026-12-12, LYRICS-VEC-1)
sets once the text's source and hash of every lyric vector made before
either was kept, from the text the lyrics step would choose
(_lyrics_text_hashes): what a vector's sealed record names it by.

The loose-tracks step (`loose_tracks_v1`, 2026-12-14, SINGLES-1 B-400)
moves once the rows the folder rule makes an artist's loose tracks — groups
it titles by a folder named after their artist or by a bracketed mark —
into that artist's one album of them, through the scanner's own mover, from
the rows' stored tags (scanner.move_loose_tracks): the state a re-read of
every folder would reach. No track id changes (each folder stays one copy,
so every title's place in it stays), and no album id travels; announced
like an identity step, `IDENTITY_RULE` stays 2: `normalize` did not change.

The compound-case step (`compound_case_v1`, 2026-12-20, CANON-WITH-1 B-516)
reads once more the copies whose tag artist the reading now reads
otherwise: a joining word is read in any case ("Jeff Golub With Brian
Auger" is "Jeff Golub", as "… with …" always was), and "+" is a spelling of
"and"/"&" in a name MusicBrainz registers whole ("Florence And The Machine"
is "Florence + the Machine", never "Florence"), so each of their files
goes to the track its identity names through the one settle
(canon.occurrence.settle_copies, _replay_compound_case) — a track whose
files all leave it merges into the one they reach, its listens, analysis
and bindings with it, and the moves wake both artists' canon. A name
MusicBrainz registers whole stays whole, as in every reading, and since
2026-12-21 (CANON-WITH-2, before a release carried the step) so does a run
of a compound's parts ("Flowers And Sea Creatures & Da" is the band
"Flowers and Sea Creatures", never "Flowers"): the step asks those copies
too, in any case. Since 2026-12-21 too (CANON-WITH-3, before a release
carried the step) every track of the copies it asks, moved or not, loses
the featured credits today's reading contradicts on MusicBrainz's evidence
(canon.occurrence.settle_featured; since CANON-WITH-4, the same day, those
alone, never a credit for no reading naming it): a moved track brought
0.3.14's cut along ("Michael & Levan ; Levan [featured]").
`IDENTITY_RULE` stays 2: `normalize` did not change.

The album-titles step (`album_titles_v1`, 2026-12-22, KEY-SCRIPT-2 B-547)
takes apart once the albums the title key of before joined — it kept a-z0-9
alone, so every Cyrillic or Japanese title was one empty key —, copies of
sibling folders and the albums of one folder, and gives an album that took
another's release group by that key its own title back (canon.album_titles).
Files, tracks, listens and analysis stay as they are, an album's rating on the
card that keeps the album; no file is read (a folder whose files the old rule
had numbered anew is read again by the next walk). It then wakes the canon and
the missing albums of the artists who own such a title. Rows the owner sees
move, so it is his yes for this named step (2026-12-22). `IDENTITY_RULE` stays
2: `normalize` and `album_uuid` did not change, only which title a file's
folder gives them.

The disc-names step (`disc_names_v1`, 2026-12-25, DISC-NAME-1 B-648) gives
once an album of several discs the title their album tags share: until then it
was called after the disc a scan read first ("X (CD2)"), and a scan opens a
file that changed alone, so nothing would name such an album again. The rule
and its one writer are the scan's (scanner.name_by_discs): the album is
re-keyed, and what names it follows. It asks the owned albums with no release
group that no person and no other node decided anything of (_DISC_NAMED_SQL),
and leaves as it is called one whose discs' tags share no name, and one whose
new name a card has already, whoever's: the step moves no file to a card.
Rows the owner sees change their name, so it is his yes for this named step.
`IDENTITY_RULE` stays 2: only which title an album's files give it changed.

The name-spellings step (`name_spellings_v1`, 2026-12-23, NAME-SPELL-1 B-540)
reads once more the copies whose tag artist the reading cuts otherwise now
that it looks a name up with accents, apostrophes and hyphens aside: "U2 &
Sinéad O'Connor" was read whole, MusicBrainz's artist being "Sinéad
O’Connor", and is "U2" and her (canon.match.part_mbids, registered_whole).
Each of their files goes to the track its identity names through the one
settle, its listens and analysis with it, and wakes both artists' canon
(_replay_name_spellings); the featured credits of the tracks a file left or
reached are settled with it, as at any move. Rows the owner sees move, so it
is his yes for this named step (2026-12-22). `IDENTITY_RULE` stays 2:
`normalize` did not change.

The whole-names step (`whole_names_v1`, 2026-12-24, CANON-MEND-2) reads once
more the copies whose tag artist was cut at a joining word (ft., vs., pres.,
aka, meets) inside a name MusicBrainz registers whole: "Boy Meets Girl" was
read as "Boy" and a guest "Girl" (canon.split). Each of their files goes to
the track its identity names through the one settle, its listens and analysis
with it, the album's credit after them, and wakes the artist's canon
(_replay_whole_names). A node without the dump settles what its slices hold;
the pool asks for the rest, and the slice's arrival has the file read again.
Files the owner sees move from one artist to another. `IDENTITY_RULE` stays
2: `normalize` did not change.

The featured-credits step (`featured_credits_v1`, 2026-12-23, TAG-CREDITS-2
B-539) writes once, for every track an owned file is on, who else plays on it
by its files (credits.derive_featured, which every settle runs for its own
copies from then on; 136_track_artist_source.sql) and takes off the featured
credits of an earlier release's that nothing bears out — the track's own
artist again, a piece of an act MusicBrainz knows whole, a name beside
MusicBrainz's credit that names the people otherwise, a name in no tag, title,
credit or slot (credits.drop_unnamed_featured). An artist this leaves with no
owned track stays a row of the phantom layer. Rows the owner sees come and go,
so it is his yes for this named step (2026-12-23).

The group-rows step (`group_rows_v1`, 2026-12-20, CANON-COLLAB-ROW-1 B-519)
folds once every row of this node's own with no copy into the row that
stands for its release group (discography.fold_group_rows over every group,
_fold_group_rows): the pairs the canon's binds left — an owned album beside
its group's phantom minted under another key — and those the phantom
layer's restore of 2026-09-01 left, two phantoms of one group. On a node
fed by slices the first kind is left to the editions step, which confirms
the owned album's group on MusicBrainz's answers first: its artists are due
again (discography.wake_group_rows). From then on the editions step and the
residue pass fold a group's rows where they meet an owned album whose group
they bound or confirmed. Two cards of one album become one: a named step,
on the owner's yes of 2026-12-20 ("once at start"), in one transaction,
reading only the groups two rows or more hold.

The album-artists step (`album_artists_back_v1`, 2026-12-23, OWNER-DATA-1 E3)
gives back once the artist of an owned album that lost its own: the phantom
canon's discard, on a node with the MusicBrainz dump, took an artist who
performs on none of its tracks — a compilation's selector — with every album
credit of his, where he was somebody's similar artist and MusicBrainz could
not settle his name. The copy still names him (album_variants.raw_artist). It
adds rows and removes none; an album whose copies name nobody stays as it is,
counted (_album_artists_back).

The letters step (`trigram_letters_v1`, 2026-12-22, LAUNCHER-LOCALE-1 KS-4)
puts right once what the canon decided on a database a launcher made under
LC_CTYPE C, where pg_trgm saw no letter outside ASCII and a fuzzy comparison
of such names or titles went by their ASCII alone, nothing alike or all the
same (canon.letters). What such a comparison bound and letters contradict
goes: a file's recording, the release group and the name an album took with
it, an artist's MBID. What stands is left as it was made. For what was missed
the owned artists it concerns are due again, every abstention kept is asked
again, and a refused binding goes where MusicBrainz's kept answer names the
artist after all. Only where the launcher's start left `letters_given` beside
the letters (db_init._give_letters), or a restore of such a database's backup
did: a Docker node, and a node installed since, runs nothing. An album it
recognises may take MusicBrainz's title: the owner's yes of 2026-12-22.

The misnamed-albums step (`misnamed_albums_v1`, 2026-12-25, CANON-MEND-3
B-640) gives an album its own title back where the canon had named it after
another by the titles of its songs alone (canon.misnamed): the group goes, the
artists are due again, and the canon says what the album is. A group a person,
another node, the AI canon, the positional pass or the seed gave stays. It
touches no file, and names each album it changed in the log. Rows the owner
sees change their name, so it is his yes for this named step (2026-12-25).

The cards' names (`card_names_v1`, 2026-12-25, CARD-NAME-1 B-307, B-652,
B-653, the owner's yes for this named step of that day, given on its list)
deals every owned album's name anew by one rule (canon.card_names): which
copies are one card, whose the plain title is, what the others are called, and
which disc of its album a file is on. Until then a name was what stood when the
album came, and discs of one set lay on several cards. After the step above,
whose albums it names. An artist is one transaction and what stands as it
should is not written, so a run cut short goes on at the next start. An artist
an album of whose left its group has a canon pass before the step ends, for
the album's own group. On a node
fed by slices the release groups are MusicBrainz's to confirm, and the canon
deals: the artists of the albums the slices' rows would change are due again.
It touches no file; what the owner gave a card (a rating, sessions, a
description) goes with the songs it was given for, and each card it changed is
named in the log. Since 2026-12-26 (CANON-FLOOR-1), before a release had it, the
rule takes the name of a record with less than four of five of an album's songs
from it, where the files call it otherwise, and no release of it stands whole
among them; and an artist who has an MBID nothing says is his is due again, for
his pass to drop it. The canon's passes do both from then on.

The whole copies' step (`whole_copies_v1`, 2026-12-26, CANON-WHOLE-1 B-301)
only wakes, once, the artists of the files that an edition of their album's
group answers otherwise than they are bound (canon.whole_copies): every file
of their copy lies at its place of that edition at its length. Their canon pass
gives those files the edition's recordings, their bindings and what follows
one: a title's spelling, a tracklist's slots, a card's edition. On a node fed
by slices it asks the editions the slices brought. A copy that agrees wakes
nobody, so the step run again finds none.

The album ids' step (`album_ids_v1`, 2026-12-26, CANON-WHOLE-1) only wakes,
once, the artists of the owned albums whose id is still made with the credit
their tags give, though the canon has them under another artist, alone or
beside one no file of theirs credits (canon.occurrence.ids_of_a_tag): their
pass's settle gives each the id its artist makes, into the row that has it
already — the release group's phantom, a seed pick — where one does
(ids_follow_artists). Until then an artist's page showed such an album twice,
owned and missing. Run again it finds none.

The left cards' step (`left_cards_v1`, 2026-12-27, DISC-LEFT-1 B-727) folds
once the cards the files of whose songs are all on other cards
(canon.identity.fold_left_cards): no release of MusicBrainz's, no file on
them, every song owned elsewhere. An artist's page offered such a card as a
missing album — "Disc 10" of a box he has. Its sessions, rating and
descriptions go to the card that holds the songs; no file, track, analysis or
listen is touched, and a card short of any of the three stays. Rows the owner
sees go, so it is his yes (2026-12-27, that Sautium takes such cards away by
itself), and each is named in the log. From then on whatever changes which files an album holds folds
what it leaves (scanner.name_by_discs), and so does the artist's reconcile.

The first-steps step (`first_run_milestones_v1`, 2026-12-20,
FIRST-RUN-MILESTONES-1 B-512) marks once, with no event, the first steps a
node took before the release that reports them (_mark_first_steps): its
first folder where the library has one, its first scan where a scan was
stamped or a file is in the library, its first play where a listen of its
own is — so an update reports none of them as a first. After the library's
folders (`library_folders_v1`), whose rows it reads. It removes nothing.

The photos' step (`photo_free_v1`, 2026-12-22, PHOTO-FREE-2 B-560, the
owner's yes for this named step of that day: the photos' outside source goes,
its addresses with it, and so do the artist images of the source before it
that nothing used) lets go once of all that source left (`_photo_free`):
the picks and bindings with their tables and enums, the pages MusicBrainz's
web service named there, the column and the bytes of the photos a node kept
before 2026-12-21, and the "lastfm-artist:…" images no artist wears — 914 of
them, 50 MB, on the master. What an artist wears after it is derived anew from
the owner's folders and Commons' list (artist_photo.py). It takes the place of
`artist_photo_fold_v1` and `artist_photo_live_v1` (0.3.17), which mended and
cleared those same picks: a node that never ran them needs this one alone.

The previews' step (`preview_out_v1`, 2026-12-21, PREVIEW-OUT-1: Deezer's
terms let its recordings, excerpts too, be heard only through its Widget)
clears once what the core's 30 s excerpts left (`_preview_out`, after the
delta 130_preview_out.sql dropped the provider's row): the stored queue's
items lose the `excerpt` and `whole` keys their fields no longer take (the
queue would not restore with them), an excerpt provider named on one and a
Deezer cover; an album's or a session's Deezer cover — a phantom's minted
before 2026-06-12 — becomes its release group's Cover Art Archive front
where the canon gave the group, else none; and the transcode cache is
emptied, its Opus copies of excerpt buffers not to be told by name from the
rest (an owned file's is made again at its next play). From then on the core
names no Deezer art and serves no excerpt.

Before the schema deltas, where this node's own role administers the
cluster (Docker), the assistant's read-only login is re-stated
(_assistant_role); the runner states its grants after the deltas.

The launcher's own P2P sync server is a separate process: on a launcher
node with old-rule data a peer import racing this rewrite is a known
window — keep P2P off for the first start after such an upgrade.

Before the deltas, a maintenance pass a stopped backend left running in the
server is ended (_end_maintenance_sessions, 2026-12-11, DB-MAINT-1).

Beside the migrations, recover_maintenance gives back what a crash recovery
takes from autovacuum and rebuilds the character(n) btree indexes under each
server version (`bpchar_btrees_<server_version_num>`, below); the lifespan
starts its listener, which runs it at the start and whenever the database
comes back.
"""

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras
from psycopg2 import errors, sql

from config import settings
from desktop import db_init
from desktop.p2p import load_meter
from uuid_utils import IDENTITY_RULE

logger = logging.getLogger(__name__)

_IDENTITY_MARK = "identity_rule_v{}"


def _end_maintenance_sessions(conn) -> int:
    """Ends the maintenance pass a stopped backend left running: a VACUUM
    goes on in the server without its client, and holds the locks a delta or
    a step waits for."""
    with conn.cursor() as cur:
        # Waiting for each to end: a delta's ALTER would otherwise queue
        # behind the dying VACUUM's lock
        cur.execute("""SELECT count(*) FILTER (WHERE pg_terminate_backend(pid, 5000)) FROM pg_stat_activity
                       WHERE application_name = %s AND datname = current_database()""",
                    (MAINTENANCE_APP,))
        ended = cur.fetchone()[0]
    conn.commit()
    if ended:
        logger.warning("ended %d database maintenance session(s) a stopped backend left running", ended)
    return ended


def _marked(conn, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT 1 FROM {db_init.MIGRATIONS_TABLE} WHERE filename = %s", (name,))
        return cur.fetchone() is not None


def _mark(conn, name: str) -> None:
    """The step recorded done, at the time it is: the column's own default is
    its transaction's start, which is the step's."""
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO {db_init.MIGRATIONS_TABLE} (filename, applied_at) VALUES (%s, clock_timestamp()) "
                    "ON CONFLICT (filename) DO NOTHING", (name,))
    conn.commit()


# What a node is born with, by the name its setup read off the machine and
# wrote to .env (SAUTIUM_BIRTH_PRESET; PI-NODE-2B). "nano": no model runs, the
# streaming library is off, and the node relays for nobody (a relay's traffic
# does not stop) — each an owner's switch from then on, changed in its own
# place in the Web UI. It passes on what it holds, as every node does, since
# 2026-11-22 (the owner's decision: serving measured under 5 % of a core on a
# 2 GB board, and a sync pull has no stranger's proof to check); a node born
# before that keeps the `sync.pass_on` row its birth wrote.
# "models_off": a launcher's on a machine with too little memory for the models
# (machine_tier.launcher_preset, since 2026-12-22): that one switch, which the
# wizard said, so the Web UI marks nothing.
BIRTH_PRESETS = {
    "nano": {"compute.models": False, "discovery.phantom_layer": False, "p2p.relay_enabled": False},
    "models_off": {"compute.models": False},
}
_MARKED_PRESETS = ("nano",)


def _apply_birth_preset(conn) -> dict:
    """The preset's switches, each written only where the owner's row does not
    exist. Read once, at the first migration pass of a database (the marker
    lands with or without a preset): a variable added to .env later changes
    nothing on a node that already lives. Before the seed step, which reads
    the streaming library's switch."""
    name = os.environ.get("SAUTIUM_BIRTH_PRESET", "").strip().lower()
    if not name:
        return {"preset": None, "written": []}
    if name not in BIRTH_PRESETS:
        raise ValueError(f"SAUTIUM_BIRTH_PRESET names no preset: {name!r} "
                         f"(known: {', '.join(sorted(BIRTH_PRESETS))})")
    written = []
    with conn.cursor() as cur:
        for key, value in BIRTH_PRESETS[name].items():
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                        "ON CONFLICT (key) DO NOTHING RETURNING key", (key, json.dumps(value)))
            if cur.fetchone():
                written.append(key)
        if name in _MARKED_PRESETS:
            # The fact itself, for the Web UI's one-time "this node" mark
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('node.birth_preset', %s::jsonb) "
                        "ON CONFLICT (key) DO NOTHING", (json.dumps(name),))
    conn.commit()
    return {"preset": name, "written": written}


# The address an install drove before anything was saved: the config's old default
_HQP_OLD_DEFAULT = ("127.0.0.1", 4321)


def _stamp_synced_libraries(conn) -> int:
    """A library imported before the registry (2026-09-28) holds the hash
    its import saw — migration 030 carried it over from the settings — and
    no sync time. "Imported" is the sync time since 2026-12-02
    (hqp_library.synced: an HQPlayer 5's row holds no hash), so such a row
    takes the time the registry first met it."""
    with conn.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET last_synced_at = first_seen_at "
                    "WHERE library_hash IS NOT NULL AND last_synced_at IS NULL")
        stamped = cur.rowcount
    conn.commit()
    return stamped


def _save_hqp_choice(conn) -> dict:
    """The HQPlayer this node drives today by a choice no row holds, saved
    as the Output picker saves one: `output.type = hqplayer` and its address.
    Two installs have such a choice. One older than the picker (2026-09-28),
    whose `output.type` was never written: the environment's HQPLAYER_ENABLED
    or a host saved from the old connection editor was the choice. And one
    whose HQPlayer was picked while the environment configured it: the type
    is saved, the address came from the environment at every start. Both
    get the address they run on today — the saved host, else the
    environment's, else the old default. Every other node is left as it is:
    with no saved pick it drives no HQPlayer (hqp_library.driven), and the
    environment's address is dialled by nothing."""
    with conn.cursor() as cur:
        cur.execute("SELECT key, value FROM user_settings "
                    "WHERE key IN ('output.type', 'hqplayer.host', 'hqplayer.port')")
        held = dict(cur.fetchall())
        otype, host, port = held.get("output.type"), held.get("hqplayer.host"), held.get("hqplayer.port")
        chosen = otype == "hqplayer" or (otype is None and bool(settings.hqplayer_enabled or host))
        written = {}
        if chosen and otype is None:
            written["output.type"] = "hqplayer"
        if chosen and not host:
            written["hqplayer.host"] = settings.hqplayer_host or _HQP_OLD_DEFAULT[0]
            written["hqplayer.port"] = int(port or settings.hqplayer_port or _HQP_OLD_DEFAULT[1])
        for key, value in written.items():
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, json.dumps(value)))
    conn.commit()
    return {"chosen": chosen, "written": written}


# What the node keeps of a renderer (routers.player._RECORD_FIELDS, which
# this module does not import: it runs before anything serves)
_RENDERER_FIELDS = ("udn", "name", "model", "manufacturer", "location", "locations")


def _keep_last_renderer(conn) -> bool:
    """dlna_kept_v1: the renderer last chosen as the output, kept among those
    the Output picker lists at every start (`output.dlna_pinned`) under its
    UDN's one form (routers.player.udn_key), what its row said when it was
    chosen dropped. Whether it was added: a node that never chose one, or
    keeps it already, is left as it is."""
    with conn.cursor() as cur:
        cur.execute("SELECT key, value FROM user_settings "
                    "WHERE key IN ('output.dlna_renderer', 'output.dlna_pinned')")
        held = dict(cur.fetchall())
        chosen, pins = held.get("output.dlna_renderer"), held.get("output.dlna_pinned") or []
        udn = str((chosen or {}).get("udn") or "").strip().lower()
        added = bool(udn) and udn not in {str(p.get("udn") or "").strip().lower() for p in pins}
        if added:
            record = {**{f: chosen[f] for f in _RENDERER_FIELDS if f in chosen}, "udn": udn}
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('output.dlna_pinned', %s::jsonb) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (json.dumps([*pins, record]),))
    conn.commit()
    return added


def _rename_ai_provider(conn) -> int:
    """The Anthropic API's pick under the name the Web UI gave it before
    the providers' registry named it (2026-05-21): every reader of
    `ai.provider` takes the registry's name. Its key and model buckets
    were never written under the old name."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE user_settings SET value = '"anthropic"'::jsonb
                       WHERE key = 'ai.provider' AND value = '"claude"'::jsonb""")
        renamed = cur.rowcount
    conn.commit()
    return renamed


def _renormalize_identities() -> dict:
    from canon.migrations import renormalize_identities
    from database import get_db_context
    with get_db_context() as db:
        return renormalize_identities(db)


def _rederive_play_stats(conn) -> int:
    from play_stats import refresh_play_stats
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT track_id::text FROM listening_history")
        return refresh_play_stats(cur, [r[0] for r in cur.fetchall()])


def _composers_once(step):
    """A composer step in one session of the derive's own (credits works on
    the ORM session, this runner on a raw connection), committed whole."""
    import credits
    from database import get_db_context
    with get_db_context() as db:
        done = step(db, credits)
        db.commit()
    return done


def _wake_owned_canon(conn) -> int:
    from canon.content import WAKE_OWNED_SQL
    with conn.cursor() as cur:
        cur.execute(WAKE_OWNED_SQL)
        woken = cur.rowcount
    conn.commit()
    return woken


def _wake_copy_slots(conn) -> int:
    """copy_slots_v1 (COPY-SLOTS-1, B-299): the owned artists of every album
    with a copy that holds a tracklist MusicBrainz wrote, due again. Their
    canon pass takes back a minted group the apply had cleared, reads the
    copy against the album's group, and its settle puts the album's slots
    on the copy's tracks (canon.occurrence.slots_onto_copies). Nothing is
    removed here, and the work waits where the canon's passes wait. Every
    slot is MusicBrainz's since delta 093 (CARRY-BY-ID-1), which runs before
    this step on a node that takes both."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE artists ar SET last_mb_sync = NULL
             WHERE ar.last_mb_sync IS NOT NULL AND ar.id IN (
                   SELECT ta.artist_id FROM album_tracks s
                     JOIN album_variants av ON av.album_id = s.album_id
                     JOIN owned_files f ON f.album_variant_id = av.id
                     JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary')""")
        woken = cur.rowcount
    conn.commit()
    return woken


def _wake_under_a_tags_id(conn) -> dict:
    """album_ids_v1 (CANON-WHOLE-1): the artists of the files of the albums
    canon.occurrence.ids_of_a_tag names, due again. {albums, artists}."""
    from canon.occurrence import ids_of_a_tag
    from database import get_db_context
    with get_db_context() as db:
        albums = [album for album, _new in ids_of_a_tag(db)]
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE artists ar SET last_mb_sync = NULL
             WHERE ar.last_mb_sync IS NOT NULL AND ar.id IN (
                   SELECT ta.artist_id FROM album_variants av
                     JOIN owned_files f ON f.album_variant_id = av.id
                     JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                    WHERE av.album_id = ANY(%s::uuid[]))""", (albums,))
        woken = cur.rowcount
    conn.commit()
    return {"albums": len(albums), "artists": woken}


def _wake_stamped_without_facts(conn) -> int:
    """mb_facts_wake_v1: the owned artists a canon pass stamped before their
    MB facts were here. On a node holding the dump, every owned artist — its
    load woke none until 2026-12-01, and the passes of its slice-fed days had
    stamped them on a minute's slices (MASTER-PI F26); on a node fed by
    slices, those whose name no slice has answered — they had left the slice
    pool for good."""
    from canon.content import WAKE_OWNED_SQL
    from desktop.p2p import mb_slice_queries
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version'")
        if cur.fetchone() is not None:
            cur.execute(WAKE_OWNED_SQL)
        else:
            cur.execute("SELECT id::text FROM artists WHERE last_mb_sync IS NOT NULL")
            unanswered = mb_slice_queries.unanswered_artists(conn, [r[0] for r in cur.fetchall()])
            cur.execute(WAKE_OWNED_SQL + " AND ar.id::text = ANY(%s)", (sorted(unanswered),))
        woken = cur.rowcount
    conn.commit()
    return woken


def _cut_over_bindings(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM track_mbids WHERE imported")
        deleted = cur.rowcount
        cur.execute("""UPDATE track_mbids SET author_pubkey = NULL, signature = NULL,
                                              batch_root = NULL, merkle_proof = NULL
                        WHERE signature IS NOT NULL""")
        shed = cur.rowcount
    conn.commit()
    return {"imported_deleted": deleted, "own_seals_shed": shed}


# The albums a removed copy left behind while no tracklist slot said who
# wrote it (album_tracks.source, 2026-11-24): no copy, no release group, not
# a peer's or the seed's row, none of its slots a peer's. The mint always
# writes a release group, the seed and a share write `imported`, and a scan
# makes an album and its copy in one transaction — so only a copy that went
# (removed, or moved to the album its files were re-tagged to) leaves this
# shape. A leftover that has a release group cannot be told from a phantom
# and is not in it; neither is an album the seed picked (owned before the
# seed and never bound, then removed, it would have the shape): the mint and
# the album merges spare a seed's pick everywhere, and so does this.
_TRACKLIST_LEFTOVERS = """
    al.musicbrainz_id IS NULL AND NOT al.imported
    AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
    AND NOT EXISTS (SELECT 1 FROM album_tracks at WHERE at.album_id = al.id AND at.imported)
    AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)"""


def _library_folders(conn) -> dict:
    """The one folder of before as the first rows of library_folders (the
    module docstring's ledger). Idempotent by its marker; every write here
    is ON CONFLICT DO NOTHING besides."""
    import library_root
    kept: list = []
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('library_roots') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT mount, subpath, chosen_at FROM library_roots ORDER BY chosen_at DESC, id DESC")
            for mount, subpath, chosen_at in cur.fetchall():
                path = mount if not subpath else f"{mount.rstrip('/')}/{subpath}"
                if kept:
                    if any(library_root._under(path, k) or library_root._under(k, path) for k, _at in kept):
                        continue
                    cur.execute("""SELECT EXISTS (SELECT 1 FROM album_variants WHERE location = 'local'
                                                     AND (directory_path = %s OR starts_with(directory_path, %s)))""",
                                (path, path.rstrip("/") + "/"))
                    if not cur.fetchone()[0]:
                        continue
                kept.append((path, chosen_at))
            for path, chosen_at in kept:
                cur.execute("INSERT INTO library_folders (path, added_at) VALUES (%s, %s) "
                            "ON CONFLICT (path) DO NOTHING", (path, chosen_at))
            cur.execute("DROP TABLE library_roots")
        kind = library_root.kind()
        named = None
        if kind == "launcher" and settings.music_library_path:
            named = library_root.stored(settings.music_library_path)
        elif kind == "setup":
            named = library_root.env_folder()
        if named:
            cur.execute("INSERT INTO library_folders (path) VALUES (%s) ON CONFLICT (path) DO NOTHING", (named,))
            kept.append((named, None))
        cur.execute("""SELECT count(DISTINCT av.album_id) FROM album_variants av
                        WHERE av.location = 'local'
                          AND NOT EXISTS (SELECT 1 FROM library_folders lf
                                           WHERE av.directory_path = lf.path
                                              OR starts_with(av.directory_path, rtrim(lf.path, '/') || '/'))""")
        elsewhere = cur.fetchone()[0]
    conn.commit()
    library_root.invalidate()
    if elsewhere:
        logger.warning("%d album(s) lie under no folder of the library: listed in Settings › Library as "
                       "\"Elsewhere\", for the owner to forget", elsewhere)
    return {"folders": [k for k, _at in kept], "kind": kind, "elsewhere": elsewhere}


def _mark_first_steps(conn) -> list:
    """first_run_milestones_v1 (the module docstring's ledger): the first
    steps this database shows taken, as rows with no event — a folder of the
    library, a scan stamped or a file in it, a listen of this node's own
    (an imported history is no play here). Returns the steps marked."""
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO first_run_milestones (milestone)
            SELECT m::first_run_milestone FROM (VALUES
                ('folder_added', EXISTS (SELECT 1 FROM library_folders)),
                ('scan_done', EXISTS (SELECT 1 FROM user_settings WHERE key = 'library.last_scan_at')
                              OR EXISTS (SELECT 1 FROM media_files)),
                ('first_play', EXISTS (SELECT 1 FROM listening_history WHERE source = 'sautium'))
            ) AS taken(m, done)
             WHERE done
            ON CONFLICT (milestone) DO NOTHING
            RETURNING milestone::text
        """)
        marked = sorted(r[0] for r in cur.fetchall())
    conn.commit()
    return marked


def _remove_tracklist_leftovers(conn) -> dict:
    """The owner's yes of 2026-11-24 for this one step (PI-NODE-2D §6.6):
    the completion of removals he had confirmed. In one transaction, scoped
    to the albums of _TRACKLIST_LEFTOVERS and nothing else — never a
    predicate over the whole of `album_tracks` or `tracks` — their slots,
    then THEIR tracks that nothing else refers to (ORPHAN_TRACK_SQL: one
    owned on another album, with analysis, a listen or lyrics stays), then
    the albums. That is all the yes named: an artist those rows credited and
    nothing credits any more stays — a row of the shape a minted similar has,
    with its bio, tags and similars — until a removal of the owner's own
    takes it; the links and credits of a row that goes cascade with it
    (track_credits by its track; its RESTRICT is on the artist). Returns the
    counts."""
    from canon.identity import ORPHAN_TRACK_SQL
    with conn.cursor() as cur:
        cur.execute(f"SELECT al.id::text FROM albums al WHERE {_TRACKLIST_LEFTOVERS}")
        albums = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT track_id::text FROM album_tracks WHERE album_id = ANY(%s::uuid[])",
                    (albums,))
        tracks = [r[0] for r in cur.fetchall()]
        counts = {}
        cur.execute("DELETE FROM album_tracks WHERE album_id = ANY(%s::uuid[])", (albums,))
        counts["slots"] = cur.rowcount
        cur.execute(f"""DELETE FROM tracks t WHERE t.id = ANY(%s::uuid[])
                          AND {ORPHAN_TRACK_SQL.format(t='t')}""", (tracks,))
        counts["tracks"] = cur.rowcount
        cur.execute(f"""DELETE FROM albums al WHERE al.id = ANY(%s::uuid[]) AND {_TRACKLIST_LEFTOVERS}
                          AND NOT EXISTS (SELECT 1 FROM album_tracks at WHERE at.album_id = al.id)""",
                    (albums,))
        counts["albums"] = cur.rowcount
    conn.commit()
    return {k: counts[k] for k in ("albums", "slots", "tracks")}


def _clear_bio_stubs(conn) -> dict:
    """The Last.fm bios that are none (B-27): until 2026-12-05 an artist
    Last.fm knows and no one wrote about was stored with its answer's summary
    — `Read more on Last.fm`, the link line alone — as a bio, the artist page
    showed that line as one, and the embedding pass made it a chunk
    (`Artist: X. Read more on Last.fm`) near every query's top. Such a text
    is a misreading of Last.fm's answer, not a row the owner made: the layer
    is this node's own copy of Last.fm (local only, fetched again by name),
    and the retention rule's "explicit, confirmed user action" guards what
    the owner holds, which loses nothing here — the row keeps Last.fm's page
    and counts where it has them (the credit link, the rarity proxy); a row
    with no counts goes whole, its page link with it (chk_has_bio counts no
    link — the rows of an older store, 5 on the master's copy), written again
    at the bio step's next ask. Each artist is then due again by the bio
    step's own precondition (sql_queries.ARTIST_BIO_DUE) and its answer
    stored as it now is. The one predicate is lastfm.bio_text. Returns the
    counts."""
    from lastfm import bio_text
    stubs = []
    with conn.cursor(name="bio_stubs") as cur:
        cur.itersize = 2000
        cur.execute("SELECT id, summary, content FROM artist_bios WHERE source = 'lastfm' "
                    "AND (summary IS NOT NULL OR content IS NOT NULL)")
        for bio_id, summary, content in cur:
            if not bio_text(summary, content):
                stubs.append(bio_id)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM artist_bio_embeddings e USING artist_bios b "
                    "WHERE b.id = ANY(%s) AND e.artist_id = b.artist_id", (stubs,))
        chunks = cur.rowcount
        cur.execute("DELETE FROM artist_bios WHERE id = ANY(%s) "
                    "AND listeners IS NULL AND playcount IS NULL", (stubs,))
        removed = cur.rowcount
        cur.execute("UPDATE artist_bios SET summary = NULL, content = NULL WHERE id = ANY(%s)",
                    (stubs,))
        cleared = cur.rowcount
    conn.commit()
    return {"stubs": len(stubs), "texts_cleared": cleared, "rows_removed": removed,
            "chunks_removed": chunks}


def _mark_folded_asks(conn) -> dict:
    """lastfm_folded_ask_v1 (2026-12-11, LASTFM-MBID-1, B-407): Last.fm is
    asked an artist's name with its typographic marks folded from now on
    (lastfm.asked_name), and its canonical page is the folded spelling's —
    the typographic one a small page of its own, most often with no bio. Every
    artist whose name the fold changes and who holds anything Last.fm
    answered under the old spelling (a bio row, tags, a verdict, a similar
    list's stamp) is marked `reask` once: each of his calls is due again
    (sql_queries.ARTIST_REASK), asked when his page opens, playback shows him
    or the top set takes him, and Last.fm's word spends the mark. No text is
    taken: a stored bio stays until an answer brings another. His similars'
    stamp goes, so getSimilar is asked again after a re-ask of the bio
    alone."""
    from lastfm import FOLDED_MARKS
    with conn.cursor() as cur:
        cur.execute("""
            WITH asked AS (
                SELECT a.id FROM artists a
                 WHERE a.name ~ %(marks)s
                   AND (a.last_similar_sync IS NOT NULL
                        OR EXISTS (SELECT 1 FROM artist_bios ab
                                    WHERE ab.artist_id = a.id AND ab.source = 'lastfm')
                        OR EXISTS (SELECT 1 FROM artist_tags t
                                    WHERE t.artist_id = a.id AND t.source = 'lastfm')
                        OR EXISTS (SELECT 1 FROM external_metadata em
                                    WHERE em.entity_type = 'artist' AND em.entity_id = a.id::text
                                      AND em.source = 'lastfm'))),
            marked AS (
                INSERT INTO external_metadata (entity_type, entity_id, source, metadata_type, data)
                SELECT 'artist', id::text, 'lastfm', 'reask', '{}'::jsonb FROM asked
                ON CONFLICT (entity_type, entity_id, source, metadata_type) DO NOTHING
                RETURNING 1),
            unstamped AS (
                UPDATE artists a SET last_similar_sync = NULL
                  FROM asked WHERE a.id = asked.id AND a.last_similar_sync IS NOT NULL
                RETURNING 1)
            SELECT (SELECT count(*) FROM marked), (SELECT count(*) FROM unstamped)""",
                    {"marks": f"[{FOLDED_MARKS}]"})
        marked, unstamped = cur.fetchone()
    conn.commit()
    return {"marked": marked, "similar_unstamped": unstamped}


def _remove_genius_lyrics(conn) -> dict:
    """Genius's lyrics, taken once (`genius_lyrics_removed_v1`, LYRICS-2):
    Genius's terms forbid the scraping that fetched them and any AI use, an
    embedding or a text read to the assistant's provider included (LYRICS-1
    § 2.3). Rows the owner sees — a lyric the assistant reads, a hit of the
    lyrics search — so it is his yes for this one named step (2026-12-11),
    not a rule. In order:
      - the lyric vectors of every track holding a Genius text: a vector
        names no source, so one that may be Genius's goes; a track with
        LRCLIB's text too has its vector made again from it by the
        lyrics_emb step;
      - Genius's rows of track_lyrics, a text or an instrumental mark;
      - LRCLIB's verdict on each track whose lyrics were Genius's alone —
        mostly a miss of March 2026 that would keep it out for good: such a
        track has no lyrics yet, asked again when it plays or is opened
        (lrclib.ask) or by the whole-library switch;
      - Genius's fetch states and its cooldown row.
    A second run finds nothing. Returns the counts."""
    with conn.cursor() as cur:
        cur.execute("""
            WITH gone AS (
                DELETE FROM lyrics_embeddings le USING track_lyrics tl
                 WHERE tl.track_id = le.track_id AND tl.source = 'genius'
                   AND tl.plain_lyrics IS NOT NULL
                RETURNING le.track_id)
            SELECT count(*), count(DISTINCT track_id) FROM gone""")
        chunks, vector_tracks = cur.fetchone()
        cur.execute("""
            WITH gone AS (
                DELETE FROM track_lyrics WHERE source = 'genius'
                RETURNING track_id, plain_lyrics IS NOT NULL AS has_text),
            alone AS (
                SELECT g.track_id FROM gone g
                 WHERE NOT EXISTS (SELECT 1 FROM track_lyrics tl
                                    WHERE tl.track_id = g.track_id AND tl.source <> 'genius')),
            reopened AS (
                DELETE FROM external_metadata em USING alone a
                 WHERE em.entity_type = 'track' AND em.entity_id = a.track_id::text
                   AND em.source = 'lrclib' AND em.metadata_type = 'lyrics'
                RETURNING 1)
            SELECT (SELECT count(*) FROM gone),
                   (SELECT count(*) FROM gone WHERE has_text),
                   (SELECT count(*) FROM alone),
                   (SELECT count(*) FROM reopened)""")
        rows, texts, alone, reopened = cur.fetchone()
        cur.execute("DELETE FROM external_metadata WHERE source = 'genius'")
        states = cur.rowcount
        cur.execute("DELETE FROM external_api_cooldown WHERE source = 'genius'")
    conn.commit()
    return {"rows": rows, "texts": texts, "vector_tracks": vector_tracks, "chunks": chunks,
            "tracks_without_lyrics": alone, "lrclib_verdicts_cleared": reopened,
            "fetch_states": states}


def _repair_naive_listen_times(conn) -> int:
    from play_stats import refresh_play_stats, repair_naive_listen_times
    with conn.cursor() as cur:
        tracks = repair_naive_listen_times(cur)
        refresh_play_stats(cur, tracks)
    conn.commit()
    return len(tracks)


def _lyrics_text_hashes(conn) -> int:
    """The text's source and hash of each lyric vector made before either
    was kept (`lyrics_text_hashes_v1`, 2026-12-12, LYRICS-VEC-1): recomputed
    from the text the lyrics step would choose for its track now
    (lyrics_embeddings.pending_sql, CHOSEN_ORDER) — on the master's copy the
    one text each held (no track had two sources). A vector whose text is
    gone keeps neither, and is never signed nor served. Returns the tracks
    set."""
    from lyrics_embeddings import CHOSEN_ORDER, pending_sql, text_sha256
    with conn.cursor() as cur:
        cur.execute(f"""SELECT x.track_id::text, x.source, x.plain_lyrics
                          FROM ({pending_sql(force=True)} {CHOSEN_ORDER}) x
                         WHERE EXISTS (SELECT 1 FROM lyrics_embeddings le
                                        WHERE le.track_id = x.track_id
                                          AND le.text_sha256 IS NULL)""")
        chosen = [(t, source, text_sha256(plain)) for t, source, plain in cur.fetchall()]
        psycopg2.extras.execute_values(cur, """
            UPDATE lyrics_embeddings le SET text_source = v.source, text_sha256 = v.sha
              FROM (VALUES %s) AS v(track_id, source, sha)
             WHERE le.track_id = v.track_id::uuid AND le.text_sha256 IS NULL""",
            chosen, page_size=500)
    conn.commit()
    return len(chosen)


def _reopen_waiting_scrobble_names(conn) -> int:
    """Every name with scrobbles still waiting is due again, under the rules
    it was not tried by yet: the folded title key (scrobble_title_key_v1); a
    credit read as a file's tag artist is, a song's recording without a length
    passed over for one that has it (scrobble_credit_v1). The resolver's
    consumer starts on them at startup."""
    with conn.cursor() as cur:
        cur.execute("UPDATE pending_scrobble_artists SET checked_at = NULL "
                    "WHERE checked_at IS NOT NULL")
        reopened = cur.rowcount
    conn.commit()
    return reopened


def _drop_sub_floor_analysis(conn) -> dict:
    """The node's own analysis of owned material under the floor — rows the
    passes no longer produce and the coverage figures no longer count, left
    from before the floor existed (twenty stings and intros on the master).
    The track set is the queues' own rule (the analysis-source file under
    MIN_MATERIAL_SECONDS); only file-backed first-hand rows and unlinked
    legacy rows go — an imported row describes a peer's material, a stream
    row its own. Deleting sealed rows is fine: a seal is per row, and a
    signing batch stays valid for its other leaves."""
    from provenance import ANALYSIS_KINDS, MIN_MATERIAL_SECONDS
    own_file = """(x.analysis_source_id IS NULL
                   OR EXISTS (SELECT 1 FROM analysis_sources src
                               WHERE src.id = x.analysis_source_id
                                 AND NOT src.imported
                                 AND src.media_file_id IS NOT NULL))"""
    counts = {}
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE sub_floor ON COMMIT DROP AS
            SELECT DISTINCT mf.track_id FROM media_files mf
             WHERE mf.is_analysis_source AND mf.duration_seconds < %(min)s
        """, {"min": MIN_MATERIAL_SECONDS})
        for table in ANALYSIS_KINDS:
            cur.execute(f"""
                DELETE FROM {table} x USING sub_floor s
                 WHERE x.track_id = s.track_id AND {own_file}""")
            counts[table] = cur.rowcount
        cur.execute("""
            DELETE FROM analysis_sources src USING sub_floor s
             WHERE src.track_id = s.track_id
               AND NOT src.imported AND src.media_file_id IS NOT NULL""")
        counts["analysis_sources"] = cur.rowcount
    conn.commit()
    return counts



def _repair_off_grid(conn) -> dict:
    """The node's own grids off their declaration's windows
    (sync_queries.off_grid_sql): segments cut from a longer copy of the
    track than the source row the embedding links to — every peer's gate
    refuses them, at every pull (the master's 35 of 2026-07, CANON-SYNC-1
    §4). Each is re-pointed to the track's first-hand file row its segments
    fit, the shortest such (the copy they were cut from is the shortest
    that holds them), and its seals shed for the notary's wake to sign the
    declaration they were made from; one that fits no row of its track is
    deleted, and the sonic pass analyses the track again. An imported grid
    is its author's and is never touched — its seals bind what its author
    declared."""
    from desktop.p2p.sync_queries import GRID_WINDOW_S, MAX_GRID_WINDOWS, off_grid_sql
    fits = (f"LEAST(GREATEST(1, f.duration_seconds / {GRID_WINDOW_S}) + 1, {MAX_GRID_WINDOWS})"
            " > g.top")
    with conn.cursor() as cur:
        cur.execute(f"""
            CREATE TEMP TABLE off_grid ON COMMIT DROP AS
            SELECT e.id, e.track_id,
                   (SELECT max(es.segment_index) FROM embedding_segments es
                     WHERE es.embedding_id = e.id) AS top
              FROM embeddings e JOIN analysis_sources s ON s.id = e.analysis_source_id
             WHERE NOT s.imported AND {off_grid_sql("e", "s")}""")
        cur.execute(f"""
            CREATE TEMP TABLE off_grid_fit ON COMMIT DROP AS
            SELECT g.id, (SELECT f.id FROM analysis_sources f
                           WHERE f.track_id = g.track_id AND NOT f.imported
                             AND f.media_file_id IS NOT NULL AND f.duration_seconds > 0
                             AND {fits}
                           ORDER BY f.duration_seconds, f.id LIMIT 1) AS source
              FROM off_grid g""")
        cur.execute("""
            UPDATE embeddings e SET analysis_source_id = x.source
              FROM off_grid_fit x WHERE e.id = x.id AND x.source IS NOT NULL""")
        repointed = cur.rowcount
        cur.execute("""
            UPDATE embedding_segments es
               SET author_pubkey = NULL, signature = NULL, batch_root = NULL, merkle_proof = NULL
              FROM off_grid_fit x WHERE es.embedding_id = x.id AND x.source IS NOT NULL""")
        shed = cur.rowcount
        cur.execute("""
            DELETE FROM embeddings e USING off_grid_fit x
             WHERE e.id = x.id AND x.source IS NULL""")
        deleted = cur.rowcount
    conn.commit()
    return {"repointed": repointed, "segment_seals_shed": shed, "deleted": deleted}


def _drop_streams_off_length(conn) -> dict:
    """The node's own analysis of a stream whose declared length fits none
    of the lengths the catalogue lists its track at (album_tracks.length_ms,
    within streaming.base's same-recording tolerance): another recording the
    resolve took for this one before its length gate (2026-08-29) — 77
    tracks on the master's copy, none owned (CANON-SYNC-1 §3.1). The records
    and the source row go; the stream played again is analysed again. A
    track the catalogue lists at no length is left as it is: nothing says it
    is another recording. Imported records are their authors' to drop."""
    from provenance import ANALYSIS_KINDS
    from streaming.base import TOLERANCE_FLOOR_S, TOLERANCE_SHARE
    counts = {}
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE stream_off_length ON COMMIT DROP AS
            SELECT s.id FROM analysis_sources s
             WHERE s.provider_id IS NOT NULL AND NOT s.imported
               AND s.duration_seconds IS NOT NULL
               AND EXISTS (SELECT 1 FROM album_tracks a
                            WHERE a.track_id = s.track_id AND a.length_ms IS NOT NULL)
               AND NOT EXISTS (SELECT 1 FROM album_tracks a
                                WHERE a.track_id = s.track_id AND a.length_ms IS NOT NULL
                                  AND abs(s.duration_seconds - a.length_ms / 1000.0)
                                      <= greatest(%(floor)s, %(share)s * a.length_ms / 1000.0))""",
                    {"floor": TOLERANCE_FLOOR_S, "share": TOLERANCE_SHARE})
        for table in ANALYSIS_KINDS:
            cur.execute(f"""
                DELETE FROM {table} x USING stream_off_length g
                 WHERE x.analysis_source_id = g.id""")
            counts[table] = cur.rowcount
        # A row other rows of its material point to stays: its delete would
        # set them loose (ON DELETE SET NULL), one group made several.
        cur.execute("""
            DELETE FROM analysis_sources s USING stream_off_length g
             WHERE s.id = g.id
               AND NOT EXISTS (SELECT 1 FROM analysis_sources m WHERE m.material_of = s.id)""")
        counts["analysis_sources"] = cur.rowcount
    conn.commit()
    return counts

def _scrub_support_records(conn) -> dict:
    """What was kept for support before its text was scrubbed — every event
    here, and on the master every report received — through the scrubber the
    recorder and the master's ingest now apply (diag_protocol.scrub_detail),
    so nothing stored for support names a path, an address or an email."""
    from psycopg2.extras import Json, execute_batch

    from desktop.p2p.diag_protocol import scrub_detail
    counts = {}
    with conn.cursor() as cur:
        for table in ("diag_events", "support_reports"):
            cur.execute(f"SELECT id, detail FROM {table}")
            changed = [(Json(clean), rid) for rid, detail in cur.fetchall()
                       if (clean := scrub_detail(detail)) != detail]
            execute_batch(cur, f"UPDATE {table} SET detail = %s WHERE id = %s", changed,
                          page_size=500)
            counts[table] = len(changed)
        # A bundle collected before, staged and not yet uploaded, was not
        # scrubbed and is boxed: it never leaves (resumable_warrants skips it).
        cur.execute("""
            UPDATE diag_warrants SET error = 'withdrawn: collected before support bundles were scrubbed'
             WHERE collected_at IS NOT NULL AND uploaded_at IS NULL AND error IS NULL""")
        counts["staged_bundles_withdrawn"] = cur.rowcount
    conn.commit()
    return counts


def _recollect_staged_bundles(conn) -> dict:
    """A bundle collected and staged, not yet sent, counts for nothing: it
    was collected before the person decided on the content scopes, and even
    a request for facts about the node alone carried the events' log tails.
    Its warrant is collected again on its next delivery — one that names a
    content scope only once the person decided (diag_events.AWAITS_THE_PERSON)
    — unless the switch moved since its collection or decision: that one the
    switch withdrew, and it is closed, never collected again."""
    from desktop.p2p.diag_events import SWITCH_ALLOWS, WITHDRAWN
    staged = "collected_at IS NOT NULL AND uploaded_at IS NULL AND error IS NULL"
    with conn.cursor() as cur:
        cur.execute(f"""
            UPDATE diag_warrants SET error = %s
             WHERE {staged}
               AND NOT {SWITCH_ALLOWS.format(since="coalesce(decided_at, collected_at)")}
        """, (WITHDRAWN,))
        counts = {"withdrawn": cur.rowcount}
        cur.execute(f"UPDATE diag_warrants SET collected_at = NULL, size_bytes = NULL WHERE {staged}")
        counts["recollected"] = cur.rowcount
    conn.commit()
    return counts


def _rebuild_slices(conn) -> dict:
    """The catalogue rows of a node without the dump rebuilt from the slices
    it keeps (desktop/p2p/slice_rebuild.py): the import's rules apply to rows
    that landed before them, and every blob kept before the subject index
    existed is indexed and its carried MBIDs noted. Asked for here and run by
    the backend's rebuilder once it is up — the start never waits on the
    loader's lock a slice import or a load holds. A dump node's own cache is
    no slice of anyone's, and the rebuild leaves a dump node alone."""
    from desktop.p2p import slice_rebuild
    with conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM mb_slice_blobs)")
        if not cur.fetchone()[0]:
            return {}
    slice_rebuild.request(conn, "upgrade")
    conn.commit()
    return {"requested": True}


def _mark_local_slices(conn) -> dict:
    """The slice blobs this node kept before a blob came to carry its origin
    (2026-11-14) marked once by the rules a fetch reads now
    (mb_slice_queries / lb_slice_queries LOCAL_ONLY_SQL): those that name
    the imported history serve this node alone from here on (a lookup of the
    owner's own before then left nothing to tell it by, an opened page's
    ListenBrainz statistics aside). Every blob of a family is a fetched one on a node without
    that family's dump, whatever its `relay` says — the column came with no
    backfill (052), so a blob kept before it names none. A dump node's are
    its own builds, nobody's history: each load empties the family's blobs
    (an MB load keeps those of its own version, and a dump node passes
    another author's on only rebuilt as its own) — what an MB dump node kept
    from before its load that it did not build (no match key) goes, as a load
    drops it now: one a same-account sibling built would pass for its own."""
    from desktop.p2p import lb_slice_queries, mb_slice_queries
    out = {}
    with conn.cursor() as cur:
        if not mb_slice_queries.local_dump_available(conn):
            cur.execute("UPDATE mb_slice_blobs b SET local_only = "
                        + mb_slice_queries.LOCAL_ONLY_SQL.format(nk="b.name_key"))
            out["mb_marked"] = cur.rowcount
        else:
            cur.execute("DELETE FROM mb_slice_blobs WHERE match_key IS NULL")
            out["mb_dropped"] = cur.rowcount
        if not lb_slice_queries.local_dump_available(conn):
            cur.execute("UPDATE lb_slice_blobs b SET local_only = "
                        + lb_slice_queries.LOCAL_ONLY_SQL.format(mbid="b.artist_mbid"))
            out["lb_marked"] = cur.rowcount
        cur.execute("SELECT (SELECT count(*) FROM mb_slice_blobs WHERE local_only), "
                    "       (SELECT count(*) FROM lb_slice_blobs WHERE local_only)")
        out["mb_local"], out["lb_local"] = cur.fetchone()
    conn.commit()
    return out


def _cut_slice_records(conn) -> dict:
    """What a node kept of who asked which artists, cut once (2026-11-14):
    the contact rows of the requests about artists (slices of either family,
    the catalogue search — each with its requester's key and address and the
    moment it asked; the code keeps none from now on), the builds a dump
    node kept under a requester's spelling rather than one MusicBrainz spells
    (mb_slice_queries.MUSICBRAINZ_NAME_SQL), and the moment of each kept
    build's first ask, of each check of a kept blob and of each check's
    plan — another node's ask drew it —, left to the day."""
    from desktop.p2p import contact_log, lb_slice_queries, mb_slice_queries
    out = {}
    with conn.cursor() as cur:
        cur.execute("DELETE FROM p2p_contact_events WHERE endpoint = ANY(%s)",
                    (sorted(contact_log.ARTIST_FAMILIES),))
        out["contact_rows"] = cur.rowcount
        if mb_slice_queries.local_dump_available(conn):
            cur.execute("DELETE FROM mb_slice_blobs b WHERE b.match_key IS NOT NULL AND NOT "
                        + mb_slice_queries.MUSICBRAINZ_NAME_SQL.format(nk="b.name_key"))
            out["spellings_dropped"] = cur.rowcount
        cur.execute("UPDATE mb_slice_blobs SET created_at = date_trunc('day', created_at) "
                    "WHERE match_key IS NOT NULL")
        out["mb_builds_dated"] = cur.rowcount
        if lb_slice_queries.local_dump_available(conn):
            cur.execute("UPDATE lb_slice_blobs SET created_at = date_trunc('day', created_at) "
                        "WHERE relay IS NULL")
            out["lb_builds_dated"] = cur.rowcount
        out["checks_dated"] = 0
        for table in ("mb_slice_blobs", "lb_slice_blobs"):
            cur.execute(f"UPDATE {table} SET checked_at = date_trunc('day', checked_at) "
                        "WHERE checked_at IS NOT NULL")
            out["checks_dated"] += cur.rowcount
        cur.execute("UPDATE slice_check_plans SET planned_at = date_trunc('day', planned_at)")
        out["plans_dated"] = cur.rowcount
    conn.commit()
    return out


def _bind_master_stub(conn) -> int:
    """The support contact, where it still waits for its key with none
    named (seeded or added before contacts carried a fingerprint), bound to
    the master's own: a key that merely shares the 48 bits of its code
    resolves it no more."""
    from master_node import MASTER_INVITE_CODE, MASTER_PUBKEY_HEX
    if not (MASTER_INVITE_CODE and MASTER_PUBKEY_HEX):
        return 0
    from desktop.p2p import chat_wire
    with conn.cursor() as cur:
        cur.execute("UPDATE friends SET key_fingerprint = %s WHERE public_key_hex = %s AND key_fingerprint IS NULL",
                    (bytes.fromhex(chat_wire.key_fingerprint(MASTER_PUBKEY_HEX)),
                     f"pending:{MASTER_INVITE_CODE}"))
        bound = cur.rowcount
    conn.commit()
    return bound


def _own_keys() -> frozenset:
    """This node's keys, lower-case hex: the one sign() signs with
    (p2p_identity.load_signing_key) and every key it retired (node_info.json's
    `previous`, witness.own_keys); empty when no identity resolves. No
    certificate is read for a key: one left in the identity folder from an
    earlier identity names that identity's key, and the folder's certificate
    counts only when it names the key that signs."""
    from pathlib import Path

    from desktop.p2p import witness
    from p2p_identity import load_signing_key
    from sign_audio import _pubkey_hex
    key = load_signing_key(settings)
    if key is None:
        return frozenset()
    folder = Path(settings.p2p_identity_dir) if settings.p2p_identity_dir else None
    return witness.own_keys(_pubkey_hex(key), folder)


# A record's seal names its author: one of the node's keys, or another's.
_OTHERS = ("({t}.signature IS NOT NULL"
           " AND NOT lower({t}.author_pubkey) = ANY(CAST(:keys AS text[])))")

def _split_flipped(db, keys: list) -> dict:
    """The grids another author sealed under this node's own source row — a
    registration flipped an imported row first-hand until 2026-11-10
    (provenance) — moved to that row's imported twin: the same declaration,
    imported, put in the first-hand row's group. Only a bundle every segment
    of which another key sealed moves: one holding a segment of this node's
    key or an unsealed one is no author's whole record, and is deleted — the
    passes derive it again from a file here, or a pull brings it back (a
    stream row's, which nothing here re-derives). The flip wrote this node's
    duration over the author's, and a seal binds the author's: a bundle whose
    seals do not verify under the twin's declaration is deleted too, and its
    next pull brings it under its author's."""
    from sqlalchemy import text

    import record_sig as rs
    from sign_audio import _vector_bytes
    others = _OTHERS.format(t="es")
    flipped = db.execute(text(f"""
        SELECT e.id, e.track_id::text AS track, e.model_id::text AS model, s.chromaprint,
               s.duration_seconds, s.grid_version, COALESCE(s.material_of, s.id) AS root,
               bool_and({others}) AS whole
          FROM embeddings e JOIN analysis_sources s ON s.id = e.analysis_source_id
          JOIN embedding_segments es ON es.embedding_id = e.id
         WHERE NOT s.imported
         GROUP BY e.id, s.id
        HAVING bool_or({others})
         ORDER BY e.id"""), {"keys": keys}).fetchall()
    moved = failed = mixed = 0
    for f in flipped:
        if not f.whole:
            db.execute(text("DELETE FROM embeddings WHERE id = :e"), {"e": f.id})
            mixed += 1
            continue
        twin = db.execute(text("""
            INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, grid_version,
                                          imported, material_of)
            VALUES (CAST(:t AS uuid), :fp, :dur, :grid, true, :root)
            ON CONFLICT (track_id, chromaprint_key, duration_seconds, imported, copy_rank) DO NOTHING
            RETURNING id"""), {"t": f.track, "fp": f.chromaprint, "dur": f.duration_seconds,
                               "grid": f.grid_version, "root": f.root}).scalar()
        if twin is None:
            twin = db.execute(text("""
                SELECT id FROM analysis_sources
                 WHERE track_id = CAST(:t AS uuid) AND chromaprint = :fp AND imported
                   AND duration_seconds IS NOT DISTINCT FROM :dur"""),
                {"t": f.track, "fp": f.chromaprint, "dur": f.duration_seconds}).scalar()
        db.execute(text("UPDATE embeddings SET analysis_source_id = :twin WHERE id = :e"),
                   {"twin": twin, "e": f.id})
        segments = db.execute(text("""
            SELECT segment_index, vector::text AS vec, author_pubkey, signature
              FROM embedding_segments WHERE embedding_id = :e AND signature IS NOT NULL"""),
            {"e": f.id}).fetchall()
        if all(rs.verify(rs.segment_payload(
                s.author_pubkey, f.track, f.chromaprint, f.duration_seconds, f.model,
                s.segment_index, rs.vector_hash(_vector_bytes(s.vec)),
                grid_version=f.grid_version), s.signature, s.author_pubkey) for s in segments):
            moved += 1
        else:
            db.execute(text("DELETE FROM embeddings WHERE id = :e"), {"e": f.id})
            failed += 1
    return {"bundles_split": moved, "bundles_failing_the_twin": failed,
            "bundles_mixed_deleted": mixed}


def _reseal_analysis_records() -> dict:
    """The cutover to the per-kind records (record_sig: features v4,
    instruments v1), at the node's first start on that release, in one
    transaction; no audio decoded. Delta 056 copied every features row's
    instruments into track_instruments, unsigned; this step tells the node's
    own records from another author's by the seal, with the node's keys:

      - kept is a features row no other key sealed and no imported source
        holds — unsealed, or sealed by one of this node's keys, under a
        first-hand source or under none; every other row goes, with the
        instruments copied from it (and any instruments row another key
        sealed or an imported source holds): a row under an imported source
        goes even when this node's key sealed it — a node of the same
        account shares the key, and sign() never re-signs under an imported
        source. Deleted, a row is either the node's own pass's work (it holds
        the file) or comes again from its author;
      - every seal left on a features row is shed (a v3 seal), for the
        notary's startup wake to sign the features in v4 and the instruments
        in v1 (sign_audio);
      - the grids another key sealed whole under a first-hand row are split
        back onto that row's imported twin, and one that also holds a
        segment of this node's or an unsealed one is deleted
        (_split_flipped);
      - the source rows from before the material groups are joined
        (provenance.join_existing_rows);
      - a grid all unsealed under an imported row, on a track with an
        analysis-source file here, goes: an import arrives sealed, so it is
        this node's own analysis an identity merge re-pointed onto the
        imported row before a shed unsealed it (or a foreign one a shed
        unsealed — the two cannot be told apart), never re-signed and never
        re-derived as it stood; deleted, the passes derive it again.

    It fails closed: with no key resolving while records no imported source
    holds carry seals, the node had an identity the step cannot see (an
    environment not where it looks), and deciding would delete the node's
    own sealed records as another's — `done` False, an error logged, no
    marker, and the next start tries again. A node whose records carry no
    such seal never had a key, and the step runs. Counts what it did, and
    the first-hand embeddings without segments (no segment, no derived
    zero-shot values)."""
    from sqlalchemy import text

    import provenance
    from database import SessionLocal
    from desktop.node_identity import SEALED_FIRST_HAND_SQL

    keys = sorted(_own_keys())
    started = time.monotonic()
    db = SessionLocal()
    try:
        # Seals on records no imported source holds — the node's own, unless
        # it never had a key: what deciding without the node's keys would
        # take for another author's.
        if not keys and db.execute(text(SEALED_FIRST_HAND_SQL)).scalar():
            logger.error("the analysis records are not re-sealed: records no imported source holds "
                         "carry seals, and no key of this node resolves (its identity folder holds "
                         "none) — the node's own would go as another's; the next "
                         "start tries again")
            return {"done": False, "keys": 0}
        p = {"keys": keys}
        db.execute(text(f"""
            CREATE TEMP TABLE records_v4_gone ON COMMIT DROP AS
            SELECT a.id, a.track_id FROM audio_features a
              LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
             WHERE {_OTHERS.format(t='a')} OR s.imported"""), p)
        counts = {"keys": len(keys)}
        counts["features_deleted"] = db.execute(text(
            "DELETE FROM audio_features a USING records_v4_gone g WHERE a.id = g.id")).rowcount
        counts["instruments_deleted"] = db.execute(text(f"""
            DELETE FROM track_instruments t
             WHERE t.track_id IN (SELECT track_id FROM records_v4_gone)
                OR {_OTHERS.format(t='t')}
                OR EXISTS (SELECT 1 FROM analysis_sources s
                            WHERE s.id = t.analysis_source_id AND s.imported)"""), p).rowcount
        counts["features_kept"] = db.execute(text("SELECT count(*) FROM audio_features")).scalar()
        counts["feature_seals_shed"] = db.execute(text("""
            UPDATE audio_features
               SET author_pubkey = NULL, signature = NULL, batch_root = NULL, merkle_proof = NULL
             WHERE signature IS NOT NULL""")).rowcount
        counts.update(_split_flipped(db, keys))
        counts["sources_joined"] = provenance.join_existing_rows(db)
        counts["unsealed_under_imported_deleted"] = db.execute(text("""
            DELETE FROM embeddings e USING analysis_sources s
             WHERE s.id = e.analysis_source_id AND s.imported
               AND EXISTS (SELECT 1 FROM embedding_segments es WHERE es.embedding_id = e.id)
               AND NOT EXISTS (SELECT 1 FROM embedding_segments es
                                WHERE es.embedding_id = e.id AND es.signature IS NOT NULL)
               AND EXISTS (SELECT 1 FROM media_files f
                            WHERE f.track_id = e.track_id AND f.is_analysis_source)""")).rowcount
        counts["own_embeddings_without_segments"] = db.execute(text("""
            SELECT count(*) FROM embeddings e JOIN analysis_sources s ON s.id = e.analysis_source_id
             WHERE NOT s.imported
               AND NOT EXISTS (SELECT 1 FROM embedding_segments es
                                WHERE es.embedding_id = e.id)""")).scalar()
        db.commit()
    finally:
        db.close()
    return {"done": True, **counts, "seconds": round(time.monotonic() - started, 1)}


def _load_zero_shot_labels(conn) -> dict:
    """The release's label embeddings into zero_shot_labels, and the scores
    of every embedding that has segments (zero_shot_derive — the triggers'
    own derivation). The labels' model row is made here when the node has
    none yet: a fresh node gets it at its first analysis or import, and the
    labels reference it now. The lock keeps segment writers out from before
    the labels exist until they are committed with the scores: an import
    committing in between would have run its trigger with no labels, after
    this step's snapshot. One transaction; run again, it writes the same
    rows.

    `unscored` counts the bundles the derivation gave nothing: those holding
    a segment that is not a unit vector, which no later write will score
    either. A row holding the model's name under another id (an import of a
    release that took a peer's word for the pair) leaves the step undone —
    `loaded` False, no marker, the next start tries again — and the node
    without derived scores, not without its start."""
    import base64

    from psycopg2.extras import execute_values

    import zero_shot
    from record_sig import vector_from_bytes
    from uuid_utils import embedding_model_uuid

    doc = zero_shot.load_labels()
    model_id = str(embedding_model_uuid(doc["model"]))
    labels = [(model_id, label_set, label["key"], label["prompt"],
               str(vector_from_bytes(base64.b64decode(label["vector"]))))
              for label_set, members in doc["sets"].items() for label in members]
    started = time.monotonic()
    with conn.cursor() as cur:
        cur.execute("SELECT id::text FROM embedding_models WHERE name = %s AND id <> %s",
                    (doc["model"], model_id))
        other = cur.fetchone()
        if other:
            conn.rollback()
            logger.error("the zero-shot labels are not loaded: embedding_models holds the name %s "
                         "under %s, not under the id of that name (%s); moods, the vocal score and "
                         "danceability stay underived until that row is gone",
                         doc["model"], other[0], model_id)
            return {"loaded": False, "model_named_under": other[0]}
        cur.execute("""
            INSERT INTO embedding_models (id, name, description, dimension, logit_scale)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET logit_scale = EXCLUDED.logit_scale
        """, (model_id, doc["model"], f"CLAP audio embedding model ({doc['dimension']}d)",
              doc["dimension"], doc["logit_scale"]))
        cur.execute("LOCK TABLE embedding_segments IN SHARE ROW EXCLUSIVE MODE")
        execute_values(cur, """
            INSERT INTO zero_shot_labels (model_id, label_set, key, prompt, vector) VALUES %s
            ON CONFLICT (model_id, key) DO UPDATE
               SET label_set = EXCLUDED.label_set, prompt = EXCLUDED.prompt,
                   vector = EXCLUDED.vector
        """, labels, template="(%s, %s::zero_shot_set, %s, %s, %s::vector)")
        cur.execute("""
            INSERT INTO zero_shot_scores (embedding_id, label_id, score)
            SELECT d.embedding_id, d.label_id, d.score
              FROM zero_shot_derive(ARRAY(SELECT e.id FROM embeddings e
                                           WHERE e.model_id = %s)) d
            ON CONFLICT (embedding_id, label_id) DO UPDATE SET score = EXCLUDED.score
        """, (model_id,))
        scores = cur.rowcount
        cur.execute("""
            SELECT count(*) FROM embeddings e
             WHERE e.model_id = %s
               AND EXISTS (SELECT 1 FROM embedding_segments es WHERE es.embedding_id = e.id)
               AND NOT EXISTS (SELECT 1 FROM zero_shot_scores s WHERE s.embedding_id = e.id)
        """, (model_id,))
        unscored = cur.fetchone()[0]
    conn.commit()
    if unscored:
        logger.warning("%d bundles hold a segment that is not a unit vector: they have no "
                       "derived scores", unscored)
    return {"loaded": True, "labels": len(labels), "scores": scores, "unscored": unscored,
            "seconds": round(time.monotonic() - started, 1)}


def _assistant_role(conn) -> None:
    """The cluster administrator's part of the assistant's login
    (desktop/db_init.ASSISTANT_ROLE): the login itself, and large objects
    taken from PUBLIC in this database — here when this node's own role is
    that administrator (Docker's bootstrap superuser), else the launcher's
    setup did both before the backend started. Before the migrations, whose
    runner states the login's grants."""
    with conn.cursor() as cur:
        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if cur.fetchone()[0]:
            db_init.ensure_assistant_role(cur, settings.postgres_password)
            db_init.revoke_large_object_creation(cur)
    conn.commit()


def say_database_drift(dsn: str = "") -> dict:
    """The database's drift (db_init.database_drift), said in the log at the
    node's start, before anything writes, and never mended here: the detail of
    its `database.drift` event, which the start records once the migrations
    made the table ({} where there is none). A database that reads no letter
    outside ASCII on a server that does — a launcher's backup restored here
    by a release before 0.3.19 — is a line of the log alone."""
    conn = psycopg2.connect(dsn or settings.database_url)
    try:
        with conn.cursor() as cur:
            cur.execute(db_init.DRIFT_SQL)
            made, actual, catalog, library, server = cur.fetchone()
            cur.execute("""SELECT d.datctype = ANY(%(c)s) AND t.datctype <> ALL(%(c)s)
                             FROM pg_database d, pg_database t
                            WHERE d.datname = current_database() AND t.datname = 'template0'""",
                        {"c": list(db_init.C_LETTERS)})
            letterless = cur.fetchone()[0]
    finally:
        conn.close()
    drift = db_init.database_drift(made, actual, catalog, library)
    if "collation" in drift:
        logger.warning("the database was made under collation version %s and its server sorts by %s: its "
                       "text indexes can miss or misorder rows until they are rebuilt (REINDEX, then ALTER "
                       "DATABASE … REFRESH COLLATION VERSION) — a step the node never takes by itself",
                       made, actual)
    if "vector" in drift:
        logger.warning("the database's vector extension is %s and %s: the extension may name functions "
                       "the library running it does not have", catalog,
                       f"its library {library}" if library else "no vector library is installed")
    if letterless:
        logger.warning("the database was restored under LC_CTYPE C: fuzzy matching sees no letter outside "
                       "ASCII in it — a backup of this node restored on it makes the database anew with its "
                       "server's letters")
    return {**drift, "server": server} if drift else {}


# The steps' session, by name, for as long as they run: a node that does not
# answer yet and one that hangs look alike to who waits for it — the host
# agent's update, the console set-up — and this says which it is
# (scripts/host_agent._through_steps reads it; a test holds the two together)
STEPS_APP = "sautium-one-time-steps"


def _say_connections(conn) -> None:
    """A server that takes fewer connections than the node may open, said at
    the start: it is no compose file's of ours and no launcher's cluster, and
    past its number it refuses whoever asks next, the music too."""
    with conn.cursor() as cur:
        cur.execute("SELECT current_setting('max_connections')::int")
        takes = cur.fetchone()[0]
    if takes < db_init.MAX_CONNECTIONS:
        logger.warning("PostgreSQL takes %d connections at once and this node may open more: start it with "
                       "max_connections = %d", takes, db_init.MAX_CONNECTIONS)


def apply_pending() -> dict:
    """Schema deltas, then data migrations. Returns what happened."""
    out = {"adopted_baseline": False, "sql_applied": 0, "identity_renormalized": False}
    conn = psycopg2.connect(settings.database_url, application_name=STEPS_APP)
    conn.autocommit = False
    try:
        out["adopted_baseline"] = db_init.adopt_baseline(conn)
        _assistant_role(conn)
        _say_connections(conn)
        out["maintenance_ended"] = _end_maintenance_sessions(conn)
        out["sql_applied"] = db_init.apply_migrations(conn, logger.info)

        if not _marked(conn, "birth_preset_v1"):
            out["birth_preset"] = _apply_birth_preset(conn)
            _mark(conn, "birth_preset_v1")

        if not _marked(conn, "ai_provider_name_v1"):
            out["ai_provider_renamed"] = _rename_ai_provider(conn)
            _mark(conn, "ai_provider_name_v1")

        if not _marked(conn, "hqp_choice_v1"):
            out["hqp_choice"] = _save_hqp_choice(conn)
            logger.info("the HQPlayer driven before the Output picker: %s", out["hqp_choice"])
            _mark(conn, "hqp_choice_v1")

        if not _marked(conn, "hqp_synced_v1"):
            out["hqp_libraries_stamped"] = _stamp_synced_libraries(conn)
            _mark(conn, "hqp_synced_v1")

        if not _marked(conn, "dlna_kept_v1"):
            out["dlna_kept"] = _keep_last_renderer(conn)
            _mark(conn, "dlna_kept_v1")

        # First: it reads the seals to tell this node's records from another
        # author's, and the identity re-normalization below sheds every seal
        # (a node from before 2026-08-25, or its backup, runs both at once) —
        # so while it fails closed, the re-normalization waits for it too: a
        # rule's duplicates merge at its later run, a foreign grid signed as
        # this node's never comes back.
        if not _marked(conn, "analysis_records_v4"):
            out["analysis_records_v4"] = _reseal_analysis_records()
            logger.info("analysis records v4: %s", out["analysis_records_v4"])
            if out["analysis_records_v4"]["done"]:
                _mark(conn, "analysis_records_v4")
            else:
                # Failed closed: it waits for a start that finds the node's
                # key, with the identity re-normalization and the seed — a
                # state that can last, so support sees it, not only the log.
                from desktop.p2p import diag_events
                diag_events.record(conn, "migration.waiting", {
                    "step": "analysis_records_v4", "why": "no_key",
                    "holds_identity_rule": not _marked(
                        conn, _IDENTITY_MARK.format(IDENTITY_RULE))})

        mark = _IDENTITY_MARK.format(IDENTITY_RULE)
        if not _marked(conn, mark) and not _marked(conn, "analysis_records_v4"):
            logger.warning("identity rule v%d not recorded — the re-normalization waits for the "
                           "analysis records' cutover, which reads the seals it sheds",
                           IDENTITY_RULE)
        elif not _marked(conn, mark):
            logger.info("identity rule v%d not recorded — re-normalizing identities", IDENTITY_RULE)
            stats = _renormalize_identities()
            logger.info("identity re-normalization: %s", stats)
            _mark(conn, mark)
            out["identity_renormalized"] = True

        if not _marked(conn, "play_stats_derived_v1"):
            out["play_stats_rederived"] = _rederive_play_stats(conn)
            _mark(conn, "play_stats_derived_v1")

        if not _marked(conn, "sub_floor_analysis_v1"):
            out["sub_floor_dropped"] = _drop_sub_floor_analysis(conn)
            _mark(conn, "sub_floor_analysis_v1")

        if not _marked(conn, "listen_times_utc_v1"):
            out["listen_tracks_repaired"] = _repair_naive_listen_times(conn)
            _mark(conn, "listen_times_utc_v1")

        if not _marked(conn, "scrobble_title_key_v1"):
            out["scrobble_names_reopened"] = _reopen_waiting_scrobble_names(conn)
            _mark(conn, "scrobble_title_key_v1")

        if not _marked(conn, "scrobble_credit_v1"):
            out["scrobble_credits_reopened"] = _reopen_waiting_scrobble_names(conn)
            _mark(conn, "scrobble_credit_v1")

        if not _marked(conn, "diag_scrubbed_v1"):
            out["support_records_scrubbed"] = _scrub_support_records(conn)
            _mark(conn, "diag_scrubbed_v1")

        if not _marked(conn, "diag_consent_v1"):
            out["staged_bundles"] = _recollect_staged_bundles(conn)
            _mark(conn, "diag_consent_v1")

        if not _marked(conn, "slice_rebuild_v1"):
            out["slices_rebuilt"] = _rebuild_slices(conn)
            _mark(conn, "slice_rebuild_v1")

        if not _marked(conn, "master_stub_bound_v1"):
            out["master_stub_bound"] = _bind_master_stub(conn)
            _mark(conn, "master_stub_bound_v1")

        if not _marked(conn, "slice_origins_v1"):
            out["slice_origins"] = _mark_local_slices(conn)
            _mark(conn, "slice_origins_v1")

        if not _marked(conn, "slice_records_cut_v1"):
            out["slice_records_cut"] = _cut_slice_records(conn)
            _mark(conn, "slice_records_cut_v1")

        if not _marked(conn, "variant_raw_group_v1"):
            from scanner import backfill_variant_groups
            with conn.cursor() as cur:
                out["variant_groups"] = backfill_variant_groups(cur)
            conn.commit()
            _mark(conn, "variant_raw_group_v1")

        # After the copies' credits, which say who the artist was, and before
        # every step that reads an album's artist
        if not _marked(conn, "album_artists_back_v1"):
            out["album_artists_back"] = _album_artists_back()
            logger.info("owned albums left with no artist, given back the one their copies name, "
                        "once: %s", out["album_artists_back"])
            _mark(conn, "album_artists_back_v1")

        if not _marked(conn, "track_mbids_v2"):
            out["track_mbids_v2"] = _cut_over_bindings(conn)
            _mark(conn, "track_mbids_v2")

        if not _marked(conn, "canon_classical_v1"):
            out["canon_woken"] = _wake_owned_canon(conn)
            _mark(conn, "canon_classical_v1")

        if not _marked(conn, "mb_facts_wake_v1"):
            out["mb_facts_woken"] = _wake_stamped_without_facts(conn)
            _mark(conn, "mb_facts_wake_v1")

        if not _marked(conn, "canon_cost2_v1"):
            out["canon_cost2_woken"] = _wake_owned_canon(conn)
            _mark(conn, "canon_cost2_v1")

        if not _marked(conn, "composer_commas_v1"):
            out["composer_commas"] = _composers_once(lambda db, credits: credits.rederive_commas(db))
            _mark(conn, "composer_commas_v1")

        if not _marked(conn, "track_occurrences_v1"):
            out["track_occurrences"] = _split_occurrences(conn)
            logger.info("tracks two positions of one tracklist shared, split once: %s",
                        out["track_occurrences"])
            _mark(conn, "track_occurrences_v1")

        if not _marked(conn, "composer_commas_v2"):
            out["composer_commas_v2"] = _composers_once(lambda db, credits: credits.rederive_commas(db))
            _mark(conn, "composer_commas_v2")

        if not _marked(conn, "composer_commas_v3"):
            out["composer_commas_v3"], out["composer_written"] = _composers_once(
                lambda db, credits: (credits.rederive_commas(db), credits.fill_written(db)))
            _mark(conn, "composer_commas_v3")

        # Before the seed, whose album of the same id would otherwise land
        # on a leftover's row and slots.
        # After the records' cutover: until it ran, a grid another key sealed
        # can still stand under a first-hand row (_split_flipped), and it is
        # not this node's to re-point.
        if _marked(conn, "analysis_records_v4") and not _marked(conn, "off_grid_v1"):
            out["off_grid"] = _repair_off_grid(conn)
            logger.info("own grids off their declaration's windows: %s", out["off_grid"])
            _mark(conn, "off_grid_v1")

        if not _marked(conn, "stream_off_length_v1"):
            out["stream_off_length"] = _drop_streams_off_length(conn)
            logger.info("own stream analysis of a length its track is listed at nowhere: %s",
                        out["stream_off_length"])
            _mark(conn, "stream_off_length_v1")

        # After the occurrence split and the twins' retirement: every owned
        # file to the track its identity names, then the owned canon woken —
        # each pass ends by settling its artists' copies again, a binding the
        # current matcher no longer states gone first (CANON-SYNC-1).
        if not _marked(conn, "file_identity_v1"):
            out["file_identity"] = _replay_identities(conn)
            logger.info("owned files at the track their identity names, once: %s",
                        out["file_identity"])
            _mark(conn, "file_identity_v1")

        # After the files' identities, before the seed (whose import folds
        # its own groups): the pairs a seed or a share left beside this
        # node's own mint, then the phantom slots on their recording's name
        # (CANON-SYNC-1C).
        if not _marked(conn, "phantom_group_fold_v1"):
            out["phantom_group_fold"] = _fold_phantom_groups()
            logger.info("phantom mints folded into the imported rows of their groups, once: %s",
                        out["phantom_group_fold"])
            _mark(conn, "phantom_group_fold_v1")

        # The pairs that fold made before it dropped the mint's slots where the
        # imported row holds a tracklist (B-267 (a), CANON-SYNC-1D): the slots
        # it had moved go by the same rule.
        if not _marked(conn, "folded_mint_slots_v1"):
            out["folded_mint_slots"] = _drop_folded_mint_slots()
            logger.info("the mint's slots an earlier fold moved into imported rows, dropped, once: %s",
                        out["folded_mint_slots"])
            _mark(conn, "folded_mint_slots_v1")

        if not _marked(conn, "phantom_slot_names_v1"):
            out["phantom_slot_names"] = _restate_slot_names()
            logger.info("phantom slots on their recording's name, once: %s",
                        out["phantom_slot_names"])
            _mark(conn, "phantom_slot_names_v1")

        # After the slot names, whose keys may land a slot on an owned track:
        # the (d) rule over the whole state, so a node that ran 0.3.4's replay
        # (it carried other recordings' slots along) ends where one that came
        # from 0.3.3 does (CANON-SYNC-1E).
        if not _marked(conn, "slots_off_owned_v1"):
            out["slots_off_owned"] = _slots_off_owned()
            logger.info("phantom slots of other recordings off owned tracks, once: %s",
                        out["slots_off_owned"])
            _mark(conn, "slots_off_owned_v1")

        # Wakes only: the canon's own background pass does the work, at its
        # seams (COPY-SLOTS-1, B-299).
        if not _marked(conn, "copy_slots_v1"):
            out["copy_slots_woken"] = _wake_copy_slots(conn)
            logger.info("owned artists of albums holding MusicBrainz's tracklist, woken once: %s",
                        out["copy_slots_woken"])
            _mark(conn, "copy_slots_v1")

        if not _marked(conn, "tracklist_leftovers_v1"):
            out["tracklist_leftovers"] = _remove_tracklist_leftovers(conn)
            logger.info("tracklist leftovers (albums with no copy, no release group and no "
                        "imported slot) removed, once: %s", out["tracklist_leftovers"])
            _mark(conn, "tracklist_leftovers_v1")

        if not _marked(conn, "library_folders_v1"):
            out["library_folders"] = _library_folders(conn)
            logger.info("the library's folders, from the one folder of before: %s", out["library_folders"])
            _mark(conn, "library_folders_v1")

        if not _marked(conn, "lastfm_bio_stubs_v1"):
            out["lastfm_bio_stubs"] = _clear_bio_stubs(conn)
            logger.info("Last.fm bios that were its link line alone, their text and chunks "
                        "taken once: %s", out["lastfm_bio_stubs"])
            _mark(conn, "lastfm_bio_stubs_v1")

        if not _marked(conn, "lastfm_folded_ask_v1"):
            out["lastfm_folded_ask"] = _mark_folded_asks(conn)
            logger.info("artists asked of Last.fm under a typographic spelling, marked to be "
                        "asked again folded, once: %s", out["lastfm_folded_ask"])
            _mark(conn, "lastfm_folded_ask_v1")

        if not _marked(conn, "genius_lyrics_removed_v1"):
            out["genius_lyrics_removed"] = _remove_genius_lyrics(conn)
            logger.info("Genius's lyrics and the vectors that may be made of them, taken "
                        "once: %s", out["genius_lyrics_removed"])
            _mark(conn, "genius_lyrics_removed_v1")

        # After Genius's: a vector of its text is gone, never hashed
        if not _marked(conn, "lyrics_text_hashes_v1"):
            out["lyrics_text_hashes"] = _lyrics_text_hashes(conn)
            logger.info("the text's source and hash of the lyric vectors made before either was "
                        "kept, once: %s tracks", out["lyrics_text_hashes"])
            _mark(conn, "lyrics_text_hashes_v1")

        # After the copies' raw groups (variant_raw_group_v1), which the
        # folder rule finds a folder's copies by
        if not _marked(conn, "loose_tracks_v1"):
            from scanner import move_loose_tracks
            out["loose_tracks"] = move_loose_tracks()
            logger.info("rows the folder rule makes an artist's loose tracks, moved there once: %s",
                        out["loose_tracks"])
            _mark(conn, "loose_tracks_v1")

        # After the loose tracks' move, whose copies the settle reads as the
        # folder rule left them
        if not _marked(conn, "compound_case_v1"):
            out["compound_case"] = _replay_compound_case(conn)
            logger.info("copies whose tag artist joins its names in another case, at the track "
                        "their identity names, once: %s", out["compound_case"])
            _mark(conn, "compound_case_v1")

        # After the copies' raw groups and the loose tracks' move, by which it
        # finds a folder's copies; before the group rows' fold, which would
        # join a group's phantom to an album that only the key of before gave
        # the group
        if not _marked(conn, "album_titles_v1"):
            from canon import album_titles
            out["album_titles"] = album_titles.run()
            logger.info("albums the title key of before joined or named after another, put right "
                        "once: %s", out["album_titles"])
            _mark(conn, "album_titles_v1")

        # After the albums' titles, whose mover puts the discs together
        if not _marked(conn, "disc_names_v1"):
            out["disc_names"] = _name_disc_sets(conn)
            logger.info("albums called after one of their discs, given the name the discs share once: %s",
                        out["disc_names"])
            _mark(conn, "disc_names_v1")

        # After the albums' titles, which part the copies it settles; before
        # the seed, as every step that settles copies
        if not _marked(conn, "name_spellings_v1"):
            out["name_spellings"] = _replay_name_spellings(conn)
            logger.info("copies whose tag artist was read whole for an accent, an apostrophe or a "
                        "hyphen, at the track their identity names, once: %s", out["name_spellings"])
            _mark(conn, "name_spellings_v1")

        if not _marked(conn, "whole_names_v1"):
            out["whole_names"] = _replay_whole_names(conn)
            logger.info("copies whose tag artist was cut inside a name MusicBrainz registers whole, at the "
                        "track their identity names, once: %s", out["whole_names"])
            _mark(conn, "whole_names_v1")

        # After every step that parts copies or moves files among tracks: it
        # reads who else is on a track off the files it is left with
        if not _marked(conn, "featured_credits_v1"):
            out["featured_credits"] = _featured_credits(conn)
            logger.info("who else is on the owned tracks, by their files, once: %s", out["featured_credits"])
            _mark(conn, "featured_credits_v1")

        # After the compound-case settle, before the seed (whose import
        # folds its own groups)
        if not _marked(conn, "group_rows_v1"):
            out["group_rows"] = _fold_group_rows()
            logger.info("rows of a release group folded into the row that stands for it, once: %s",
                        out["group_rows"])
            _mark(conn, "group_rows_v1")

        # After album_titles_v1, which puts the files of a folder under the
        # albums their tags name, and before the seed. On a database that
        # always read letters there is nothing to put right, and no mark: one
        # given its letters later still has it to do
        if _marked(conn, db_init.LETTERS_GIVEN) and not _marked(conn, "trigram_letters_v1"):
            from canon import letters
            out["letters"] = letters.run()
            logger.info("what the canon decided seeing no letter outside ASCII, put right once: %s",
                        out["letters"])
            _mark(conn, "trigram_letters_v1")

        # After every step that names an album or parts its copies
        if not _marked(conn, "misnamed_albums_v1"):
            from canon import misnamed
            out["misnamed_albums"] = misnamed.run()
            logger.info("albums named after a record their songs are not, under their own title again, once: %s",
                        out["misnamed_albums"])
            _mark(conn, "misnamed_albums_v1")

        if not _marked(conn, "card_names_v1"):
            out["card_names"] = _name_cards()
            logger.info("which copies are one card, and what each is called, dealt anew once: %s", out["card_names"])
            _mark(conn, "card_names_v1")

        # After every step that gives an album its group or parts its copies.
        # Wakes only: the canon's own background pass does the work
        if not _marked(conn, "whole_copies_v1"):
            from canon import whole_copies
            out["whole_copies_woken"] = whole_copies.wake()
            logger.info("artists of the copies that stand whole at an edition and are not bound to its "
                        "recordings, woken once: %s", out["whole_copies_woken"])
            _mark(conn, "whole_copies_v1")

        if not _marked(conn, "album_ids_v1"):
            out["album_ids_woken"] = _wake_under_a_tags_id(conn)
            logger.info("artists of the albums whose id is still their tags', woken once: %s", out["album_ids_woken"])
            _mark(conn, "album_ids_v1")

        # After every step that moves copies between albums
        if not _marked(conn, "left_cards_v1"):
            out["left_cards"] = _fold_left_cards()
            logger.info("cards of no release whose every song is on other cards, folded into them once: %s",
                        out["left_cards"])
            _mark(conn, "left_cards_v1")

        # After the library's folders (library_folders_v1), whose rows it reads
        if not _marked(conn, "first_run_milestones_v1"):
            out["first_steps"] = _mark_first_steps(conn)
            logger.info("first steps this node took before they were reported, marked once with "
                        "no event: %s", out["first_steps"])
            _mark(conn, "first_run_milestones_v1")

        if not _marked(conn, "photo_free_v1"):
            out["photo_free"] = _photo_free(conn)
            logger.info("the artist photos of before (picks and addresses at an outside source, "
                        "the pictures no artist wears), let go once: %s", out["photo_free"])
            _mark(conn, "photo_free_v1")

        if not _marked(conn, "preview_out_v1"):
            out["preview_out"] = _preview_out(conn)
            logger.info("what the 30 s excerpts left, cleared once: %s", out["preview_out"])
            _mark(conn, "preview_out_v1")

        # Before the seed: its segments get their scores as they land.
        if not _marked(conn, "zero_shot_labels_v1"):
            out["zero_shot"] = _load_zero_shot_labels(conn)
            if out["zero_shot"]["loaded"]:
                _mark(conn, "zero_shot_labels_v1")

        # Cold-start seed: after the identity pass, so the bundle's rule
        # check compares against a fully renormalized database. The marker
        # lands only on a COMPLETE import (apply_seed writes it, closing its
        # attempt on record) — a skip (no bundle yet, phantom layer off) or a
        # shortfall re-evaluates on the next start, and an attempt a killed
        # process left open waits for the owner or another release
        # (seed_import._held_back): a start never runs into the same kill. The
        # marker follows the bundle version in backend/seed/bundle.json, so a
        # new bundle is a new import with no code change: seed_v2
        # (2026-09-18) carries the audio records under payload v3, and a node
        # that imported v1 lost those rows to migration 018 and takes them
        # again here; seed_v4 (2026-11-10) the records of features v4 and
        # instruments v1, and a node that imported v3 lost its features to
        # the records' cutover. Only on a node past that cutover: a seed
        # landed before a cutover that failed closed would be deleted by it,
        # its imported sources' records being another author's.
        import seed_import
        info = seed_import.bundle_info()
        if (info is not None and _marked(conn, "analysis_records_v4")
                and not _marked(conn, f"seed_v{info['version']}")):
            out["seed"] = seed_import.apply_seed(conn, settings.database_url, info)
    finally:
        conn.close()
    logger.info("db_migrate: %s", out)
    return out


def _split_occurrences(conn) -> dict:
    """track_occurrences_v1: the tracks two positions of one tracklist
    shared before a title's place there was part of its id (canon.
    occurrence) — the copies' files moved to their own tracks (each later
    position, with the analysis made from it and its own listens; a copy
    held in part completed from the medium its files are bound to), then the
    tracklist slots of every album. A moved file wakes its artists' canon,
    which binds it on its own evidence; the slots' seals are the notary's to
    make again."""
    from canon.occurrence import settle_copies, settle_slots
    from database import get_db_context
    out = {}
    with get_db_context() as db:
        out["copies"] = settle_copies(db, complete=True)
        db.commit()
    out["slots"] = settle_slots(conn)
    conn.commit()
    return out


def _replay_identities(conn) -> dict:
    """file_identity_v1: every owned file put on the track its identity
    names — a function of the file and MusicBrainz alone (canon.occurrence.
    file_identity), not of what the node held or decided before — by the
    one settle the scanner and the canon run, then the owned canon woken
    (its passes restate the bindings, drop those the current matcher does
    not, and settle their copies again). Moves carry their analysis by
    material and their listens (canon.identity.rehome_file_track)."""
    from canon.occurrence import settle_copies
    from database import get_db_context
    out = {"ai_verdicts": _seed_ai_verdicts()}
    with get_db_context() as db:
        out["copies"] = settle_copies(db, complete=True)
        db.commit()
    out["canon_woken"] = _wake_owned_canon(conn)
    return out


_TAG_ARTISTS_SQL = """
    SELECT DISTINCT coalesce(nullif(raw_artist, ''), raw_album_artist) AS name FROM {t}
     WHERE coalesce(nullif(raw_artist, ''), raw_album_artist) ~* ' and | with | & | [+] | / |,|;'"""
_MB_NAMED_SQL = "SELECT DISTINCT lower(name) FROM mb_artist WHERE lower(name) = ANY(%s)"
_COPIES_OF_SQL = """
    SELECT DISTINCT album_variant_id FROM {t}
     WHERE coalesce(nullif(raw_artist, ''), raw_album_artist) = ANY(%s)"""


def _replay_compound_case(conn) -> dict:
    """compound_case_v1 (CANON-WITH-1, B-516; CANON-WITH-2): the copies
    holding a file whose tag artist the reading reads otherwise than 0.3.14
    did — its parts cut otherwise ("A With B", "A And B": the case-blind
    separators), a run of its parts MusicBrainz registers whole one part
    ("Flowers and Sea Creatures & Da": compound_parts), or a spelling of its
    joining word as "+" (or of its "+" as "and"/"&") a name MusicBrainz
    registers whole (mb_slice_queries.joiner_spellings) — settled by the one
    writer: each file on the track its identity names (file_identity, whose
    reading keeps a name MusicBrainz registers whole), a moved file waking
    its artists' canon, and every track of the copies, moved or not, rid
    of the featured credits today's reading contradicts on MusicBrainz's
    evidence (occurrence.settle_featured, CANON-WITH-3 and CANON-WITH-4:
    the rehearsal on the master's data left 0.3.14's cut on the moved
    tracks, "Michael & Levan ; Levan [featured]", and on an unmoved one,
    "Elton John ; Years [featured]"). Idempotent: a copy whose files are
    where their identity says moves nothing."""
    from canon.content import _COLLAB_SEP, compound_parts, compound_runs
    from canon.match import registered_whole
    from canon.occurrence import settle_copies
    from database import get_db_context
    from desktop.p2p.mb_slice_queries import joiner_spellings

    def cut_otherwise(name: str, registered: dict) -> bool:
        parts = compound_parts(name, registered)
        return (any(whole for _p, whole in parts)
                or [p for p, _w in parts] != [p.strip() for p in re.split(_COLLAB_SEP, name) if p.strip()])

    with conn.cursor() as cur:
        tags = set()
        for t in ("media_files", "hqp_library_files"):
            cur.execute(_TAG_ARTISTS_SQL.format(t=t))
            tags |= {r[0] for r in cur.fetchall()}
        registered = registered_whole(set().union(*map(compound_runs, tags)))
        plus = {n: {v.lower() for v in joiner_spellings(n)
                    if (" + " in v) != (" + " in " ".join(n.split()))} for n in tags}
        cur.execute(_MB_NAMED_SQL, (sorted(set().union(*plus.values())),))
        named = {r[0] for r in cur.fetchall()}
        names = sorted(n for n in tags if plus[n] & named or cut_otherwise(n, registered))
        variants = set()
        for t in ("media_files", "hqp_library_files"):
            cur.execute(_COPIES_OF_SQL.format(t=t), (names,))
            variants |= {r[0] for r in cur.fetchall()}
    conn.commit()
    out = {"names": len(names), "asked": len(variants)}
    if variants:
        logger.info("compound_case_v1: settling %d copies of %d tag artists", len(variants), len(names))
        with get_db_context() as db:
            out.update(settle_copies(db, sorted(variants), complete=True, recredit=True))
            db.commit()
    return out


def _replay_name_spellings(conn) -> dict:
    """name_spellings_v1 (NAME-SPELL-1, B-540): the copies holding a file
    whose tag artist the reading cuts otherwise than it did while it compared
    names by lower() alone — "Peter Gabriel & Sinéad O'Connor", whose parts
    MusicBrainz knew but for her apostrophe — or finds registered whole now
    ("Andre Kostelanetz & His Orchestra", MusicBrainz's "André … and His
    Orchestra": an accent and a joining word at once), settled by the one
    writer, each file on the track its identity names, a moved file waking its
    artists' canon. A name with a feat./vs./pres. is no compound of these (the reading
    cuts it before it asks MusicBrainz). On a node fed by slices the settle
    waits for MusicBrainz's answers where it needs them, and a part whose
    slice comes later is read then (mb_slice_client._wake_naming). Idempotent: a copy whose
    files are where their identity says moves nothing."""
    from canon.content import _VA_NAMES, compound_parts, compound_runs, name_parts
    from canon.identity import _clean_artist_name
    from canon.match import _by_spelling, _exact_mbids, registered_whole
    from canon.occurrence import settle_copies
    from canon.split import detect_compound_type
    from database import get_db_context
    from desktop.p2p.mb_slice_queries import joiner_spellings, name_spellings

    with conn.cursor() as cur:
        tags = {}
        for t in ("media_files", "hqp_library_files"):
            cur.execute(_TAG_ARTISTS_SQL.format(t=t))
            tags.update({r[0]: _clean_artist_name(r[0]) or r[0] for r in cur.fetchall()})
    tags = {tag: name for tag, name in tags.items()
            if name.strip().lower() not in _VA_NAMES and not detect_compound_type(name)}
    asked = set(tags.values()).union(*map(compound_runs, tags.values()))
    registered = registered_whole(asked)
    # the comparisons of before, kept here alone: the cut's, and the one the
    # name was resolved by after it, which found a whole the cut did not know
    spelt = _by_spelling({n: joiner_spellings(n) for n in asked}, "lower")
    named_before = (_by_spelling({n: name_spellings(n) for n in tags.values()}, "lower").keys()
                    | _by_spelling({n: [n] for n in tags.values()}, "f_unaccent").keys())

    def cut(name: str) -> list:
        parts = [] if name in registered else name_parts(name, compound_parts(name, registered))
        return [p for p, _gids in parts] or [name]

    def cut_before(name: str) -> list:
        parts = [] if name in spelt else compound_parts(name, spelt)
        known = len(parts) > 1 and all(whole or _exact_mbids(p) for p, whole in parts)
        reordered = (known and len(parts) == 2 and "," in name
                     and not re.search(r" & | and | with | / |;", name, re.IGNORECASE)
                     and _exact_mbids(f"{parts[1][0]} {parts[0][0]}"))
        return [p for p, _whole in parts] if known and not reordered else [name]

    def read_otherwise(name: str) -> bool:
        return (cut(name) != cut_before(name)
                or name in registered and name not in named_before)

    names = sorted(tag for tag, name in tags.items() if read_otherwise(name))
    variants = set()
    with conn.cursor() as cur:
        for t in ("media_files", "hqp_library_files"):
            cur.execute(_COPIES_OF_SQL.format(t=t), (names,))
            variants |= {r[0] for r in cur.fetchall()}
    conn.commit()
    out = {"names": len(names), "asked": len(variants)}
    if variants:
        logger.info("name_spellings_v1: settling %d copies of %d tag artists", len(variants), len(names))
        with get_db_context() as db:
            out.update(settle_copies(db, sorted(variants), complete=True))
            db.commit()
    return out


# The albums disc_names_v1 asks: of the owner's files, with no release group,
# and with nothing a person or another node said of them — a seed's or a
# share's row, a group the owner refused, a pick for the seed
_DISC_NAMED_SQL = """
    SELECT al.id::text FROM albums al
     WHERE al.musicbrainz_id IS NULL AND al.mb_match_confidence IS NULL AND NOT al.loose AND NOT al.imported
       AND EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = al.id)
       AND NOT EXISTS (SELECT 1 FROM ai_album_refusals r WHERE r.album_id = al.id)
       AND NOT EXISTS (SELECT 1 FROM seed_picks p WHERE p.album_id = al.id)
     ORDER BY al.id"""


def _name_disc_sets(conn) -> dict:
    """disc_names_v1 (DISC-NAME-1, B-648): the albums called after one of
    their discs, under the title the discs' tags share, where that name is
    free (scanner.name_by_discs, ``shared_only``). One transaction, for the
    names are given by what stood before any was: a run cut short leaves
    nothing, and the next start gives the same ones. Idempotent: an album
    called by its files' tags is not due."""
    from credits import lock_credits
    from database import get_db_context
    from scanner import name_by_discs

    with conn.cursor() as cur:
        cur.execute(_DISC_NAMED_SQL)
        albums = [r[0] for r in cur.fetchall()]
    conn.commit()
    with get_db_context() as db:
        lock_credits(db)
        named = name_by_discs(db, albums, shared_only=True)
        db.commit()
    return {"asked": len(albums), "named": named}


def _fold_left_cards() -> int:
    """left_cards_v1 (DISC-LEFT-1, B-727), in one transaction. Idempotent: a
    card folded is there no more."""
    from canon.identity import fold_left_cards
    from credits import lock_credits
    from database import get_db_context
    with get_db_context() as db:
        lock_credits(db)
        folded = fold_left_cards(db)
        db.commit()
    return folded


def _replay_whole_names(conn) -> dict:
    """whole_names_v1 (CANON-MEND-2): the copies holding a file whose tag
    artist the reading cuts otherwise than it did while a joining word (ft.,
    vs., pres., aka, meets) always cut ("Boy Meets Girl", "MC 900 Ft.
    Jesus"), settled by the one writer, each file on the track its identity
    names, a moved file waking its artists' canon. On a node fed by slices the
    settle waits for MusicBrainz's answers where it needs them; a name whose
    slice comes later is read then. Idempotent: a copy whose files are where
    their identity says moves nothing."""
    from canon.occurrence import settle_copies
    from canon.split import detect_compound_type
    from database import get_db_context
    from desktop.p2p.mb_slice_queries import joined_tags

    with conn.cursor() as cur:
        names = sorted(tag for tag in joined_tags(cur)
                       if detect_compound_type(tag) != detect_compound_type(tag, lambda _names: ()))
        variants = set()
        for t in ("media_files", "hqp_library_files"):
            cur.execute(_COPIES_OF_SQL.format(t=t), (names,))
            variants |= {r[0] for r in cur.fetchall()}
    conn.commit()
    out = {"names": len(names), "asked": len(variants)}
    if variants:
        logger.info("whole_names_v1: settling %d copies of %d tag artists", len(variants), len(names))
        with get_db_context() as db:
            out.update(settle_copies(db, sorted(variants), complete=True, recredit=True))
            db.commit()
    return out


def _featured_credits(conn) -> dict:
    """featured_credits_v1 (TAG-CREDITS-2, B-539): who else is on every owned
    track, derived from its files, then the earlier releases' rows nothing
    bears out taken off. On a node fed by slices what waits for MusicBrainz's
    answers keeps its rows, and its artist's canon derives it as they come.
    Idempotent: a second run writes nothing."""
    from collections import defaultdict
    from sqlalchemy import text
    from canon.occurrence import _ArtistReading, _ask_musicbrainz
    from credits import derive_featured, drop_unnamed_featured
    from database import get_db_context
    conn.commit()
    with get_db_context() as db:
        tracks = db.execute(text("SELECT DISTINCT track_id::text FROM owned_files")).scalars().all()
        read, waiting = _ArtistReading(db), defaultdict(set)
        out = derive_featured(db, tracks, read, waiting)
        out["old"] = drop_unnamed_featured(db, read)
        _ask_musicbrainz(read.asks, waiting)
        db.commit()
    return out


def _fold_phantom_groups() -> dict:
    """phantom_group_fold_v1 (B-262): every imported phantom row with this
    node's own mint of its group beside it — a seed or a share that landed
    after the mint — takes the mint's place (seed_import.fold_phantom_mints)."""
    from database import get_db_context
    from seed_import import fold_phantom_mints
    with get_db_context() as db:
        out = fold_phantom_mints(db)
        db.commit()
    return out


def _photo_free(conn) -> dict:
    """photo_free_v1 (PHOTO-FREE-2, B-560, the module docstring's ledger),
    after 131_photo_free.sql: what the photos' outside source left goes —
    - its picks and bindings, the pictures' addresses with them: counted, then
      their two tables and enums dropped (001 makes them no more, 122 does on
      every fresh node);
    - `artists.photo_cover_id` on a node that kept photos as bytes (before
      2026-12-21), its reference to them;
    - the pages MusicBrainz's web service named there (mbws_artist_urls), kept
      for the photo alone;
    - the pictures themselves: every cover the two photo lanes stored
      ("artist-photo:…", and "lastfm-artist:…" of the source before it) or
      that column wore, where nothing wears it — no file, session, profile,
      friend or photo of today (covers.UNWORN_SQL names every reference).
    Idempotent: a second run finds nothing. The rows commit with the marker
    (`_mark`)."""
    from covers import SENTINEL_COVER_ID, UNWORN_SQL
    out = {"picks": 0, "addresses": 0}
    worn: list = []
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('artist_photo_picks') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT count(*), count(picture) FROM artist_photo_picks")
            out["picks"], out["addresses"] = cur.fetchone()
        cur.execute("DROP TABLE IF EXISTS artist_photo_picks, artist_photo_bindings")
        cur.execute("DROP TYPE IF EXISTS photo_matcher, photo_provider")
        cur.execute("""SELECT EXISTS (SELECT 1 FROM information_schema.columns
                                       WHERE table_schema = current_schema() AND table_name = 'artists'
                                         AND column_name = 'photo_cover_id')""")
        if cur.fetchone()[0]:
            cur.execute("SELECT DISTINCT photo_cover_id::text FROM artists WHERE photo_cover_id IS NOT NULL")
            worn = [r[0] for r in cur.fetchall()]
            cur.execute("ALTER TABLE artists DROP COLUMN photo_cover_id")
        cur.execute(r"DELETE FROM mbws_artist_urls WHERE url ~* '^https?://([a-z0-9-]+\.)*deezer\.com/'")
        out["links"] = cur.rowcount
        cur.execute("DELETE FROM user_settings WHERE key = 'musicbrainz.url_filter'")
        cur.execute(f"""
            WITH gone AS (
                DELETE FROM covers
                 WHERE id <> %s
                   AND (source_path LIKE 'artist-photo:%%' OR source_path LIKE 'lastfm-artist:%%'
                        OR id = ANY(%s::uuid[]))
                   AND {UNWORN_SQL}
                RETURNING source_path LIKE 'lastfm-artist:%%' AS lastfm, bytes)
            SELECT count(*) FILTER (WHERE lastfm), count(*) FILTER (WHERE NOT lastfm),
                   COALESCE(sum(bytes), 0) / 1048576 FROM gone""", (str(SENTINEL_COVER_ID), worn))
        out["lastfm_images"], out["stored_photos"], megabytes = cur.fetchone()
        out["megabytes"] = int(megabytes)
    return out


# Deezer's image CDN, under any of its names: the only covers it served the
# core were the catalog art a phantom was minted with before 2026-06-12
_DEEZER_ART = r"^https?://([a-z0-9-]+\.)*dzcdn\.net/"


def _preview_out(conn, transcode_cache: Optional[Path] = None) -> dict:
    """preview_out_v1 (PREVIEW-OUT-1, the module docstring's ledger), after
    130_preview_out.sql:
    - every item of the stored queue (`player.queue`) drops `excerpt` and
      `whole`, and an excerpt provider or a Deezer cover it names;
    - a listening session's Deezer cover becomes the CAA front of the album
      that wore it (the session's origin album first), else none — before
      the albums, whose covers say which group it was;
    - an album's Deezer cover becomes its release group's CAA front where
      the canon gave the group (never the AI canon's, as
      caa.fill_held_album_covers), else none;
    - the transcode cache (`transcode_cache`, the node's own when None) is
      emptied.
    Idempotent: a second run finds nothing. The rows commit with the marker
    (`_mark`)."""
    from caa import CAA_FRONT_URL
    from streaming import transcode
    prefix, suffix = CAA_FRONT_URL.split("{rg}")
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE user_settings
               SET value = jsonb_set(value, '{items}', (
                     SELECT COALESCE(jsonb_agg(
                              (it - 'excerpt' - 'whole')
                              || CASE WHEN it->>'provider' = 'deezer_preview'
                                      THEN '{"provider": null}'::jsonb ELSE '{}'::jsonb END
                              || CASE WHEN it->>'cover_url' ~* %(dz)s
                                      THEN '{"cover_url": null}'::jsonb ELSE '{}'::jsonb END
                              ORDER BY n), '[]'::jsonb)
                       FROM jsonb_array_elements(value->'items') WITH ORDINALITY AS e(it, n)))
             WHERE key = 'player.queue' AND jsonb_typeof(value->'items') = 'array'
               AND EXISTS (SELECT 1 FROM jsonb_array_elements(value->'items') it
                            WHERE it ?| ARRAY['excerpt', 'whole']
                               OR it->>'provider' = 'deezer_preview' OR it->>'cover_url' ~* %(dz)s)
        """, {"dz": _DEEZER_ART})
        queue = cur.rowcount
        group = """CASE WHEN al.musicbrainz_id IS NOT NULL
                             AND al.mb_match_confidence IS DISTINCT FROM 'ai'
                        THEN %(prefix)s || al.musicbrainz_id::text || %(suffix)s END"""
        cur.execute(f"""
            UPDATE listening_sessions s
               SET cover_url = (SELECT {group} FROM albums al WHERE al.cover_url = s.cover_url
                                 ORDER BY (al.id = s.origin_album_id) DESC NULLS LAST, al.id
                                 LIMIT 1)
             WHERE s.cover_url ~* %(dz)s
        """, {"dz": _DEEZER_ART, "prefix": prefix, "suffix": suffix})
        sessions = cur.rowcount
        cur.execute(f"""
            UPDATE albums al SET cover_url = {group}, updated_at = now()
             WHERE al.cover_url ~* %(dz)s
        """, {"dz": _DEEZER_ART, "prefix": prefix, "suffix": suffix})
        albums = cur.rowcount
    swept = transcode.sweep(transcode_cache or transcode._CACHE_DIR)
    return {"queue": queue, "sessions": sessions, "albums": albums, "transcodes": swept}


def _fold_group_rows() -> dict:
    """group_rows_v1 (B-519): every row of this node's own with no copy
    beside the row that stands for its release group folds into it
    (discography.fold_group_rows over every group), in one transaction. On
    a node fed by slices an owned album's group is the editions step's to
    confirm on MusicBrainz's answers (content._confirmed_group): the pairs
    whose keeper has a copy are left to it, their artists due again
    (discography.wake_group_rows)."""
    from canon import confirm
    from database import get_db_context
    from discography import fold_group_rows, wake_group_rows
    checked = confirm.required()
    with get_db_context() as db:
        out = fold_group_rows(db, into_copies=not checked)
        out["woken"] = wake_group_rows(db) if checked else 0
        db.commit()
    return out


def _name_cards() -> dict:
    """card_names_v1 (CARD-NAME-1). An album that left its group has the canon's
    word on its own before the step ends, or it would be called one thing now
    and another at the next pass. The artists of the albums whose deal is the
    canon's to do are due again: where it failed, and on a node fed by slices
    where the slices' rows say a card would change. So is an artist with an
    MBID nothing says is his (CANON-FLOOR-1): his pass has to ask the tiers
    that find an album by it before it goes."""
    from sqlalchemy import text
    from canon import card_names, confirm, content
    from database import get_db_context
    out: dict = {}
    if confirm.required():
        due = card_names.to_be_asked()
    else:
        out = content.apply_editions(dry_run=False, attach=False)
        due, regrouped = out.pop("failed"), sorted(out.pop("regrouped"))
        if regrouped:
            content.canonicalize_pending(artist_ids=regrouped)
            out["bound"] = content.distill_album_residue(dry_run=False, artist_ids=regrouped)["bound"]
    silent = sorted({r["artist"] for r in content.silent_mbids()})
    with get_db_context() as db:
        out["woken"] = db.execute(text(content.WAKE_OWNED_SQL + """ AND (ar.id = ANY(CAST(:silent AS uuid[])) OR ar.id IN (
            SELECT ta.artist_id FROM album_variants v JOIN owned_files f ON f.album_variant_id = v.id
              JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
             WHERE v.album_id = ANY(CAST(:due AS uuid[]))))"""), {"due": due, "silent": silent}).rowcount
        db.commit()
    return out


def _album_artists_back() -> dict:
    """album_artists_back_v1 (the module docstring's ledger): each album with
    a copy and no artist gets the one it was made under, whom the copy still
    names (album_variants.raw_artist). Copies that name several: the one whose
    name makes the album's id, else the oldest copy's."""
    from canon.identity import _ensure_artist
    from credits import NAME_MAX, lock_credits
    from database import get_db_context
    from sqlalchemy import text
    from uuid_utils import album_uuid
    out = {"healed": 0, "unnamed": 0}
    with get_db_context() as db:
        lock_credits(db)
        copies: dict = {}
        for r in db.execute(text("""
            SELECT al.id::text AS album, al.title, al.loose, av.raw_title, av.raw_artist
              FROM albums al JOIN album_variants av ON av.album_id = al.id
             WHERE NOT EXISTS (SELECT 1 FROM album_artists aa WHERE aa.album_id = al.id)
             ORDER BY al.id, av.id""")):
            copies.setdefault(r.album, []).append(r)
        for album, rows in copies.items():
            named = [r for r in rows if r.raw_artist]
            if not named:
                out["unnamed"] += 1
                continue
            credit = next((r.raw_artist for r in named for title in (r.raw_title, r.title)
                           if title and str(album_uuid(title, r.raw_artist, r.loose)) == album),
                          named[0].raw_artist)[:NAME_MAX]
            # A row that holds the name under another id is the artist (a rename keeps the id)
            artist = (db.execute(text("SELECT id FROM artists WHERE name = :n"), {"n": credit}).scalar()
                      or _ensure_artist(db, credit))
            db.execute(text("""INSERT INTO album_artists (album_id, artist_id, role)
                               VALUES (:a, :r, 'primary')"""), {"a": album, "r": str(artist)})
            out["healed"] += 1
        db.commit()
    return out


def _drop_folded_mint_slots() -> dict:
    """folded_mint_slots_v1 (B-267 (a)): the mint's slots phantom_group_fold_v1
    moved into an imported row that holds its author's tracklist, dropped
    (seed_import.drop_folded_mint_slots)."""
    from database import get_db_context
    from seed_import import drop_folded_mint_slots
    with get_db_context() as db:
        out = drop_folded_mint_slots(db)
        db.commit()
    return out


def _restate_slot_names() -> dict:
    """phantom_slot_names_v1 (CANON-SYNC-1C, L-c): the phantom slots minted
    before the mint took its recording's name, on the track that name keys
    (discography.restate_slot_names) — names held, none asked."""
    from database import get_db_context
    from discography import restate_slot_names
    with get_db_context() as db:
        out = restate_slot_names(db)
        db.commit()
    return out


def _slots_off_owned() -> dict:
    """slots_off_owned_v1 (CANON-SYNC-1E): every owned track's phantom slots
    of other recordings to their own keys (canon.occurrence.slots_off_owned)
    — names held, none asked."""
    from canon.occurrence import slots_off_owned
    from database import get_db_context
    with get_db_context() as db:
        out = slots_off_owned(db)
        db.commit()
    return out


_AI_NAMED_SQL = """
    SELECT DISTINCT coalesce(nullif(f.raw_artist, ''), f.raw_album_artist) AS raw, am.mbid::text AS mbid,
           a.name AS mb_name
      FROM artist_mbids am
      JOIN track_artists ta ON ta.artist_id = am.artist_id AND ta.role = 'primary'
      JOIN (SELECT track_id, raw_artist, raw_album_artist FROM media_files
            UNION ALL
            SELECT track_id, raw_artist, raw_album_artist FROM hqp_library_files) f ON f.track_id = ta.track_id
      JOIN artists a ON a.id = am.artist_id
     WHERE am.confidence = 'ai'"""


def _seed_ai_verdicts() -> int:
    """The AI canon's verdicts of before, as the reading reads them: it had
    renamed an artist row to the MB artist it judged; the files on that
    artist's tracks keep the verdict by the name their tags read as, where
    the reading's own rules find no one MB artist for it — namesakes
    included: a verdict is taken only where a copy leaves its name
    undecided (CANON-SYNC-1)."""
    from canon.occurrence import _ArtistReading, _Wait
    from db_pool import db_execute, db_query
    reading = _ArtistReading()
    seeded = 0
    for r in db_query(_AI_NAMED_SQL):
        if not r["raw"]:
            continue
        try:
            spelling, artists = reading._read(r["raw"])
        except _Wait:
            # a node fed by slices whose answers for the name are not here: the
            # verdict is kept, and is taken only where the name stays undecided
            spelling, artists = reading._spelling[r["raw"]], {}
        if len(artists) != 1 or len(next(iter(artists.values()))[1]) > 1:
            seeded += bool(db_execute("INSERT INTO ai_artist_verdicts (name, mbid, mb_name) "
                                      "VALUES (%(n)s, %(m)s, %(mn)s) ON CONFLICT (name) DO NOTHING RETURNING name",
                                      {"n": spelling, "m": r["mbid"], "mn": r["mb_name"]}))
    return seeded


# The product tables whose rows churn (QUERY-AUDIT-1 § 4; their autovacuum
# settings are delta 106's): what a crash recovery leaves unvacuumed among
# them is vacuumed once.
CHURNED_TABLES = ("track_artists", "tracks", "album_tracks", "albums", "album_genres",
                  "media_files", "embeddings", "embedding_segments", "listening_history")
# The pass's sessions, by name: a VACUUM runs on in the server after its
# client's process is gone, and the next start ends it (apply_pending)
MAINTENANCE_APP = "sautium-maintenance"


def stats_lost(cur) -> bool:
    """PostgreSQL started without the cumulative statistics it had.

    A clean shutdown writes them out and the next start reads them back,
    the shared counters' reset time with them; a crash recovery (a killed
    container, a power cut, a backend killed under the server) discards
    them, and every shared counter reads as reset at that start. A reset at
    or after the server's start is that — or a cluster with none to read
    (its first start) or someone's pg_stat_reset_shared(), each a server
    whose autovacuum counts from zero too; one that cannot be read counts
    as lost, which costs at most a vacuum of a table with none on record.
    The answer holds for the server's life; what was done since is each
    table's own record, and a clean restart before the pass ends leaves the
    rest to autovacuum."""
    cur.execute("SELECT coalesce(stats_reset >= pg_postmaster_start_time(), true) FROM pg_stat_archiver")
    return cur.fetchone()[0]


# Every btree index with a character(n) key and no INCLUDE columns (an
# INCLUDE index never deduplicates). PostgreSQL's 2026 minors rescinded
# btree deduplication for bpchar, since equal values may differ in image;
# an index built under an earlier minor still says in its metapage that
# deduplication is safe, and amcheck flags it — the master's eleven
# (QUERY-AUDIT-1 § 5). Their fixed-width hex values have one image each, so
# no answer was wrong; a rebuild under the running minor writes the
# metapage PostgreSQL asks for. Rebuilt under each server version the node
# runs (marker bpchar_btrees_<server_version_num>): a node on a minor from
# before the rescission builds them as it did, and its move to a later one
# needs them built again.
_BPCHAR_BTREES_SQL = """
    SELECT c.relname, n.nspname, c.relname FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN pg_am am ON am.oid = c.relam
     WHERE am.amname = 'btree' AND i.indisvalid AND i.indnkeyatts = i.indnatts
       AND n.nspname = 'public'
       AND EXISTS (SELECT 1 FROM unnest(i.indkey) k
                     JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k
                    WHERE a.atttypid = 'bpchar'::regtype)"""
# What a REINDEX CONCURRENTLY that failed leaves: an invalid copy, kept up
# by every write to its table until it is dropped
_REINDEX_LEFTOVERS_SQL = """
    SELECT n.nspname, c.relname FROM pg_index i
      JOIN pg_class c ON c.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE NOT i.indisvalid AND n.nspname = 'public'
       AND c.relname ~ '_cc(new|old)[0-9]*$'"""

# A REINDEX CONCURRENTLY waits for every session that holds its table: one
# left idle in a transaction would hold the pass at that index for good
_LOCK_TIMEOUT = "30s"


def _drop_leftovers(cur, stop, left: list) -> bool:
    """Drops what a failed REINDEX CONCURRENTLY left, after a wait like any
    item's; True when one could not be dropped."""
    cur.execute(_REINDEX_LEFTOVERS_SQL)
    leftovers = cur.fetchall()
    if not leftovers or _held(stop):
        return False
    kept = False
    for schema, index in leftovers:
        if stop():
            break
        logger.info("database maintenance: dropping %s, a failed rebuild's leftover", index)
        try:
            cur.execute(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(sql.Identifier(schema, index)))
        except psycopg2.ProgrammingError:
            raise
        except psycopg2.Error as e:
            if cur.connection.closed or stop():
                raise
            logger.warning("database maintenance: DROP of %s failed: %s", index, str(e).strip())
            left.append(index)
            kept = True
    return kept


def _held(stop) -> bool:
    """Waits while HQPlayer plays here or the quiet hours are on; True when
    the pass ends instead: the node stopping."""
    load_meter.listening.hold(stop=stop, quiet=True, on_line=lambda line: logger.info(
        "database maintenance: %s", line))
    return stop() or load_meter.listening.closed


_pass_conn = None
_pass_lock = threading.Lock()


def recover_maintenance(dsn: str, stop=lambda: False) -> dict:
    """Gives back what a crash recovery takes from autovacuum, and rebuilds
    the character(n) btree indexes under a new server version; returns
    {"rebuilt": n, "analyzed": n, "vacuumed": n}.

    A crash recovery discards PostgreSQL's cumulative statistics, and those
    counters are what autovacuum schedules from: with them gone a table
    waits for its share of churn again before it is analyzed or vacuumed,
    and every recovery starts that count anew. So every table with no
    analysis on record is analyzed — PostgreSQL's remedy for lost counters,
    which also re-estimates the dead rows and so puts the vacuum backlog in
    front of autovacuum; a table nothing has analyzed yet is one too, but
    for another session's temporary ones (the canon's, kept by a pooled
    session): the launcher's role is no superuser and is refused them. Then,
    when the statistics were lost (stats_lost), each churned table with no
    vacuum on record since is vacuumed and analyzed, smallest first (the
    analysis leaves them to it): the visibility map the heavy reads lean on
    is only a vacuum's. Before both, the btree indexes of _BPCHAR_BTREES_SQL
    are rebuilt once under each server version; the stage's end — the
    version's marker written, or a failed rebuild's copies dropped — is
    said at once (_rebuild_over), before any table. Each next item is asked for
    again after the wait before it, so what autovacuum did meanwhile is not
    done again, a backend started again during a pass goes on with what is
    left, and after a clean restart there is nothing to do. Removes no row
    anyone sees: dead row versions only.

    Background work of the heavy class: it waits before each item while
    HQPlayer plays here and through the quiet hours — only where there is
    one —, outside any transaction (each statement its own), skips a table
    another party holds a lock on — counted only when its record says it was
    done, named when it was not — and goes at autovacuum's pace. One item's
    failure is said and the pass goes on; the database going away ends it
    with its error, and the maintenance listener (start_maintenance) runs
    it again when the database answers. A stop ends its session, whatever
    it does then."""
    global _pass_conn
    started = time.monotonic()
    out = {"rebuilt": 0, "analyzed": 0, "vacuumed": 0}
    left: list = []
    failed: set = set()
    conn = psycopg2.connect(dsn, application_name=MAINTENANCE_APP, keepalives=1, keepalives_idle=30,
                            keepalives_interval=10, keepalives_count=3)
    conn.autocommit = True
    with _pass_lock:
        _pass_conn = conn
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT set_config('vacuum_cost_delay', current_setting('autovacuum_vacuum_cost_delay'), false)
                           WHERE current_setting('autovacuum_vacuum_cost_delay') <> '-1'""")
            cur.execute("""SELECT set_config('vacuum_cost_limit', current_setting('autovacuum_vacuum_cost_limit'), false)
                           WHERE current_setting('autovacuum_vacuum_cost_limit') <> '-1'""")
            cur.execute("SELECT set_config('lock_timeout', %s, false)", (_LOCK_TIMEOUT,))
            cur.execute("SHOW server_version_num")
            built = f"bpchar_btrees_{cur.fetchone()[0]}"
            rebuild = not _marked(conn, built)
            lost = stats_lost(cur)
            churned = list(CHURNED_TABLES) if lost else []
            if rebuild and _drop_leftovers(cur, stop, left):
                failed.add("rebuilt")
            if not rebuild:
                _rebuild_over()
            # Each next item is one not tried yet: a rebuilt index by its
            # name, since its rebuild gives it a new oid
            stages = (("rebuilt", "REINDEX INDEX CONCURRENTLY {}", _BPCHAR_BTREES_SQL + """
                          AND c.relname <> ALL(%(tried)s::name[]) LIMIT 1""", None) if rebuild else None,
                      ("analyzed", "ANALYZE (SKIP_LOCKED) {}", """
                          SELECT relid, schemaname, relname FROM pg_stat_user_tables
                          WHERE last_analyze IS NULL AND last_autoanalyze IS NULL
                            AND NOT starts_with(schemaname, 'pg_temp_')
                            AND NOT (schemaname = 'public' AND relname = ANY(%(churned)s)
                                     AND last_vacuum IS NULL AND last_autovacuum IS NULL)
                            AND relid <> ALL(%(tried)s::oid[])
                          LIMIT 1""", "last_analyze"),
                      # PARALLEL 0: one process, as autovacuum — no index workers
                      ("vacuumed", "VACUUM (ANALYZE, SKIP_LOCKED, PARALLEL 0) {}", """
                          SELECT relid, schemaname, relname FROM pg_stat_user_tables
                          WHERE schemaname = 'public' AND relname = ANY(%(churned)s)
                            AND last_vacuum IS NULL AND last_autovacuum IS NULL
                            AND relid <> ALL(%(tried)s::oid[])
                          ORDER BY pg_total_relation_size(relid) LIMIT 1""", "last_vacuum"))
            for done, statement, ask, record in filter(None, stages):
                tried: list = []
                while True:
                    cur.execute(ask, {"churned": churned, "tried": tried})
                    if cur.fetchone() is None:
                        break
                    if _held(stop):
                        return out
                    cur.execute(ask, {"churned": churned, "tried": tried})
                    row = cur.fetchone()
                    if row is None:
                        break
                    key, schema, name = row
                    tried.append(key)
                    try:
                        cur.execute(sql.SQL(statement).format(sql.Identifier(schema, name)))
                    except errors.UndefinedTable:
                        # Dropped since it was asked for: a dump load's swap, a
                        # merge's scratch schema.
                        continue
                    except psycopg2.ProgrammingError:
                        raise
                    except psycopg2.Error as e:
                        if conn.closed or stop():
                            raise
                        logger.warning("database maintenance: %s of %s failed: %s",
                                       statement.split(" ", 1)[0], name, str(e).strip())
                        left.append(name)
                        failed.add(done)
                        continue
                    if record is None:
                        out[done] += 1
                        continue
                    cur.execute(f"SELECT {record} IS NOT NULL FROM pg_stat_user_tables WHERE relid = %s",
                                (key,))
                    row = cur.fetchone()
                    if row is None:
                        continue                     # dropped since: a dump load's swap
                    if row[0]:
                        out[done] += 1
                    else:
                        left.append(name)
                if done == "rebuilt":
                    if "rebuilt" in failed:
                        # A rebuild that failed after its build (a transaction
                        # older than the lock_timeout) left its copy, kept up
                        # by every write until it goes: it goes now, not at
                        # the next pass
                        _drop_leftovers(cur, stop, left)
                    else:
                        _mark(conn, built)
                    _rebuild_over()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        if not stop():
            raise
        return out
    finally:
        with _pass_lock:
            if _pass_conn is conn:
                _pass_conn = None
        conn.close()
    if any(out.values()) or left:
        logger.info("database maintenance: %d btree indexes rebuilt under this server, %d tables analyzed "
                    "with none on record, %d vacuumed after a crash recovery (%.0f s)%s",
                    out["rebuilt"], out["analyzed"], out["vacuumed"], time.monotonic() - started,
                    f"; left for another pass: {', '.join(left)}" if left else "")
    return out


_maintenance = None
_maintenance_stop = None
# The pass's rebuild is due from the backend's start, and from each reconnect
# of its listener, until its stage ends however it ends. ARTIST-KIN-1's rounds
# wait for it (artist_kin._settled): a round's snapshot held a REINDEX
# CONCURRENTLY past the lock_timeout at the first start of 0.3.9 (B-405). The
# stage's end is their event (on_rebuild_over); the analyses and a crash
# recovery's vacuums after it wait on no snapshot, and hold nobody.
_due = threading.Event()
_due_lock = threading.Lock()
_on_rebuild_over: dict = {}


def on_rebuild_over(name: str, fn) -> None:
    _on_rebuild_over[name] = fn


def rebuild_due() -> bool:
    return _due.is_set()


def _rebuild_over() -> None:
    """The one end of the rebuild's due: its stage ended — done, failed, or
    nothing to rebuild —, or the pass ended before it, or the listener did
    (its stop, a death in its connect before any pass). Said once."""
    with _due_lock:
        if not _due.is_set():
            return
        _due.clear()
    for name, fn in list(_on_rebuild_over.items()):
        try:
            fn()
        except Exception:
            logger.exception("database maintenance: on_rebuild_over %s failed", name)


def _pass(stop) -> None:
    """The listener's connect: one pass; one that ended before its rebuild
    stage did (the database away, a bug, the stop) lets the due go."""
    _due.set()
    try:
        recover_maintenance(settings.database_url, stop=stop)
    finally:
        _rebuild_over()


def start_maintenance() -> None:
    """recover_maintenance at the backend's start and again whenever the
    database answers after it went away — a crash recovery the backend lived
    through (a server process the kernel killed, PostgreSQL's container
    killed past its stop timeout) is one: its listener's connection, which
    listens for nothing, goes with every session, and its reconnect is the
    event. The pass runs on the listener's thread, one at a time; one the
    database left is a failed sweep, run again on the next connection. Its
    rebuild is due from this call, before the listener's thread connects: a
    party that waits for it and starts later in the start (artist_kin) never
    goes first; whatever ends the listener lets the due go."""
    global _maintenance, _maintenance_stop
    from db_pool import Listener
    stopping = _maintenance_stop = threading.Event()
    _due.set()
    _maintenance = Listener("database-maintenance", (), lambda notifies: None,
                            on_connect=lambda: _pass(stopping.is_set), on_end=_rebuild_over)
    _maintenance.start()


def _end_in_server(pid: int) -> None:
    """The pass's session ended in the server, and waited for there. Ended,
    not cancelled: a cancel that comes between two statements is dropped, and
    the next one — an hour's VACUUM — ran on after the node (B-651)."""
    try:
        conn = psycopg2.connect(settings.database_url, connect_timeout=5)
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        finally:
            conn.close()
    except psycopg2.Error as e:
        # The server away or stopping: nothing runs there, and the next
        # start ends what a killed one left
        logger.warning("database maintenance: its session was not ended in the server: %s", str(e).strip())


def stop_maintenance() -> None:
    """The pass ends: a wait at once, its session in the server whatever it
    does there. One that has no session yet finds the stop said before its
    first item."""
    if _maintenance_stop is None:
        return
    _maintenance_stop.set()
    load_meter.listening.interrupt()
    with _pass_lock:
        if _pass_conn is not None:
            _end_in_server(_pass_conn.info.backend_pid)
    _maintenance.stop()
