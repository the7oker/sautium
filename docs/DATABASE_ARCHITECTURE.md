# The data model — Sautium

This doc is the data model's record:
- the conventions, each with its mechanics and dates (their rules, one line
  each, are CLAUDE.md § Data Model Conventions; the records moved here from
  CLAUDE.md on 2026-12-05);
- the external services and the pace each is asked at;
- the enrichment pipeline's gates;
- the Last.fm layer's tables and the fetch ledger that keeps enrichment
  idempotent;
- the key modules.

The whole schema — every table, index and enum — is
`desktop/migrations/001_initial.sql`, the single readable source of truth
(CLAUDE.md § Migration & DB Workflow).

---

## In brief, and the backups (the README's Database section)

(Moved here from the README on 2026-12-06.)

The canonical schema is **`desktop/migrations/001_initial.sql`** — the single
source of truth for a fresh install (all types, tables, indexes and triggers).
The backend's migration runner applies it on the node's first start — Docker
and launcher alike — and the deltas after it. Highlights:

- **Numbered deltas on top of the baseline**: `001_initial.sql` is the
  readable source of truth for a fresh install, and every change also ships as
  an idempotent `NNN_<change>.sql` that existing nodes apply on start.
- **Normalized multi-source metadata** (`artist_bios`, `artist_tags`,
  `similar_artists`, `album_descriptions`, `lb_recording`) with a `source` column or
  a dump version for provenance — not JSONB blobs.
- **`media_files.id` identifies a FILE, `tracks.id` (UUID) identifies the
  MUSIC** — everything above the file speaks the UUID, which is what makes
  not-owned music playable through the same API. A single-file rip with a
  `.cue` sheet is N rows on one file, each bounded by its start/end offsets.
- **"Owned" is the `owned_files` view** (since 2026-09-27): this node's
  `media_files` plus `hqp_library_files`, the copies of an album held in the
  library of an HQPlayer on another machine — an album variant located
  there, with no bytes here.
- **Deterministic UUID v5** for all shareable entities (Artist, Album, Track,
  Genre, Tag, EmbeddingModel) so the same data on different nodes collapses to
  the same ID. Namespace `adc1ec0b-2c81-5e26-9938-a369c6f7a5e1`.
- **Albums have no `artist_id`** — artists derive via `track_artists`, so
  compilations/features/collaborations work without nullable FKs.
- **`ON UPDATE CASCADE`** on track/album UUID FKs so artist-name normalization
  can safely rewrite UUIDs.

Backups are a product feature, not a hand-run `pg_dump`: `docker exec
sautium-backend python -m backup create --now` writes
`./data/backup/sautium-backup-<node>-<date>.sbk` (the launcher has the same
under Settings & Tools › Backup & Restore; without `--now`, as a scheduled
task runs it, the backup waits while HQPlayer plays on this machine), and

```bash
docker compose stop backend
docker compose run --rm --no-deps backend python -m backup restore /app/data/backup/<file> --replace
docker compose start backend
```

rebuilds the node from it — on a node that holds its identity already (made
anew from its nickname and password, or brought by its identity file): the
backup opens by that key (`--db music_ai_test` restores beside the live
database; `python -m backup selftest` round-trips and compares row counts).
The `mb_*` and `lb_*` tables come back empty — the dump loaders or the P2P
slice cycles refill them.
Share exports (`python -m backup export`) go to `./data/export/`.

---

## Conventions and their records

### Normalized schemas, not JSONB blobs

**Normalized schemas, not JSONB blobs.** External metadata (Last.fm,
MusicBrainz, ListenBrainz) lives in normalized tables (`artist_bios`,
`artist_tags`, `similar_artists`, `album_descriptions`, `lb_recording`)
with a `source` column or a `dump_version` for provenance. We migrated away from JSONB — functions on JSONB
get unreadable fast and can't be indexed cleanly.

### The Last.fm layer is LOCAL-ONLY

**The Last.fm layer is LOCAL-ONLY.** `artist_bios`, `artist_tags`,
`similar_artists`, `genre_descriptions` carry no seal columns and no
`imported` flag, and stay out of the sync protocol, the holdings filter,
carry, the share export and the seed bundle (since 2026-09-19, migration
019): Last.fm's API terms do not allow redistributing its answers, so
every node fetches its own by name — the layer is reproducible from the
API for two calls per artist. The `listeners` count is still read
LOCALLY as the rarity proxy (announce tail, carry order).
`album_descriptions` and `album_genres` are local for a different
reason: albums never sync by UUID.

### The owner's imported histories are LOCAL-ONLY and born canonical

**The owner's imported histories — Last.fm's and ListenBrainz's — are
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
that means "imported" reads `source <> 'sautium'`. A joined credit ("A &
B", "A, B") is read as a file's tag artist is, by the same code
(`scrobbles._Credits` over `occurrence._ArtistReading`, 2026-12-24,
B-623): whole where MusicBrainz registers it, else its first part where
MusicBrainz knows every part — so the listen is on the track a file of
that tag is on ("A feat. B" and "A vs. B" are cut by `canon.split`, as a
file's tag is). A node fed by slices reads an "&" or a comma by the rows
its slices hold, once the pool was asked for the whole name; it asks the
pool for no part, and a slice that names one makes the credit due again.
A matching pass asks MusicBrainz for a song's recordings one at a time
and stops at the first that can be its track; its waits end by the
answer or the slice that comes, never by another pass. No entity is ever
named after a service's strings or MBIDs, which are hints: a ListenBrainz
recording MBID places a listen only on a track here that already carries
that recording and whose title is the listen's (stage A′); inside the
resolved artist's catalogue either service's MBID ranks its row first where
the title is the listen's, and last where the title is one the canon's forms
do not know but can be the same song's (a slip, a word more, another script;
never another take or part: `scrobbles._one_song`, 2026-12-25) — else it
says nothing. Sautium's own plays come back
from both (it scrobbles to Last.fm and, with the person's switch, submits
to ListenBrainz — `backend/listenbrainz_submit.py`, an outbox sent on
events; a listen names an artist's MBID only where the artist holds one,
bound neither by a guess (`phantom`) nor by the AI canon (`ai`), since
2026-12-14, B-433): "the same listen" is `play_stats.same_listen` (the start within
10 s, time only — autocorrect renames), and the native record always
wins; one listen in both histories is one row, under the source placed
first. Removing one source's history clears the other's watermark and
reads it again (its copy of a shared listen was left out). Imported
listens count as engagement like any completed listen; their
Listening-history cards are generated (`listening_sessions.source`, the
first listen's) and rebuilt with them. Nothing of it leaves the node but
the owner's own `.sbk`; the ListenBrainz token is the account's
(`user_settings`, restored by a `.sbk`, never merged, served by no route).

### Listening statistics come from ListenBrainz and DO travel

**Listening statistics come from ListenBrainz and DO travel.** Track
popularity left Last.fm on 2026-09-20 (migration 020 dropped
`track_stats`): `lb_recording` / `lb_artist` hold per-MBID listen and
listener counts aggregated from the ListenBrainz statistics dump (CC0).
They are LOWER BOUNDS — the dump carries each LB user's top-1000 list,
not every listen — so consumers rank by them and never quote them as
totals. The project sums them once (`scripts/lb-tables.py`) and a node
loads the ready rows (since 2026-12-27, LB-READY-1: one package of 165 MB,
its sum pinned in `desktop/lb_tables.json`, so the signed release vouches for
it; RELEASING § The listening statistics); until then each dump node took the
archive of 25 GB and summed it itself. A recording's credit (`artist_mbids`,
what a slice finds it by) is the one most of its listeners' lists have, else
the item's own `artists` (since 2026-12-28; PROGRESS). A dump node
(`backend/lb_dump_load.py`, opt-in like the MB
dump, its own `listenbrainz.db_version` marker, a load that was cut
finished at the next start where its package is on the disk: HARDWARE-TIERS
§ A dump's automatic update runs at night) serves per-artist-MBID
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

### UUID v5 for all shareable entities; a file's identity

**UUID v5 for all shareable entities.** Same data on different nodes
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
rule that recomputes an id from a row takes it. **An album's kind is an
input of its id** (since 2026-12-14, SINGLES-1 B-400): an artist's loose
tracks — the groups the folder rule would title by a folder named after
their one artist or by a bracketed mark (`[TR24]`, `[MP3]`; a Various
Artists pile whose container folder names a credited artist is his), none
an untagged run 1..N — are one album per artist,
`uuid5(NAMESPACE, "album:{normalize(artist)}:#loose")`
(`uuid_utils.loose_album_uuid`; `#loose` is no title's key), marked
`albums.loose` and named "Other tracks" (`album_identity.LOOSE_NAME`, not in
the id), each folder one copy (`album_variants.raw_title` = `#loose`). Every
rule that recomputes an album id from a row takes the kind
(`album_uuid(title, artist, loose)`): the scanner's mint and mover, the
artist rename (it re-keys the album under the new name), the compound
split, `_renormalize_albums`, `_verify_identities`, the settle's
`ids_follow_artists` ("A card takes the id its artist makes" below); the album renames and
the edition reset (`mb_split_editions`) leave it as it is. It holds no
release group (`chk_albums_loose_ungrouped`): no canon tier gives it one,
it is never arriving, and an album that goes into it whole leaves its
group, year, cover and the group's genres behind. **The canon has the last
word**: the cascade asks each of its copies alone that holds the artist's
tracks only (a lift moves the whole folder), named by its folder (a
bracketed leaf by its nearest ancestor that is no mark,
`album_identity.lifted_title`); a copy that verifies against one release
group by the bidirectional gate leaves it as that album, the move and the
group in one transaction (`canon.content._lift`), and the folder rule reads
the verdict on the copy its files sit in (`scanner.bound_files`,
`CANON_BOUND`: a group the cascade, the positional tier or the person gave
— never the AI canon's, never the mint's) as its input, so the copy stays
out, whatever credit an older scan stored for it. An import and a lift of
one copy never overlap: the importer — a scan, an HQPlayer library's sync —
holds its folders' stripes from its first classification to its last write,
and the lift its copy's as its transaction's first statement
(`scanner.folder_stripes`: a copy root hashed onto 256 advisory locks per
sink, taken in ascending order, so two importers never wait for each other);
a copy the import made other than the one asked is not lifted, and its
artist stays due. What the cascade leaves of an artist's tracks in loose
copies — his own or another artist's (a remix, a feature) — binds one
track at a time (since 2026-12-14, LOOSE-MATCH-1 B-445;
`canon.content._loose_residue`): the track layer's own match over those
files alone and its gates (a dominant artist MBID carrying at least 60 % of
the hits, a lone hit only on an exact title), under an MBID the plan binds
the artist to (its verified albums' and lifts'), written in `apply_artist`'s
one transaction after its lifts; a copy the plan lifts is never in it. A
node fed by slices re-makes it on MusicBrainz's answers as the track layer
does. An artist whose albums are only loose copies no pass verifies or
lifts is the track layer's (`canonicalize_trackonly`), as one with no album
is. The bucket keeps no group, and no identity rule changes: a bound loose
file is titled as any bound file is (`bound_title`, below). A share carries the kind; a row that arrived
without it takes it from the files' scan. **Which files are one album is
asked by a key of every script** (since 2026-12-22, KEY-SCRIPT-2 B-547):
the folder rule, the sibling-disc join, the canon's group gate, the editions
and the missing albums compare titles by `discography.release_match_key`
(`compare_key` over the title with its edition, disc and article off;
"Диск 1" is a disc as "Disc 1" is), and a title that names no album ("CD 1")
has no key and matches nothing — two such copies are one album only in folders
named as discs. A tag "Unknown Album" (a disc ripped with no network) is no
album tag to the folder rule since 2026-12-24 (CANON-MEND-2, M6): the folder
names the album, and three such discs in three folders are three albums, not
one in three copies. A folder read before is put right when a scan reads a file
in it again or anew; an HQPlayer library's sync moves none of its rows. The key
is never an id: `album_uuid` takes the title itself, so a different key only changes which title a folder's files get. The key of
before kept a-z0-9 alone, one empty key for every Cyrillic, Greek or Japanese
title; `album_titles_v1` undoes once what it joined (`canon/album_titles.py`,
the owner's yes 2026-12-22): copies of sibling folders and the albums of one
folder part by today's rule, the card staying with the files of its release
group; and an album that took another's release group by the empty key — its
attach is `overlap_verified` or the confidence the editions step copied, no
copy is bound by its positions, no person, author or seed pick stands behind
it, and under half the files of the cards of its title are the group's
recordings — drops the group with its genres, tracklist, cover address and
year and takes its own title back. The step only takes apart: where today's
rule would fold a folder's files away, a card two of them name stays. It reads
the stored tags, moves rows through `scanner.move_albums` and
`occurrence.settle_copies`, and wakes the canon (`artists.last_mb_sync`, the
primary artists) and the missing albums (`last_album_sync`, every credited
one) of the owners of an album whose tag's or card's title has another key
than before (`album_titles._read_otherwise`: any title of another script, an
accented one; not one whose only sign outside ASCII is an apostrophe or a
dash). **An album of several discs is called what its discs' album tags
share** (since 2026-12-25, DISC-NAME-1 B-648; `album_identity.shared_title`):
"Harbour (CD1)" and "Harbour (CD2)" are "Harbour", less the mark, the
separator before it and a subtitle the tags do not share; an album of which
one disc is here keeps that disc's tag. Until then it was called after the
disc a scan read first, and as the title is an input of the id, the id was
that disc's too. The title is worked out again from the tags of every file the
album holds by whatever changes those files or tags, in the same transaction
(`scanner.name_by_discs`: the import, the re-read, the mover, the CUE
supersede, a removal, an HQPlayer library's forgetting), so the order the
discs come in says nothing, and an album one of whose discs is removed for
good is called by the disc left; a disc that is only away keeps its rows, and
the name. Tags that name no album ("Disc 1", "Disc 2") leave it to the folder
the discs lie in (`album_identity.folder_title`: not a disc's or a bracket's
mark, not the artist's own folder, not the library's); tags that share no
name, differing by more than the mark, to the first of the discs' titles. A
part or a volume that ends the titles ("Vol. 2", "Часть 2") is a mark of the
part as "CD 2" is among files the folder rule has made one album; it joins
nothing, and two volumes that are two albums stay two. A name the tags spell
two ways is one id, spelled as the first by the alphabet. The album is re-keyed and what
names it follows, all that one walk names at once
(`canon.identity.rename_albums`, since 2026-12-25, CANON-ROADS-1): two albums
that trade their marks, or a row that moves on by one, stay as many albums,
each with its rating and sessions. So a walk commits between two names, never
within one: the files whose album tag changed are read name by name, wherever
they lie, and the others after them (`scanner.reread_metadata`, since
2026-12-25, CANON-ROADS-2). Two that trade their whole titles in one walk, or
a chain of them, are one answer as well (`scanner._give_up_names`, since
2026-12-26, SCAN-CANON-1): each row goes with its files. A row cannot go that
holds MusicBrainz's tracklist, another copy (a second folder's, an
HQPlayer's) or the rest of a copy's files, or that the seed picked and that
comes apart. A ring with such a row in it, or a chain from one to a card that
stays, trades copies: every album of it keeps its name with its rating and
its evenings, the files change cards, and the evenings' songs name the card
their files are on. An album that takes the name of a card that stays, while
no files take its own, joins that card, and of two ratings the card's stays.
Where another card has the name already the two are one
album in two copies, and copies whose tags name two albums part, the card
staying with the larger part. An album of a release group is called what
MusicBrainz calls it and is not asked, nor is one the canon called something
no disc says. `disc_names_v1` names once the albums a node had before
(`db_migrate._name_disc_sets`), for a scan opens only a file that changed:
those with no release group that no person (a refused group, a seed pick) and
no other node said anything of. It changes a name and nothing more: an album
whose tags share no name, or only spell it otherwise, stays as it is called,
and so does one whose new name a card has already, anyone's, owned or only
listed, with a group or without; of two that would take one name the first by
id takes it. A scan has no such rule: a set new to it meets the card of its
name as a plain album of that tag does. **A file's title and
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
Artists, a credit's first name (below), a name MB registers whole
kept (its joining word spelt `&`, `and` or `+`: "Florence And The
Machine" is "Florence + the Machine"), a compound every part of which MB
knows its first part (its joining words in any case since 2026-12-20,
CANON-WITH-1 B-516: a tag title-cases MB's " with " — "Jeff Golub With
Brian Auger" — and was read whole while "with" read as Jeff Golub; a run
of its parts MB registers whole, compared as the whole is, one part — from
the head, the longest — since 2026-12-21, CANON-WITH-2: the parts were cut
at every separator at once, so "Flowers And Sea Creatures & Da" read as
"Flowers", in lowercase before 2026-12-20 too, `content.compound_parts`).
The whole, a run and a part are each compared as spelt (case aside) and,
where no MB artist is spelt so, by `f_unaccent` over the tag's spelling and
MB's own punctuation (`match.registered_whole`, `match.part_mbids`; since
2026-12-23, NAME-SPELL-1 B-540: by `lower()` alone until then, so "U2 &
Sinéad O'Connor" was read whole for MB's "O’Connor", "E-Mantra & XOA" for its
U+2010 hyphen). The spelling decides first, so a part one artist bears never
turns ambiguous for another's accent; and parts known but for an accent do not
cut a name MB holds as an alias of an artist who is none of them ("Lil' Jon &
The East Side Boyz", `match.respelt_whole`). Then ONE MB artist, written as
its name — by name (&↔and↔+, MB's punctuation, the unaccent fold), by alias
where the name is no compound and by its own spelling (never its joining word
respelt: MB keeps a collaboration's "X and Y" as an alias redirected onto a
member), an inverted "Last, First" by sort name. MB's special-purpose artists
are nobody here, in a credit head and in a similar artist's stub (since
2026-12-24, CANON-MEND-2; until then Various Artists alone, so a file tagged
"Unknown Artist", an alias of [unknown], was read as "[unknown]"): a word one of
them bears names the artist whose own name it is ("Nature"), and nobody by an
alias or as a looser candidate. The spellings are one copy,
`mb_slice_queries.name_spellings`, which the slice server probes too. Several
candidates: the one whose discography holds the copy's album, else whose
recording of the file's title is of its length (2 s), or two of the copy's
titles, while no title is another's; a name that is one candidate's own MB
name is that artist.
**A credit's first name** (`split.detect_compound_type`, the one rule for a
file, a similar artist, a scrobble and a provider's search): "feat." and
"featuring" always cut; "ft.", "vs.", "pres.", "aka" and "meets" only where MB
registers no name around the word — the whole, or a run of the pieces about
it of up to three joins, the most such a name of MB's holds
(`mb_slice_queries.names_around`) —, by an artist's name, never an alias, the
abbreviation's full stop there or not. Since 2026-12-24, CANON-MEND-2: until
then every one always cut, so "Boy Meets Girl" was "Boy" with a guest "Girl",
"MC 900 Ft. Jesus" was "MC 900"; `whole_names_v1` settled once the copies cut
so. A node without the dump asks the other nodes for those names, off the tag
as the canon cleans it, and for the other parts of a list the word stands in
("Ann" of "Boy Meets Girl & Ann": `mb_slice_queries.names_read`, one pool with
the rest, `pending_slice_names`), and cuts until a slice brings one: the file
is on the first name meanwhile, the slice wakes that artist, and MusicBrainz's
answer on the slice's row decides as in any reading here. The file then ends on
the id a node with the dump gave it, and its album's credit goes with it,
whatever else the first name's artist owns (`occurrence._album_credit_follows`).
A name nobody registers is a signed zero-match and stays cut.
No fit: the canon's looser candidates (a prefix, a reorder, a re-encoding,
the trigram search — `artist_loose_candidates`, kept under
`MB_DATA_MARK_SQL`), the one an alias of whose is the name but for its marks
(`name_key`: ВИА «…» for a tag without the quotes; since 2026-12-22,
KEY-SCRIPT-2: two such artists, another's own name, a compound decide nothing
by it), else only by the album, and since 2026-12-24 (CANON-MEND-2) only
where that one holds one of the copy's titles too: "Stone Garden" (whom MB
lacks) with an album "Live" was read as "Stone Gardens", who has a "Live" of
other songs. A node fed by slices holds an artist's recordings only with his
own slice, which nothing asks for by the tag's name: without it the album
decides there alone. What is left — no fit, an
undecided ambiguity, namesakes no channel fits ("Jon") — is the AI
canon's residue: its verdict on the name (`ai_artist_verdicts`, local,
never travels — the owner's word) is taken there, else the name as read.
Since 2026-12-06 (AI-CANON-2) the AI canon is shown, per name, its own
files' albums, folder and titles with lengths, and per candidate — the
reading's, a sort name's, a compound's parts — the groups, an album of
the copy among them and its recordings of the owned titles; on a node fed
by slices only MusicBrainz's answers by MBID (the artist, its groups, one
release of a group holding the copy's album), a name waiting until they
arrive (subject `ai_canon`, whose arrival wakes its run). Its name guard
also takes a pick MusicBrainz holds the library's name for (name, sort
name, alias, alias sort name). A run applies a pick only at `conf` high;
the rest, a SKIP and a guarded pick are kept in `ai_artist_abstentions` with a digest
of what the model was shown and asked again only when it changes (a name
proposed on a node fed by slices that MusicBrainz's answer did not bear
out is not kept: the answer is no part of the digest; one whose answer is
not here waits for it as a candidate's does, never on a timer). A guarded
pick is weighed again by the guard alone each run; a remembered pick lands
only on MusicBrainz's answer for it as it stands (gone or merged:
forgotten). A special-purpose artist (Various Artists, [anonymous], …) is
never a candidate or a pick. On a node fed by slices a proposed name is one
artist only among those its own slice matched (a closed world; until the
slice is here it is asked through `ai_slice_asks`, the proposing name
waiting and woken by the slice's arrival); a remembered proposal is weighed
against that slice again. A pick other than the row's link by another
source is held for the owner (memo kind `binding`, the links in the
digest). Since 2026-12-19 (AI-CANON-UNSURE-1, B-486) a pick of another
level waits on the AI screen's "Not sure" list (`ai_canon.not_sure_picks`,
read off the memo — its length is the count), where the owner applies it
or refuses it one by one; no run applies med. His Apply writes the verdict
a run writes, under the run's lock and with no model, said as his
(`ai_artist_verdicts.decided_by` `owner`, ENUM `ai_decider`; the link stays
`ai`, so it travels as little); the memo's row stays, `approved_at` set,
as what he applied, which his Undo withdraws (the verdict, its link where
still the AI's and named by no other verdict, the copies settled again).
An Apply whose answers or catalogue are not here keeps his yes
(`approved_at`): their arrival lands it with no model (`land_approved`,
`approved_artists`) — a run's first step where the tier runs, alone
where its switch is off. His Not this one is kept by name and pick, never
by digest (`ai_artist_refusals`; a dump node's digest holds the MB data
mark): that artist is no candidate of the name again and is named to the
model as one it is not (`not:`), which asks the name again; a run that
picks it anyway, at any level, applies nothing (memo kind `refused`); a
verdict of the AI naming it is withdrawn with it (while a dump load
holds the dump lock it waits, and nothing is changed). Its Undo puts back
the row it took off the list (`turned`), never one a run wrote since; one
that turned no row (it withdrew a verdict a run landed on its own) offers
no Undo. His
words take the run's lock, and a run lands nothing against one said
while the model thought (a pick he applied, an artist he refused). The
verdict, its settle and its link are one transaction; a
settle that moves nothing (its copies wait on MusicBrainz) keeps no
verdict. Its link (`artist_mbids.confidence = 'ai'`, the lowest tier)
never leaves the node either (since 2026-12-14, AI-CANON-LOWS-1, B-433):
the share and the seed write neither the row nor an album credit naming
it, nor this node's MusicBrainz word and type of an artist holding one
(they are read over all its links at once; a word a bundle carried here
still goes), nor an album no copy holds minted off it
(`sync_queries.AI_MINTED`: the discography reads every link, and its own
use here stays); an import drops another node's (a file of 0.3.12 or
before carries them); the carry's offer takes it as no anchor, nor such an
album's slot; a ListenBrainz listen names it not (nor a `phantom` link);
Last.fm is never asked by it (`is_vocalist` travels); a merge on an MBID
collision moves it at its own tier (until 2026-12-14 every moved link came
back `overlap_verified`). The cascade's verification of the same pair
raises it to `overlap_verified` (`apply_artist`, the track-only pass), and
the albums minted off it travel from then on. So it raises the phantom
canon's `phantom` link (a name and genres, written while the artist had no
file), and each canon pass's `promote_name_anchors` raises a `phantom` or
`name_exact` link that the artist's own files' recordings credit (since
2026-12-19, PHANTOM-ANCHOR-1, B-487: nothing raised a `phantom` link before,
and an artist a similar-artist stub before his files came stayed out of the
carry — 53 owned artists, 508 tracks, on the master's copy). A dry run queues no
MusicBrainz ask on any tier (since 2026-12-14, B-435).
On a node fed by slices (`confirm.required()`) the slice nominates and
MusicBrainz decides here too: a candidate counts only as MusicBrainz's
answer for its MBID bears it out (its name, alias or sort name; never a
refuted pair), written as MusicBrainz names it, and the album, title and
print channels read MusicBrainz's answers; an answer not here yet leaves
the tag's spelling and is asked for the artist the file is on, whose pass
its arrival wakes. A refuted pair is remembered until MusicBrainz says other
names of that artist (since 2026-12-24, CANON-MEND-2, M8; before, until a dump
load, so a node without one refused the right artist for good): the answer
that brings them (an alias added, a rename, a merge, an MBID it did not know)
opens the pair and makes its artist due (a heard credit too), and his next
pass weighs it by that answer (`mb_answers._forget_refuted`). A heard credit
with no files is bound here on MusicBrainz's credits of up to three of its recordings, all asked at
once, and only where they name one artist (M7, the same date; before, the
first recording that answered decided, where a node with the dump calls two
namesakes ambiguous). An artist row every file left for one row hands its
MBIDs to that row — since 2026-12-21 (CANON-WITH-2) only those whose
artist MB names by that row's name, or an alias where that name is no
compound: a binding names an artist, and the files may have gone to
someone else (a compound's head, a re-tag); such a binding stays on the
row the canon bound.
**The reading is the one writer of a file's track**: the canon's rename
(`recanonicalize_artist`) and split (`normalize_compound_artist`) leave an
artist row a file's identity names where it is (`identity.names_a_file`)
and write facts only (an MBID, members); the cascade then binds a split
row's albums and files as any artist's, the MBIDs staying the members'
(since 2026-12-20, CANON-WITH-1: until then the pass went on to the primary
member, who held none of the files, and the row's albums stayed unbound,
split again every pass); the AI canon writes a verdict and
settles. `occurrence.settle_copies` is the one replay: the scanner's import
and re-read, the end of each batch of a canon pass (after an own cascade
binding of an older matcher the batch did not state again is dropped), a slice import
that names a file's artist, accents and punctuation aside (it wakes that
artist's pass), an AI verdict,
the end of an identity migration, and `db_migrate`'s `file_identity_v1`
and `compound_case_v1` (2026-12-20: once, the copies whose tag artist joins
its names in a case other than lowercase, or whose `+` spelling MB registers
whole; since 2026-12-21, CANON-WITH-2, before a release carried it, also
those with a run of parts MB registers whole; and since 2026-12-21,
CANON-WITH-3, before a release carried it, each of their tracks moved or
not rid of the featured credits below) and `name_spellings_v1` (2026-12-23,
NAME-SPELL-1: once, the copies whose tag artist the comparison above cuts
otherwise than `lower()` alone did; the featured credits of the moved tracks
only) and `whole_names_v1` (2026-12-24, CANON-MEND-2: once, the copies whose
tag artist was cut inside a name MB registers whole; the featured credits of
each of their tracks).

**A bound artist wears MusicBrainz's capitals** (since 2026-12-25,
ARTIST-CASE-1, B-641): "PINK FLOYD" bound to MusicBrainz's "Pink Floyd" is
written "Pink Floyd". The id folds the case, so to the canon's rename the two
were one name, and every mint leaves the row it finds: the first tag's
capitals stayed for good. `canon.content.write_mb_capitals` is the one place
that writes them, `artists.name` with its Latin form: at the end of every
canon pass (`canonicalize_pending`) over all bound artists, whoever was due,
which is also what heals a node that was there before, and after the phantom
layer's own binds. Capitals alone: a name that differs by an accent or a mark
too stays as it goes above, and an artist nobody bound keeps his tag's form.
Whose name: the dump's, or on a node fed by slices MusicBrainz's own answer
about the artist, never a peer's row; with no such answer here (nobody asks
one for a heard credit head, whose recording named him) nothing is written.
An artist of several MBIDs keeps a name one of them has;
where every one is his name but for capitals he takes the first by code
points, and where one is another name, or not known here yet, nothing is
written, for the row may hold two people. The AI canon's memos of a name
(`ai_artist_verdicts`, `ai_artist_abstentions`, `ai_artist_refusals`), kept by
its letters, follow it, and the owner's word from a page drawn before finds
them (`ai_canon._kept_as`). What was written down as text before stays as it was:
a queued or sent scrobble, a listen's card, the composer a file names.

**Who else is on an owned track is derived from its files**
(`credits.derive_featured`, since 2026-12-23, TAG-CREDITS-2, B-539; until
then the tag wrote no featured credit from 2026-12-02 on, when CANON-SYNC-1
put a file on its head's track at the scan). Each file names its own, a
track's featured credits are all its files':
1. where MusicBrainz credits the recording the file is bound to to the file's
   artist and others — the others, and a name of the tag's that exactly one
   artist of MusicBrainz's bears and that credit lacks ("The Eastside Boyz");
2. where that names nobody (no recording, a credit to the artist alone or to
   others without him) — the names the reading cuts from the tag after its
   first;
3. where that names nobody too — the names of the title's bracketed
   "(feat. X)" MusicBrainz knows.
A guest is the row bound to his MBID, but for one named after him and another
of the credit ("Jeff Golub With Brian Auger", bound to Brian Auger by a canon of
June 2026; `credits._resolve`, the album credits' too), and, since 2026-12-25,
for one that bears another artist's name where a row of his own name stands
("Marlowe", an artist and an alias of Marlow's, bound to Marlow by an album so
tagged); else the row of his name. Never the file's own artist, a composer (MusicBrainz's names before its
";"), a special-purpose artist, "His Orchestra" and "Orchestra", nor the last
name of a tag cut at ID3v1's 30 characters that MusicBrainz does not know. No
MBID is written: one would make the canon derive a guest's whole discography.
`track_artists.source` marks the derive's rows ('mb' where MusicBrainz's
credit names the guest, a file's recording's or a slot's of the track, 'tag'
where a file alone does; delta 136), and no
other row carries one: the derive takes over a row it also names and lets its
own go once no file names them — to the mint (source NULL) where a slot of
the track names the guest, else off, with the artist nothing names any more.
The mint and a slot's credit write and take off the rows with no source alone.
A track's first artist is no guest of its, whoever wrote him one (since
2026-12-25): the derive takes such a row off (a file moved to an artist its
old track held as a guest left him both), no merge of tracks or of artists
brings one, and the mint writes none. It runs at the end of every settle, over
each track of the settled copies and each a file left (the canon's pass
settles the copies the positional tier bound too), and at each removal of
files (`credits.derive_left`); a track that fails waits alone in
`credits_due`, as the composers' batch does. On a node fed by slices the slice
nominates and MusicBrainz decides: a recording with no answer is asked for,
unless the slice credits it to one artist (it nominates no guest), and a
guest's name counts as MusicBrainz's answer for its artist bears it out; the
track keeps its rows until the answer's arrival wakes the artist. A slice's
arrival wakes the artists whose titles name the name as it does those whose
tags do. **A guest only a file names never leaves the node**: the share and
the seed leave out a 'tag' row and an artist only such a row names, an album
is no guest's of a tag in the share's by-artist scope, and a file-less track
takes no such guest from another's credit.
`featured_credits_v1` (2026-12-23) derived every owned track once and took
off the older rows nothing bears out (`credits.drop_unnamed_featured`).

**Of the rows of no file's, the settle takes off a featured credit where
today's reading contradicts it on MusicBrainz's evidence** (since 2026-12-21,
CANON-WITH-3 and CANON-WITH-4, `occurrence.settle_featured`): a renamed or
merged track brings the old track's rows along, and those named the old key —
the rehearsal on the master's data left "Michael & Levan ; Levan [featured]",
0.3.14's cut. Each tag artist of the track's files is cut as the reading cuts
it before its "&" and commas (`_ArtistReading.segments`, each segment then at its separators); a row the
tag spells as a span (a piece or a run of pieces, compared by the identity
fold and the joining word's spellings) is contradicted where that span
overlaps, without containing it, a part of today's cut MB registers whole —
the segment whole, else a run `compound_parts` takes (`registered_whole`'s
one batch; on a node fed by slices as MB's answers bear it out): inside it
("Levan" of "Michael & Levan & Stiven Rivic", "Years" of "Elton John, Years
& Years", "The Hurricanes" of "Johnny And The Hurricanes", "Like Mike" of
"Dimitri Vegas & Like Mike, Diplo & Fatboy Slim feat. …") or across its edge
("Eli, Sean Doron" of "Jos & Eli, Sean Doron & Jenia"), where MB does not
register the straddling span whole too (two MB names that disagree on the
cut are no evidence against either). A row goes where
every span the track's tags spell it as is contradicted so and MB's credit
of no slot on the track names it (the mint's key,
`discography.held_slot_keys`). Every other row stays: one a reading leaves
undecided ("Archie Belov" of "John Noir & Archie Belov": MB knows no John
Noir), a part read on its own
("Diplo"), a row no tag spells ("Wisdome" on Earth, Wind & Fire's "Let's
Groove"). Until CANON-WITH-4 a row went for no reading naming it: of the 45
the third rehearsal's step took off, nothing contradicts 25, right credits
among them ("Munich Machine" on 8 tracks of "Fenati At Piano With Munich
Machine, The", "Diplo", "Terry Hall"). A
track a contradicting part's answer waits for (a node fed by slices), or a
slot of which the node holds no key for, keeps its rows until a later move
or re-read reaches it.
It runs on the tracks a settle's moves left or reached, and on every track
of the copies a re-read or `compound_case_v1` settles.
The folds that read other copies (the B-134 twins, the featuring-credit
fold) are retired: two copies whose tags say one title are one track;
whose tags tell them apart, two.

### A copy of an album holds the album's MusicBrainz slots

`album_tracks` is MusicBrainz's tracklists and nothing else (since
2026-12-08, CARRY-BY-ID-1, delta 093): a phantom's, a seed pick's, an owned
album's where the mint wrote it before or beside the copy. An owned album's
tracks are its files' (album_variants → files): its page and queue read the
files, never a slot, and a copy's tags write no row. From 2026-09-03 to then
the signing pass wrote a copy's tags into the table (`source = 'tag'`, the
materialiser), so that the carry, which asked a sealed slot of every track it
pushed, would push an owned track's analysis; COPY-SLOTS-1 spent six review
rounds placing those rows. The carry asks no slot since: an analysis
travels by its track's own id, named by its recording (a MusicBrainz slot's,
or the track's sealed binding), and its records bind the chromaprint, which
is tamper-evidence and the public statement of the audio analysed — never a
match against the receiver's audio (P2P_NETWORK.md § Carry,
P2P-SYNC-INTEGRITY.md). Delta 093 deleted the rows on every album with a
copy, the `source` column and its type, and the album layer's seals.

Since 2026-12-07 (COPY-SLOTS-1, B-299) an owned copy of an album whose
tracklist MusicBrainz wrote holds those slots on its own tracks:

- **The settle ends with `occurrence.slots_onto_copies`**, after
  `slots_off_owned`: a slot whose recording a file of the album's copies is
  bound to (`_SAME_RECORDING_NOT`: merged recordings are one) moves onto that
  file's track by `discography.move_slots` — the slot's track merged in
  where the slot alone held it (its listens, analysis and spent demo play
  go along), else the slot re-pointed. The file's track is the reading's
  (`file_identity`); the slot takes its title, a store's suffix included.
  Two file tracks of one recording leave the slot where it is, counted
  (`ambiguous`), and so does a recording the tracklist holds at two places
  (two positions are two tracks; a merged MBID is the same recording). Within
  the album only; nothing reads a title. A slot another node gave (the
  seed's, a peer's) that this node moves keeps `imported`: its place and
  recording are its author's, its track the file's (since 2026-12-08). The file's track keeps its primaries: a
  co-credit is the file's. A file no slot's recording binds keeps its track
  and has no slot (a bonus, a take MusicBrainz lacks): nothing places it.
- **The cascade's apply writes only its own group** (`apply_artist`,
  `_APPLY_OWNS_GROUP`): an album's `musicbrainz_id` with
  `mb_match_confidence` `overlap_verified`, or none at all, and only where
  the plan verifies another — never NULL over a group (round 3: a plan that
  finds none is a copy that matched nothing, no evidence against the group;
  what speaks against one, the cards' deal at the end of the same pass takes
  back since 2026-12-26: "A record's name takes four songs of five").
  The mint's (no confidence: the album holds its tracklist) stays too, but
  for the wrong one of two records of one title (since 2026-12-25,
  CANON-MEND-3): the shelf gives an artist's two self-titled albums one row,
  and where he rips the other, the copy's recordings (it needs one at least)
  stand neither on that row's places nor on any release of its group: the
  plan's group replaces it
  and the places are that group's (`_ANOTHER_RECORDS_GROUP_SQL`, `_unmint`:
  the group and its places in one transaction, and nothing carried from the
  old places' tracks, or their listens would be the new
  tracks'). A best-of that shares some of them stays, and so does a seed
  pick. The positional
  tier's, the person's and one another node gave
  (`identity.AUTHORED_ELSEWHERE`: `imported` with a group, B-267 (b) —
  until 2026-12-08 the author's seal on the row, which only a grouped album
  carried) stay; a group kept against the plan's other
  or none is counted (`held_groups_kept`). The AI canon's album tier's
  (`'ai'`, since 2026-12-14, AI-CANON-ALBUM) is a judgment the plan's own
  outranks: a plan that verifies a group — that one included — makes it
  `overlap_verified`, and one that finds none leaves it (the residue's and
  the positional tier's sure verdicts replace it too); the resolve never
  reads it (`_HELD_GROUP_SQL`), nor does the track layer's stamp
  (`_TRACK_STAMP_SQL`) or a sibling edition's attach (`_cluster_rg`), and
  the editions step never names the album after it nor folds a twin by it
  (a title renamed after the group would corroborate it by name in the next
  resolve's `_RG_SQL`). The resolve reads the copy against
  the group the album holds (`_HELD_GROUP_SQL` → the re-pick's `_agroup`). A
  minted group an apply of before cleared comes back at the start of the
  canon pass (`regroup_minted_tracklists`): an owned album with no group and
  no confidence whose slots are one release's whole tracklist — each its
  track at its place, the release no other — under that release's one
  group, as the mint wrote it.
- **A card of no release goes with its songs** (since 2026-12-27,
  DISC-LEFT-1, B-727). A few albums hold slots and no release group: rows the
  materialiser wrote of a copy's tags, which delta 093 took for
  MusicBrainz's (the copy's row was younger than they, or a length differed),
  or a mint's whose group an apply of before cleared. Left by its files such
  a card was offered as a missing album with the owner's own songs on it
  ("Disc 10" of a box he has). When its last copy moves
  (`scanner.move_albums`) an album stays behind only as a record that stands
  without one (`scanner.ALBUM_STANDS`): a tracklist, and a release group,
  another node's word or a pick of the seed's — or a song of it no file here
  has and that somebody heard or analysed. Any other goes into the album its
  files go to, its slots dropped. Where the files come to another card by
  another copy (a removal, and the folder read again beside the discs of its
  box) nothing moves, so whatever changes which files an album holds folds
  what it leaves (`scanner.name_by_discs` → `canon.identity.fold_left_cards`),
  and the artist's reconcile does first of all: a card with no release group,
  no copy and every song of it in the files of other cards goes into the one
  with most of them, its sessions, rating, descriptions and refusals with it;
  its slots, credits, genres, year and cover, which say another record, do
  not. A card short of any of the three stays, and so do a pick and another
  node's; no file, track, analysis or listen is touched. `left_cards_v1` does
  it once for the cards a node had (HARDWARE-TIERS § 7, the owner's yes).
- **A seed pick's tracklist is MusicBrainz's as the master derives it**
  (since 2026-12-08, CARRY-BY-ID-1). The master writes it; a receiver takes
  it whole from the seed and never re-mints it — a re-mint would re-key the
  author's tracks and shed the seals of their analysis on every receiver
  whose derivation differs. The master's discography run writes it for
  each of the artist's picks, owned or not (`master_node.is_master()`: a
  receiver's run writes no pick), over the rows it wrote, and writes nothing where they already are its places —
  (disc, position, recording, length), never their tracks, which
  `slots_onto_copies` puts on a copy's (`discography._agrees`); a pick whose
  answer is still asked for keeps its rows until the answer wakes the run.
  A pick whose manifest entry names a MusicBrainz release (`release`, since
  2026-12-26, `seed_manifest`) takes that one, or, where it is not here as a
  fully timed release of the pick's group, keeps its rows with an error in
  the log and in the seed's report (`discography.named_edition`); it speaks
  of the pick alone, never of a copy. For any other pick with a copy here the release is a fully timed one first, then
  the one holding most of the copy's files' recordings, then the modal shape
  (`_pick_order`'s `covering`): the edition whose audio the node analysed.
  A file whose recording no release of the group holds is another recording
  and has no slot. The seed's import lands a
  pick's tracklist as the bundle states it (`seed_import._clear_pick_places`:
  the pick's other rows go, a track nothing holds any more with them). The
  rows a copy's tags had written on a pick went with delta 093, which made
  those picks' artists due for this run. The mint never renames a copy's
  file's track (`_carry_rekeyed_slots`). An owned album's page stays its
  files': a pick's tracklist adds nothing to it (B-312, the owner's word).
- **A share's owned album arrives with MusicBrainz's places or none**
  (CARRY-BY-ID-1): one that came with no group takes its group from this
  node (its mint, or its cascade once it holds a copy), then MusicBrainz's
  tracklist; the shared tracks' analysis stands on the slots that name their
  ids (a file's track id is its title and artist by MusicBrainz,
  `file_identity`, as the mint's is). A grouped one keeps its group and
  takes the tracklist alike.
- **A seed's or a share's slot takes the place of this node's track of its
  recording** (`seed_import._take_places`): where an incoming row finds its
  place held for another track of the same recording by an imported row or
  this node's own mint, on an album with no copy here, the author's row
  lands whole and the held track merges into the
  incoming one where nothing else holds it. A place another recording holds
  keeps its row, counted. A node that took seed v4 so converges on v5's
  tracks.
- **One release group, one row of this node's own per edition** (since
  2026-12-20, CANON-COLLAB-ROW-1, B-519, the owner's yes the same day;
  `discography.fold_group_rows`). An album's id is its title and an artist
  (`album_uuid`), and the group is what makes two rows one album: the mint
  keys a phantom by the artist whose discography it came from (a
  collaboration's other member's, as "Train Keeps a Rolling" was Brian
  Auger's), the scanner a copy by its tags' credit, and they met only where
  the two keys agreed. So the row that stands for a group
  (`discography.GROUP_ROW_ORDER`: one with a copy, then one another author
  gave, then the master's seed pick, then by id — the row a mint of the
  group joins) takes the group's other rows of this node's own with no copy,
  by the canon's album merge (`identity._update_album_uuid`: genres,
  descriptions, sessions, the owner's rating and year go along, the Cover
  Art Archive front only where no file of the album carries art; the
  confidence stays the keeper's unless it names none, the B-436 pair rule).
  The folded row's artist links go along onto a keeper with no copy, never
  onto an owned album: its artists are its files', MusicBrainz's credit is
  its `album_credits` (an artist's page lists an owned album by either), as
  the mint links no member to a group owned elsewhere. Its slots are dropped
  where the keeper holds a tracklist (B-267 (a)) — a slot of a recording one
  of the keeper's slots holds first merging its track, held by nothing else,
  into that slot's (a merged MBID is the same recording), with its listens,
  analysis and spent demo play, that track's own primary artist staying the
  one — else moved, onto the copy's tracks (`slots_onto_copies`); then their
  tracks nothing refers to go. No file's track changes: the state of a rip
  that landed on its phantom's id. An edition the owner holds stays a row of
  its own, a row another author gave and a seed pick (the seed's export
  finds it by its id) are never folded: the copy's card goes into such a row
  where it has the row's title and artist (the next rule), and where no copy
  holds the group and two authors' rows do, the group stays as it is; a row
  the AI canon grouped is none of the group's. It runs where a group meets an owned
  album: at the end of the editions step, over the groups its albums hold
  (on a node fed by slices as MusicBrainz confirms them), after the
  residue's binds, and in the seed's and a share's import
  (`seed_import.fold_phantom_mints`: the imported rows' groups that no copy
  holds, B-262); and once over every group at a start, `db_migrate`'s
  `group_rows_v1` (the pairs standing: an owned album beside its group's
  phantom of another key — on a node fed by slices left to the editions
  step, its artists due again —, and two phantoms of one group the phantom
  layer's restore of 2026-09-01 left). The editions step's re-key of a whole
  album is the same merge (`identity.recanonicalize_album_variants`: until
  then a fresh row, the source's tracklist, genres, descriptions and
  sessions' origin left behind). On a node fed by slices a collaboration its
  split recorded is confirmed by its members' bindings
  (`content._confirmed_group`: its row holds no MBID of its own, so until
  then its album kept the slice's group and never took MusicBrainz's title).
- **A card takes the id its artist makes** (since 2026-12-26, CANON-WHOLE-1;
  `occurrence.ids_of_a_tag`, `ids_follow_artists`). The scanner has the tag's
  credit alone and makes the id with it. A reading that puts the files under a
  name inside that credit ("Vesper Lane, Ingrid Moss & Harbour Choir" is
  Vesper Lane) or under MusicBrainz's own moved the album's artist and left
  the id, so the album of the right id — a seed pick, which no fold takes —
  stood beside the owned card as a record he lacks: four of 48 picks on a node
  with such files. No id is computed otherwise (`IDENTITY_RULE` stays): the
  card gets the one it should have had, as an artist's rename always gave it.
  The settle does it for the copies it settled, in its transaction, and the
  residue tier for the albums it binds: a card with MusicBrainz's group, under
  one artist who is somebody (no special-purpose one), whose id is not the one
  its title and he make; into the row of that id where it is of the same group
  (`_update_album_uuid`: copies, evenings, genres, descriptions, a rating
  where the row has none, else the row's own stays and the log says both),
  else as that id. An owned album's artists are its files'
  (`_artists_of_files`): MusicBrainz's others, met on the phantom it goes into
  or came to by its own id, go to `album_credits` — the deal took the first of
  them by id for the album's artist —, but on a pick or another node's row,
  whose artists are the author's. A row of another group, or of none, keeps
  the id and the card its own. A card with no group stays, for its next copy
  is found by the tag's id, unless the copies of that tag have gone to the
  other row already: it follows. Untouched: loose tracks, an album of several
  first artists, a row another node gave, a pick. The artists of the files are
  due once more, so that the deal of names sees the joined card; and so are
  those of a card the settle's reading of the credit puts under another artist
  (since 2026-12-27), whose cards were dealt without it. What names an
  album by an id it no longer has reads it from the file: the queue's archive
  (`playback.sessions`) and an old backup's evenings
  (`life_merge._ALBUM_FOR`). `db_migrate`'s `album_ids_v1` wakes the artists
  of the cards that stood so, under a second artist no file credits too. A card under another member of the collaboration
  than the pick's artist, and one of another title, stay beside it.
- **A merge carries the demo channel's ledger**: `_update_track_uuid` keeps
  the earlier `demo_plays` row of the two on the survivor; and an A/B
  sitting's passage (`hqp_ab_sittings`) and the gate's refusals
  (`sync_refusals`) move to it.

`db_migrate`'s `copy_slots_v1` only wakes the owned artists of the albums
with a copy that hold `mb` slots; their background canon pass does the
rest, at its seams.

### A composer is a credit, never an artist role

**A composer is a credit, never an artist role** (since 2026-11-18,
CREDITS-1): `track_credits` (`track_credit_role`, `composer` alone so far;
`source` `tag` | `mb` — what the file says is the floor, MusicBrainz's work
relations the authority). No reader of `track_artists` sees one, so no
engagement gate and no per-artist fan-out does. `artist_id` is `ON DELETE
RESTRICT`: every sweep and merge of artists names the table (the scanner's
prune, the HQPlayer forget, the phantom discard, the un-split GC, the artist
merges) or fails. What only cascades fails nothing, so a guard that does not
ask it loses it in silence: until 2026-12-23 the phantom discard asked four
tables and not `album_artists`, and on a node with the dump an owned
compilation lost its selector (OWNER-DATA-1 E3; `album_artists_back_v1` gives
him back once). Since then every delete of an artist, album or track is a sweep
under one of the shared guards or a named merge, and
`tests/test_delete_guards_db.py` reads the foreign keys: a new table is asked
by the guard or said to go with the row. A sweep that is no act of the owner's
asks for his word on the photo too (`ARTIST_PHOTO_NOT_HIS`). A merge of two
rows deletes one of them, so since 2026-12-25 (CANON-LOWS-1) the same test
asks of every column that names one of the three what a merge makes of it
(`FOLLOWS`), and holds what is said to go along to the merge's code: `track_id`
cascades, so `_update_track_uuid`, the one track merge, copies the credits
itself. The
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
McCartney`; since 2026-11-26, B-136). Since 2026-12-14 (COMPOSER-SORT-1,
B-130): a one-comma value whose turned name the node knows — an artist row
something holds besides a credit and the similar edges its own page
fetched (an owned album's MB credit among the holders), or a name another
file writes as its composer — is that artist on every node, before any
whole reading
(`Bach, Johann Sebastian` beside the album artist `Johann Sebastian Bach`);
`Sir` and `Dame` join their name as a suffix does (`Bax, Arnold, Sir`); a
first part a lower-case particle begins is one surname to the dump-less
shape (`de Falla, Manuel`; a capital `Van` begins a given name). The comma
tracks that would now read otherwise are derived again whenever MB rows
arrive or go. `track_credits.written` (delta 120) is the name a tag credit
was derived from, written by the derive alone (`credits._derive`): a derive
keeps a credit's artist while its file still writes a name of that
identity, whatever the canon renamed or merged the artist into since — raw
against raw, as a re-read keeps a file's links — so a canon merge of a
composer's spelling outlives the re-read. An artist merge
(`repoint_credits`) re-points the row with its name, or drops it where the
target already credits the track; a track merge (`_update_track_uuid`)
copies it; the backup carries it in its `pg_dump`; the life-data merge,
the share and the seed hold no credit. Rows derived before the delta got
theirs from `composer_commas_v3` where the track's credits were what a
derive writes (`credits.fill_written`); a credit the canon had moved to
another spelling keeps NULL and resolves by name.
Owned through a credit is owned (`sql_queries.ARTIST_OWNED`), never
engaged. Nothing of it travels.

### Album has no `artist_id`

**Album has no `artist_id`.** Artists derived via `track_artists` —
compilations, features and collaborations work without nullable FKs.

### An album's MusicBrainz credit is derived, never an identity

**`album_credits`** (since 2026-12-07, ALBUM-CREDITS-1, B-278; delta 092):
the credit of an OWNED album's release group, name by name — as credited,
its join, the MusicBrainz artist (which namesake), the local artist —
read by the album page's artist line, its "Artists on this album" row and,
since 2026-12-26, everything else that names the album: one piece of SQL,
`sql_queries.album_header` (name by name) and `album_artist` (one line),
says whom an album is by on its page, its editions' page, every tile, a
Listening-history card and its page's album headers (TILE-NAME-1, B-674:
tiles had named the artist on most tracks, so a compilation stood under
whoever had two of them). A track keeps its own artists everywhere.
While a load of the dump builds `uq_mb_release_group_gid` on its new
`mb_release_group`, an album not owned is by its own primary artist
(`album_artists`): the credit would cost a scan of the table an album.
It is no identity: nothing it does writes `track_artists`, a track's id or
a binding. A name resolves to the artist its MBID is bound to, else a
performer of the album whose name it is (the credited spelling or
MusicBrainz's), else the row holding MusicBrainz's name (`artists.name` is
unique, a rename keeps the id), else one minted by the identity rule (12 on
the master's copy); a special-purpose name (Various
Artists) has no artist. `artist_id` RESTRICTs as `track_credits`'s does:
every sweep carries it in `ARTIST_UNCREDITED`, a merge carries it
(`canon.identity.repoint_credits`).
An artist it names is OWNED (`sql_queries.ARTIST_OWNED`) and his page
lists the album — Composed holds it where he composed it — but he engages
nothing: no gate reads the table (`ARTIST_UNPERFORMED`: no slice promised,
his bio fetched when his page opens). Readers take the rows of the album's
CURRENT group (`release_group = albums.musicbrainz_id`). One writer,
`credits.AlbumCredits`, wakes on `sautium_album_credits` (row triggers on a
group set, changed or cleared and on a copy that comes, moves or goes),
sweeps at its listener's every connect — the backfill too, no marker — and
derives every owned album after a dump job (`sautium_mb_dump`); held while
HQPlayer plays here. A dump node reads the dump's credit; a node fed by
slices MusicBrainz's answer for the group through `mb_answers` (subject
`album_credit`, the album's key), never a slice's rows, and keeps an
album's rows untouched while it waits (a node that deleted its dump keeps
the dump's). A phantom album's credit is read live, nothing asked or
minted. A name's artist is resolved when its album is derived: a binding
or a performer that changes later moves it at the album's next event or
sweep, not before. The derive is one transaction a batch, an album's write
its own savepoint: one that fails (an artist merged away meanwhile) is
logged and taken again at once, then with the worker's next round. An album
the canon folds into another meanwhile (`_update_album_uuid`, which takes no
derives' lock) is not written and not waited for: the fold's commit says both
albums (since 2026-12-25; before, the derive waited for the fold and failed
on an album that was gone). Every
merge and sweep of artists takes the derives' lock before it writes (since
2026-12-09, NODE-FIXES-4, B-292: the canon's merge `recanonicalize_artist`,
the phantom discard, the CLI's name clean and un-split GC; the scanner's
prune and the HQPlayer forget already did): a derive naming the row it
removes commits before it reads, or comes after it — before, one between
the merge's re-point and its delete failed that delete on the RESTRICT key
and rolled the merge back (ALBUM-CREDITS-1 O1). An artist row only a
credit made goes when no credit names it, as the composer derive's does
(no MBID, refuted binding, similar edge or compound membership), under
the derives' lock (`lock_credits`), taken before the batch writes. A node that deleted its dump, or reads a dump
that lacks the group, keeps the credit it read until MusicBrainz's answer
for the group replaces it (rule 6's meaning: a slice's rows only nominate;
the design session, 2026-12-07). Its word to the pages
(`albums` on the Library stream) names the albums and the artists their
credits named (past 500, "all"): only a page among them reads again. Local: no seal, no sync,
not in the seed or the share.

### Whose the plain title is

An album's id is its title and its artist, so two records of one title, or two
editions of one, want one card. Since 2026-12-25 (CARD-NAME-1; B-307, B-652,
B-653) an artist's owned cards are dealt all together (`canon.card_names`), as
one function of his tags, his songs and MusicBrainz's rows: no card's present
name, id or age is read, but the name of one no release group vouches for,
which has no other source. Until then whoever came first had the title and the
other was called by what stood at that moment ("(Alt)" in one pass, "(Alt 1)"
in the next).

- **Is it the group's.** A copy whose songs are under half the group's, by
  recording, title or place and length, leaves the group it was joined to,
  unless its tag says which edition of it it is ("Tidewater (Bonus Tracks)"),
  and names no version the group has none of; a card a tier weighed by itself
  (`mb_match_confidence`) has its verdict. Neither holds where the tag is the
  title of another of the artist's groups that has more of the songs. It is
  one question with the one the canon asks before it gives a neighbour's group
  (`content._attach_to_group`), or a pass would bring back what a deal took out
  (`_Weights.leave`, `is_edition`; CARD-NAME-2, 2026-12-26). The discs of a set
  are asked as a whole. A group MusicBrainz knows neither the titles nor a
  length of says nothing. Since 2026-12-26 an edition the files call otherwise
  than MusicBrainz does leaves it with less than four of five of its songs there
  and no release that stands whole among them, whatever tier weighed it and
  whether or not it is alone there ("A record's name takes four songs of five"
  below, under the canon's tiers).
- **Which copies are one card.** Of a group: the discs of a set, by the folder
  rule's own reading; copies of the same tracks, of one tag, with eight tenths
  of their songs in common, or of the same lengths place by place; and
  different discs of one release of MusicBrainz's that share no take of a song,
  where half of its discs at least are here and none is a record of its own.
  A copy that leaves its group joins a card with none by one tag, or where the
  tags share the title and half of the songs are the same; two cards of one
  title and one tag, made under two spellings of the artist, are one.
- **The plain title** goes to the edition whose tag is the title and says
  nothing more, else to nobody; an album with one edition here has it, but
  after a record whose tag is that title. Where a seed pick or another node's
  listed record stands for the group, one edition always has it: the title's id
  would stand beside his editions as a record he lacks. A set is asked by what
  its discs' tags have in common, else by its first disc's tag.
- **The words of the others**: its release's title in MusicBrainz, its tag's,
  the disc's mark, the year; of a second record of one title MusicBrainz's
  comment on the group first (`mb_release_group.comment`,
  `mbws_release_groups.comment`, where NULL is an answer of before 0.3.23, which
  says nothing of it: the slice's stands), its kind (Single, EP) and its year.
  Words that are all the title's, the artist's name, a year alone or one letter
  are none, and words two editions share tell nothing apart. "(Alt)" is what is
  left when all are taken.

A row known elsewhere by its id (another author's, a seed pick's) keeps it and
its title: it is of the edition of that name, and the copies are what moves,
the last of them too (it is a listed record then). A card that keeps its name
to the letter keeps its id, whoever's credit it was made with, while no other
card needs it (the settle after gives it its artist's where that is free or its
own group's: "A card takes the id its artist makes" above); any other gets the
id of its name and its artist. An id that is
not to be moved makes its name not to be had. An artist is one transaction,
under the derives' lock: what leaves a group goes with the group's genres,
tracklist, cover address and year taken off, and the genres of the group it has
now come with it; the copies that move are set aside before any lands, for a
folder may hold copies of two albums that trade them; the listening sessions
follow the files they played, a rating, a description and the rest the card
with most of the songs; and the names are one answer
(`identity.rename_albums`). What stands as it should is not written. It runs as
the last of the editions step (`content.apply_editions`), and once over all at
a start, `db_migrate`'s `card_names_v1`, the owner's yes of 2026-12-25 on its
list. That step asks the canon of the artists an album of whose left its group,
and the residue's tier names what it binds, so that no album is called one
thing by one pass and another by the next. It takes back what the canon of
before 2026-12-26 named by a part of the songs too, and makes an artist with an
MBID nothing says is his due again, for his pass to drop it (CANON-FLOOR-1, and
since the same day CANON-FLOOR-2): both rules came before the step's first
release and have none of their own. On a node fed by slices
MusicBrainz's answers bear out each group, by one card of it, its name and the
releases a name or a set leans on, and an artist with an answer missing stays
as he is; the step there only wakes the artists of the albums the slices' rows
would change.

**The disc a file is on** (`media_files.disc`, `hqp_library_files.disc`, delta
146; `card_names.disc_numbers`): said of every file of a card or of none. Two
rips of one disc have one number, a whole rip of a set the one of the discs it
holds. The files' own numbers stand where they tell the discs apart; else the
medium of MusicBrainz's release, else the folder's number, else the tag's; and
what nothing tells apart is counted on. It is the file's and not its copy's,
for two discs in one folder are one copy of an album (`_merge_album_variants`),
each known by its files' tag. **A file that is gone gives an album whose files
are here no disc and no title** (2026-12-26, GONE-DISC-1): tags put right by a
tagger that renames the files too left the old names beside the new ones, and a
CD was "Disc 2", a set 1 and 3. A gone disc is the one whose files are in its
place where every song of it has one there at its number with its length, whose
row is no older than the walk that missed it, and their tags say no other
number (`card_names._in_their_place`); it is numbered with that one. A copy
whose title only gone files had is called by those it has
(`album_identity.tag_left`), in its row from their removal on. Where they
lay beside each other once, or a length is another, it is a disc that is away
(a drive unplugged, a folder moved), and the discs that are here keep their
numbers beside it until it is removed. The removal, and a Rescan once it has
marked what is gone, have the canon deal those albums at once
(`scanner._deal_again`), and ask before that whether a copy that lost files
stands whole at an edition by those it has. From the scan that missed it a
gone file has no say in what its folder is, a compilation or one album
(`LibraryScanner._missed`): its mark comes only at that scan's end. **It goes
where its copy goes** (`scanner._with_the_gone`, since 2026-12-27): an artist
or a title put right and the files renamed gave the folder a new copy, and the
old one, all of it gone, kept the evening, the rating and the "Not this one"
until the removal took them. A copy no file of the folder is of any more goes
to the album its songs are on, by the files it has here and by those in the
place of its gone ones (`card_names.in_its_place`, the discs' own test): half
of it at least, and three songs or an album of no more than twice as many; a
single's two by their titles too. A gone disc whose songs are nowhere in the
folder goes nowhere. Two copies that come to be one keep of each file whether
it is here (`canon.identity.keep_marks`): the mark of a copy that is away goes
to its files before they lie beside another's, and off the copy that has files
here. An album all of whose files are gone is as it was. An album's songs are in its order,
then the file's own disc number, then the track's, on the page, in the queue
and in a session kept (`sql_queries.song_order`): two folders of a set whose
tags both say disc 1 were listed and played 1, 1, 2, 2. A list has a row for a song **on
each disc it is on** (`sql_queries.song_place`): a file's track is its artist's
and its title's and does not hang on its card, so the songs of an album and of
its concert on one card are the same tracks, and by the track alone the
concert's were not listed. The page calls a disc by what its files' tag says
and the other discs' do not ("Disc 2 · Sunrise", `card_names.disc_names`).

**What the files call the album** (since 2026-12-27, ALBUM-WORD-1, B-666): the
tags are never written, so where a person would take their name for another
one than the card's the page says it, "In your files: …"
(`album_identity.files_name`, over the files the page lists: another copy
picked says its own). Not said for case, punctuation, accents, a misspelt
letter, a disc's mark, a format's word, the artist's own name, or more said
beside the same name; nor where one listed file is called as the card is, or
where they agree on no name (the disc headers say those). In a library of about
4,000 albums one in thirty has the line; by `release_match_key` one in six
would. Nothing is stored, and the canon does not read it.

**What goes by the card's name elsewhere.** A tile of several editions, and
their page, are called as their group (`release_groups._group_names`), none of
them need be. The
missing albums know an owned group by its own name too (`_derive_shelf`), and an
album is found by its files' tags as by its title, at half the weight
(`sql_queries.TypedAlbum`, over the files' stored `album_key`, its `compare_key`). A seed
pick's tracklist is the release with the most in common with the copy and not
the one that holds most of it (`discography._pick_order`): a disc of a box
beside the album on one card would give every node the box.

### What one tile is

An artist's page shows one tile for one record and holds its editions behind it
(`release_groups._records`, 2026-12-26, TILE-GROUP-1). The albums of one release
group of MusicBrainz's are one record. **A title makes no two albums one**: it
only asks (`_titles_meet`: one base title, or one is the other's with a marker
after it), and the songs of the files answer. Two albums of one primary artist
whose titles ask are one record where

- MusicBrainz has no group for one of them (or for either) and half of the
  songs of **each** are the other's, or their titles differ by a disc's number
  alone;
- it has two groups, and four fifths of the songs of each are the other's: a
  reissue, a remaster or a film of the concert it entered as a group of its own.

A song is the other's where both files are one recording of MusicBrainz's, or
one title where a file has none, and their lengths agree to two seconds.
Anything less is two tiles, for a record seen twice is found and one inside
another's tile is not. An album with no group goes to the record it is most like
and never makes two groups one.

The measure is MusicBrainz's own. Of two releases of one artist (848 owned ones
asked) whose titles ask and whose tracklists differ, 92 pairs of 100 that share
half of each are one group (19,082 pairs); 64 where four fifths of one alone are
the other's; 25 where less than a fifth of either is. Of its 18,325 pairs of
**two** groups whose titles ask, 485 share four fifths of each, and those looked
at are one record held twice; the rest are a record beside its remixes, its
single, a live album or another record of that name. Until
2026-12-26 the title alone joined them all: 18 tiles of the master's library
held two groups ("Orbital" of 1991 and "Orbital" of 1993), all 18 two records.

Whose an album is, is read from its own primary artists, never from the page it
is shown on: an artist's page also lists what others made with him, and two
performers' records of one work are no editions of one.

- **The id of a record is its primary edition's album id** (`group_id`), and the
  editions' page takes any edition's (`release_groups.record_of`, the shelf's
  own rule). An address from when a tile held more opens what is left: an album
  alone opens as the album.
- **The canon reads the titles alone** (`edition_clusters`,
  `release_group_cluster`): whose group an album may take. It weighs the songs
  itself, against MusicBrainz's releases, before it gives one. The pictures of a
  folder read them too (`folder_pictures._one_album_s`): one that may be a
  sleeve is no photo of the artist's.

### Our own similar artists are computed on the node

**`artist_kin`** (since 2026-12-09, ARTIST-KIN-1; delta 100;
`backend/artist_kin.py`): for a seed artist, the artists this node finds
close to it, computed here from what the node holds — no Last.fm row is read
to make it, and no constant of it was fitted on one (Last.fm's API terms,
4.3.5). The seeds are the owned artists (`sql_queries.ARTIST_OWNED_SET`, the
set form of `ARTIST_OWNED`) and the not-owned ones a person asked for by
opening their page (`artist_kin_seeds.asked`).

- **A ranked row** (`score`, `position`, `side`) is a neighbour on one of two
  sides. `library`: among the owned artists with three analysed tracks (a
  seed needs one; every analysed track of an owned artist counts, on a file
  or not — an artist owned through a guest spot is often known only by a
  stream once heard), by five signals — the votes of the tracks' nearest neighbours by CLAP mean
  (weight 0.7), MusicBrainz's release-group tags (1.0), release language
  (0.6), era (0.4), the zero-shot moods (0.3); each a z-score over the seed's
  candidates, the score their weighted mean over the signals the pair has;
  the first 50 with a score above zero. `outward`: for an owned seed, among
  the artists the node has a row for and does not own (for an asked seed,
  among all of them) that share a MusicBrainz genre with it — genres (0.7),
  era (0.7), language (0.2), a z-score within the 200 that share most; the
  first 20. An artist's era is the median first-release year of its studio
  albums, else of all its groups, else the year it began. A row that is no
  artist — bound to one of MusicBrainz's special-purpose MBIDs, or holding
  the id of one of their names (a compilation's "Various Artists") — is
  nobody's neighbour and nobody's link. `reason` is the
  signal of the largest weighted z that has something true to name ("similar
  in sound" only of a pair nearer in sound than the seed's average
  candidate; a pair with nothing to name keeps its strongest signal and an
  empty `detail`, and its tile no line), `detail` what its line names: genres MusicBrainz lists as genres, a language where
  both artists sing (`artists.is_vocalist`), the pair's decade where the two are
  within five years, a mood, the instruments both show on a third of their
  tracks (never theremin or accordion). The instruments are stored as a line
  and a re-rank whose weight is 0 (`INSTRUMENT_RERANK_BETA`).
- **A link row** (`score` NULL) is a stated fact of its own, never a term of
  a score (a track two artists are primarily by casts no sound vote between
  them): `recorded_with` (a MusicBrainz credit naming both, its joint uses
  at least five and more than its "/" and "vs." ones; two performers of one
  owned track; a compound credit's parts; an owned album's credit),
  `member` / `member_of` (MusicBrainz's answers where the node holds them:
  none on a dump node, whose dump load does not take artist relations),
  `plays_songs_by` / `songs_played_by` (a track's composer who performs
  himself), `played_together` (the owner's own completed listens, outside
  radio and mixes — the spans each was the live queue, `live_spans`, a
  session gone on with from Listening history having more than one (since
  2026-12-20, B-503) —, in sittings of at most sixty artists split where
  thirty minutes pass between a listen's end and the next's start, met in
  two of them and more often than their counts give). Its `position` is its place among the seed's links of that reason,
  the most attested first; fifty of a reason are kept.
- **The pass** (`artist_kin.ArtistKin`) is event-driven: the database's word
  (`sautium_sync_done`, `sautium_scan_done`, `sautium_files_removed`,
  `sautium_mb_dump`, and its listener's every connect), the accelerator
  falling idle (`device.on_idle`: an analysis run ended), the last
  algorithmic canon run letting go (`canon.on_algo_released`), the
  maintenance pass's rebuild over (`db_migrate.on_rebuild_over`), album credits
  derived again, MusicBrainz's genre list stored. A
  word is no round's reason by itself: the rows are four parts — the
  library lists, the outward lists, the links, the sittings
  (`played_together`) — and every seed holds a mark for each
  (`artist_kin_seeds.library_mark`, `outward_mark`, `links_mark`,
  `sittings_mark`; since 2026-12-12, KIN-IDLE-1, delta 112), the digest of
  that part's own inputs (`artist_kin.PARTS`, read in one statement) and
  the formula's constants (`artist_kin._formula`, `RULES` for a rule the
  constants do not show). A round computes, in each part, the seeds whose
  mark is not the current one — every seed when one of the part's inputs
  moved, since each part is a whole-pool function (a score is a z-score
  over the pool, the outward genre idf counts every artist with MusicBrainz
  rows, a sitting's expectation all of them); a seed new, asked or left by
  a cut round alone — the lists in chunks of 200, each written as a diff
  with its mark. The library's inputs are the owned artists' analysis,
  instruments, singers and MBIDs, the zero-shot labels, the genre
  vocabulary and MusicBrainz's rows of the owned artists (their credits,
  groups, releases, tags — the dump's version on a dump node, the rows' own
  counts on a node of slices, so a slice for an artist nobody owns moves no
  library list); the outward side's every MBID, the
  owned ones, the singers, the vocabulary and MusicBrainz's rows; the links'
  the owned files' artists, the composers, the album credits, the compound
  credits, the memberships, every MBID and MusicBrainz's rows; the
  sittings' the owner's listens (their times and artists), the radio and
  mix sessions and the rows that are nobody. So an MBID the phantom canon
  binds for an artist nobody owns computes the outward lists and the links,
  never a library list (before 2026-12-12 there were two digests, the
  lists' and the links', each moving with any input of either side, and a
  launcher's log showed all its 5 488 seeds computed after background
  cycles, B-419); a listen computes the sittings alone. An analysis of a track by
  an artist nobody owns (a stream's, a peer's) moves nothing, one of an
  owned artist's track is that artist's sound and computes the library
  lists, and whether an artist not owned sings — a line's matter — is left
  to the next round another input brings; MusicBrainz's genre vocabulary
  (`mb_genre`, asked after a load, in no dump's version) is an input. The
  worker's log names the parts computed and the inputs that moved since
  its last whole round; a round that computes nothing says so at debug. The rows are read in one
  snapshot and the arithmetic done after its end. A round does not start
  while a heavy pass holds the accelerator, an algorithmic canon run binds
  and merges, or the database maintenance pass's rebuild is due or under way
  (`_settled`; the last since 2026-12-11, MAINT-ORDER-1, B-405: the round's
  snapshot is the start's longest, and held the pass's `REINDEX …
  CONCURRENTLY` past its lock timeout on 0.3.9's first start): the end of
  each is its event. It does not wait
  out the background loop's drain, whose other steps write nothing the
  lists read. A round with nothing due is the inputs' digests, about
  a second. Every write of rows takes the derives' lock (`credits.CREDITS_LOCK_KEY`)
  after its reads, so no artist is merged or deleted under it and the CLI's
  round (`cli.py artist-kin`) and a page's ask write in turn. It waits while
  HQPlayer plays here and in the quiet hours, before a round, between
  chunks and between the blocks of its vote graph; on a CPU node it runs in the background's share; a node's stop
  does not wait for a round under way (each write is a transaction of its
  own). Measured 2026-12-09 on a copy of the master's database (39.7 k
  analysed tracks of 3.5 k owned artists; 34 k artists with MusicBrainz
  rows; the dump) in a container held to four CPUs and 4 GB, the
  round on two of them at nice 19: 63 s for all 5 710 seeds (the snapshot
  open for 19 of them), about 350 MB of its own memory
  at the peak (the track means, held once, are 2 KB a track).
- **A merge or a delete** takes the rows with the artist (`ON DELETE
  CASCADE` on both columns), and the next round — the merge's own word wakes
  it — computes the artists its tracks went to.
- **Readers**: one fragment, `artist_kin.KIN_SQL`, behind radio's kin arm
  (`track_similarity`) and Discovery's `seed_kin`: the seed, its first 20
  ranked neighbours of each side and its first 20 links of each reason
  (`KIN_ARM_NEIGHBOURS`: the width Last.fm's list had);
  Last.fm's `similar_artists` rows only for a seed with no ranked row of
  ours (`LASTFM_FILLS`, set in advance). The artist page shows ours the same
  way (`routers/artists._KIN_TILES_SQL`): the owned first — the links to
  them, then the neighbours — then those not in the library the same way,
  each with its line; Last.fm's list only on
  a page ours has no ranked row for. A not-owned artist's list is computed
  when its page is first opened (`artist_kin.ask_page`: the ask is the
  seed's committed fact, the list a thread's, one at a time — 6–10 s and
  ~90 MB on the master's size, nothing loaded for a bare name — and its end
  is said on the artists' stream;
  one that fails is the rounds' to compute, never asked for again by the
  page). A name several owned namesakes share has a profile mixed of them:
  its pages show none of ours. The assistant
  reads the table (`db_init.ASSISTANT_READS`), not the seeds' ledger.
- **What still reads `similar_artists`**: phantom growth
  (`backfill_similar`), the discovery graph's tiers and the MusicBrainz
  slice asks — the next step's.

Derived and local: no seal, no sync, no carry, not in the seed or the share;
in the node's backup as any table of the dump is.

### Genre is album-grain

**Genre is album-grain** (`album_genres`, since 2026-06-17): the filetag
counts derive from the files' own genre tags (`media_files.raw_genre`,
since 2026-11-17), the `mb` rows from MusicBrainz.

### `ON UPDATE CASCADE` on all track/album UUID FKs

**`ON UPDATE CASCADE` on all track/album UUID FKs.** Artist normalization
rewrites UUIDs when cleaning names — cascade makes rewrites safe.

### PostgreSQL ENUM over VARCHAR+CHECK

**PostgreSQL ENUM over VARCHAR+CHECK** for constrained string columns
(e.g. `artist_gender`, `artist_vocalist`). Type-level enforcement,
smaller on-disk footprint, self-documenting schema.

### A FILE and the MUSIC: `media_files.id` and `tracks.id`

**`media_files.id` (SERIAL) identifies a FILE; `tracks.id` (UUID) identifies
the MUSIC.** An owned file is reached by its media_file id, but everything
above the file speaks the UUID — the canonical queue (`QueueItem.track_id`),
play tracking, and the whole AI surface (search tools return it, play/queue
tools take it, `[SAUTIUM_BLOCKS]` carries it). That is what makes not-owned
("phantom") music playable through the same tools: it has a track UUID and no
file, so the player streams it. Never make an AI-facing or queue-facing API
take a media_file id — that is the mistake that left the assistant unable to
play anything the user did not own (fixed 2026-08-25).

### CUE images

**CUE images = N virtual `media_files` rows on one `file_path`**, bounded
by `cue_start_seconds`/`cue_end_seconds` (NULL for regular files, end NULL
= to EOF; `UNIQUE NULLS NOT DISTINCT (file_path, cue_start_seconds)`).
The cue governs the image (scanner reconciliation supersedes whole-image
rows + their analysis); a slice is always consumed as its own resource —
ffmpeg `-ss/-t` locally, a cached FLAC cut (`flac_slice_path_for_file`)
for HQPlayer/DLNA/browser. The chromaprint is per-slice. See
`PROGRESS.md` § CUE images.

A sheet's word is one of three (since 2026-12-23, SCAN-LEFT-1): it cuts an
image, it cuts nothing (`CueMap.empty`: it opens and names no track of it), or
it is not known (`unread`: it did not open). Not known is not absent: slices
the library holds stay as they are, and a new image waits — one the sheet is
named after, or the only one in the folder. A sheet that cuts nothing takes no
slice away by itself either; a Rescan's plan counts its image (`uncut`), and
at the owner's yes the sheets are read once more, the slices go and the folder
is scanned again, so the image comes back as one track. A sheet still being
written, or changed since the walk, is judged by no round, and a watcher's
round leaves slices alone whose sheet names fewer than are held: it may be its
half. A sheet gone from the disk is absent, and its image one track again.
Until then a sheet locked for one scan took the album's slices with their
analysis.

### What a scan left out

`library_left_out` (since 2026-12-23, SCAN-LEFT-1, migration 137;
`backend/left_out.py`) holds each file a walk met that no `media_files` row
holds, with the reason. The walk's word alone makes and unmakes it: a row goes
once a file of its path is in the library, once a walk of its folder no longer
meets it, and with its folder; a round cut short, a folder that does not
answer and one that could not be read take none away. No file still arriving
is said: one a writer is known to hold, or one that changed since the walk. A
round of the folder watcher says nothing by itself; its burst's end does
(`left_out.Landed`, at the step of `main._scan_loop` that starts the canon),
once nothing in the library is being written: an ordinary copy is one word.
Files that land with a pause between them are several, and a page's toast,
while it is open, counts from where it began. A person's scan and a node's
start wait for no file: each says at its own end, the open file alone left
out. What the rule costs (accepted 2026-12-23): a program that closes a file
between its parts, a resumed download, is known to nobody — its half is said,
and the row goes when the rest has come; a file a writer holds open for hours,
a torrent, keeps back the watcher's word for the whole library; macOS does not
say who writes, so only a change since the walk is seen there, and that was
not tested on a Mac. A `.fla` is a FLAC where it holds one and is on the list
as a format not read where it does not (`scanner.not_flac`, since 2026-12-24).
A path that is no Unicode is
kept with each such byte as `//xE9`. Since 2026-12-27 (SCAN-ORDER-1, B-589,
B-698, migration 148) a folder no scan went into is a row too, `folder` its
parent: closed to the node, gone when its turn came, failed with an error
(`why_not_listed`, by the system's own reason) — until a walk lists it — and a
link to a folder outside the library's, which no scan follows. A folder of the
library itself makes none: it has its state (`scanner.folder_refused`). Nor does a
folder a disk, a system or a NAS keeps for itself (`backend/system_folders.py`,
since 2026-12-27): `lost+found`, a bin, snapshots, an index, told by the whole
name. A scan does not go in, the watcher asks none for a change in it, the
picker's count and `./sautium --steps` pass it over. Until then music thrown
into the bin of a disk whose root is a music folder came back into the library;
its rows are not met any more, so they are in Away, for the owner to remove.
The table holds the owner's file names:
local only, not in his backup, and a support bundle carries its counts.

### What cannot be analysed as it is

Since 2026-12-26 (UNREAD-FILES-1, migration 147; `backend/not_analysed.py`) a
file of the library this node cannot analyse as it is says why, is in no queue
and in no count, and is listed in Library › Files not analysed. Until then a file
that was gone, or failed the same way each time, was tried at every run and
"could not be read" stood for ever.

**Gone**: `media_files.absent_since`, a file a walk did not find while its
copy has others here; a copy none of whose files was found keeps its own mark
(`album_variants.absent_since`), and its files carry none. Both are set by one
rule (`scanner._set_aside`: "Scan for new" and a Rescan alike), only of what
the walk looked at — a folder that does not answer, one refused, one the walk
could not read, a scan cancelled or cut at a number of files mark nothing —
and only of what is missing still when the disk is asked again, right before
the mark (`_looked_again`; the Removal's own look, `_DiskNow`): a tagger may
write a file anew while the walk goes on. The time is the walk's beginning
(since 2026-12-26), so a file the same walk added is no older than what it did
not find. Both go when a walk meets the file.
A file is here where neither is set: each reader asks for both in one term.
Its removal is the Away question's.

**Renamed**: a file under a new name in the same folder keeps its row
(`scanner._follow_renames`), so its listens, its sessions, a queue's slot and
its analysis stay its own. It is the same where the folder is the same,
neither is a slice, format, rate, depth, channels and length agree, title and
artist agree, and no second candidate stands on either side. A file retitled
as well is told by its disc and track number and its fingerprint, which must
be that of the row's analysis (`material.same_material`): a place alone is any
song's that is put there. With no analysis, no print or another one, the old
file is gone and the new one is new. A row the walk was the first to miss goes
before one that is away already. Cancel is asked between the prints; the names
it leaves undecided wait for the next scan.

**Cannot be read**: `media_files.unread` (`changed`, `short`, `no_decode`,
`no_address`), written by the pass that could not read it
(`audio_analysis.refuse`) with the reader's number (`unread_rev`). All but
`changed` are written only where the file failed the same way twice, and
nothing else was at fault in between (`audio_analysis.file_at_fault`: its stat
is the recorded one, it reads to its end, and the same tools read the shipped
probe now); a second try that succeeds is used, and a disk that stumbled, a
missing tool, a kill, a stop (ffmpeg's exit 255), a deadline, no memory or a
disk that is out leaves the file in the queue. A re-read of the file clears
the mark. A release that reads what an earlier one could not raises
`not_analysed.READER_REV`, and every file an older reader marked is asked
again, with no migration.

**Too short**: under one grid window, read off the duration; no mark.

None of these is a track's analysis source while the track has another file.
A mark set or cleared elects the source of that file's track alone, and moves
no `content_at`: no artist falls due to the canon for it.

A tag is read by its container's names, from one table (`scanner.TAG_NAMES`,
since 2026-12-24, SCAN-MORE-1): until then an APEv2 was asked for the Vorbis
names, and no APE or WavPack file had a track, a disc or a date, which the
format calls Track, Disc and Year (B-587). An MP3 or a TTA may hold an APEv2
beside its ID3: the ID3's word stands, and the APEv2 is opened only where the
ID3 lacks a title, an artist, an album or a track number, and then fills
whatever the ID3 leaves out. An ID3 with no `TIT2` is titled by its
`TXXX:TITLE`, in any case, since the same day.

A file's odd tag costs that tag, never the file (`scanner.fit_tags`, since
2026-12-23): a value its column does not hold is left out whole, as if the
file did not have it, and since 2026-12-24 (CANON-MEND-2) a track, a disc or a
total past 9,999, which is no number of an album's but a barcode or a date: a
file declaring two thousand million tracks had the canon list every one it
lacks. Nothing is cut — of a title, an artist or an album a cut
value would mint the identity of a name nobody wrote. A genre tag is split
into its genres first; an APEv2 item that is no UTF-8 text says nothing. So a
too-long artist leaves the album artist to name the track, a too-long album
the folder; a title, or an artist with nobody to stand in, over 500 characters
keeps the file out, and it is said with that reason.

### The zero-shot values are derived, not stored

**The zero-shot values are derived, not stored** (since 2026-11-10).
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

### A bundle's seal counts are derived

**Each embedding's seal state is a row the database keeps** (since
2026-12-11, ANALYSED-SET-1, migration 108): `embedding_seals` holds, per
bundle, how many segments it has, how many are unsigned, and how many are
sealed and stamped — a row from the bundle's first segment until its
embedding goes (at zero meanwhile, so no statement's delta ever lands on
a row taken from under it), and no foreign key of its own: a statement
trigger on `embeddings` takes the row after the segments' cascade, so an
embedding's delete never waits on a notary holding them in a second
order. One statement trigger per kind of write on
`embedding_segments` (insert, update, delete, truncate) moves the counts
by the statement's own deltas, so no writer carries code for it — the
analysis pass, an import, the notary, the seal guard's shed, a merge, a
cascade. The rules stay in Python and read the counts instead of the
segments: what a node holds (`sync_queries.HELD_EMBEDDING`, of the served
model alone since 2026-12-21, and through it the announce tail, the
holdings filter, the gap sets and the importers), what the carry offers (`_FIRST_HAND_SEALED`) and what the
notary owes (`sign_audio._pending_tracks`). The rows are keyed by the
bundle and never by its track, so a merge or a rename that re-points
`embeddings.track_id` leaves them as they are. Counts move only by
deltas, which commute, each applied to a row its statement holds; a count that would leave its
segments is refused, loudly, with the recount as the hint, and the table's
CHECK stands behind that. A write of segments with the triggers off
(`session_replication_role = replica`, `DISABLE TRIGGER` — a hand
backfill's speed-up) moves no count and no CHECK sees it: such work ends
with `SELECT embedding_seals_recount();` under READ COMMITTED, the one
recount (108's backfill is the same call).

### A record version per kind

**A record version per kind** (since 2026-11-10, `record_sig.py`): the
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
**The features' method is 3 since 2026-12-23** (KEY-TEMPO-2; 2 before it):
the key is read over the whole track, not its middle 30 s — a chromagram of a
finer transform weighted to the lower octaves, against the published profiles
of Albrecht and Shanahan —, and the tempo of the middle 30 s is read between
the grid's steps. On 373 held-out tracks of known key it is right on 271,
where method 2 was on 148; the tempo is within 1 % on 144 of 264, where it was
on 84. The amplitude values are as they were. A record of method 2 is valid,
served and taken as before, and no pass makes it anew by itself: what the
files here can give the owner may have read again whole, by the switch
"Read key and tempo again" (`reread.py`, HARDWARE-TIERS § 7); a stream's
record of method 2 has no file to read and stays. An imported one gives way to
a peer's 3 by the rule above, when a walk asks about its track (P2P_NETWORK),
and since 2026-12-24 (REREAD-ALL-1) to the re-read, where the file here is of
its material: a track holds one features record, so the received one is
written over by this node's own, under the file's own source row and unsigned
until the notary signs it, as wherever a first-hand analysis comes after an
import. Where the file here is lossy only a record its author calls lossy is
read anew: the rank puts every imported row last
(`provenance.MATERIAL_RANK_SQL`), so a poorer copy's record would stand over a
better one's for good. A file whose print turns out to be another recording's
gets its own record too, and its received embeddings and instruments are the
passes' work from then on, by `pending_sql`. An owner whose files are on
another of his nodes carries the readings by hand (`python -m readings give`
there, `take … --from <its id>` here): the key and the tempo go into this
node's own records of method 2 made from a file — by the very print and
length, else on the same track where the material rule holds the prints for
one — and the node signs them itself; the loudness stays its own. `give`
writes what its node read itself: a track whose 3 came to it from a peer is
not among them. No route leads there: it is the one place a node signs what
another heard, and only on the word of a person at it.
Two passes make them, one decode a track each (since 2026-11-11): the
**sonic pass** (segments + features — `embeddings.AudioEmbeddingGenerator.
sonic_pass`, every profile with the ML stack, lite included) and, after
every track's sonic pass, the **instrument pass**
(`audio_analysis.AudioAnalyzer.instrument_pass`) behind the owner's switch
`enrichment.instruments`; each registers before it computes and skips what
the material group holds at a rank no lower (`provenance.held_in_group`).
What a pass still has to make is one rule per kind, `provenance.pending_sql`
(since 2026-12-06, SUITE-FLAKES-1, B-281): the passes' queues, the guidance
trail and the Library's Embeddings, Features and Instruments rows read it —
analysed is not pending, so a record of another copy (a library moved whose
files did not relink, an imported record `enrichment.reanalyze_imported`
re-derives) counts as the pass's work, said under the rows by what the node
is (since 2026-12-19, B-488): where it analyses (`local_analysis`), the
tracks that will be analysed again on this machine; on Nano or with the AI
models off, the tracks whose analysis came from a different file, which only
other nodes can replace. What a pass can analyse at all is one fragment too,
`provenance.analysable_file_sql` (the analysis source, it and its copy here,
not marked as one this node cannot read, at least one grid window long): the
queues, the trail and the rows' denominator read it, so a file that gets no
analysis is neither pending nor counted ("What cannot be analysed as it is" above). Before it the rows counted any record: a moved library's
read 13 874 / 13 874 while the sonic pass worked on 884 tracks.

### A lyric vector is keyed by its text's hash, never its text

Since 2026-12-12 (LYRICS-VEC-1, delta 113, B-401) `lyrics_embeddings`
holds a chunk's BGE-M3 vector as `halfvec(1024)` (HNSW
`halfvec_cosine_ops`; on the master's copy of 26k vectors the index went
from 210 MB to 72 MB and a knn answered in 30 ms against a 133 ms exact
scan; half precision against float32 over 40 queries: top-50 overlap
0.9995, top-10 0.995, max |Δcos| 7·10⁻⁵), with `chunks` (the set's size,
at most 3), `text_source` and `text_sha256` (of the prepared text the
vector was made from), `text_rule`, `precision` (`lyrics_precision`; NULL
for a vector made before it was kept), `terms_version`, `imported`, and
the seal's columns, guarded by `seal_guard_lyrics_embeddings`. The chunk's
text is not kept (`chunk_text` dropped): a vector a peer sealed is searched
on a node that holds no text of it. `db_migrate`'s `lyrics_text_hashes_v1`
gave the vectors made before the hash was kept the hash of the text the
lyrics step chooses for their track. One set per track and model: an
imported set is replaced whole (P2P_NETWORK § Lyric vectors), the node's
own pass deletes the imported set of a track it encodes, and a canon merge
moves a set only onto a track that holds none. `terms_accepted` records the
versions of the network's terms the owner accepted — written by his Accept
in the Web UI since 2026-12-13 (TERMS-1), the text `desktop/p2p/TERMS.md`;
"Not now" is the setting `terms.not_now`, the version put off. The
assistant's login reads neither it nor `withheld_records`: the kinds of
record (`withheld_kind`: lyric vectors, segments, audio features,
instruments) the owner stopped serving for a track (`python -m withhold`,
P2P_NETWORK § Lyric vectors), one row per track and kind with his note and
its time, moved to the survivor by a canon merge; it deletes nothing.

### A binding names its matcher

**A binding names its matcher** (since 2026-11-19, CANON-CLASSICAL): the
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
(`trg_albums_group_wakes_track_layer`; not one whose only albums are loose
copies, whom the track layer takes since 2026-12-14 — B-451); `db_migrate`'s `canon_cost2_v1`
woke the owned canon; 4 since 2026-12-24, CANON-MEND-1: an album's group is
asked for by its files' own tag, a lone inexact hit is no proof of the artist
nor one remix of another, a special-purpose artist is nobody's candidate; it
woke nobody: an artist's bindings are restated, and sealed anew, at his next
pass; 5 since 2026-12-25, CANON-MEND-3: "Which take of a song" and "An
artist only near in name" below; it woke nobody either).
The gate refuses a binding without one or above this release's; an
imported binding of a newer matcher replaces an imported one of an older,
never this node's own — when a share or the seed brings it: the walk
pulls no binding, and the carry asks for none of a track that holds one,
nor of a recording another track binds here, of whatever matcher — a
binding is kept by its recording (`sync_queries._LACKS`,
`_BINDING_LACKED`: nothing asked only for the importer to keep out; until 2026-12-19 a
slot whose recording the owner's file binds under the file's title was
asked again every walk, B-487). A node's first start on that release deleted the imported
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
read again by the next scan that meets it, where that reader read less of it
(`scanner._READ_BY_OLDER`): since 2026-12-24, rev 4 (B-587), an APE, a WavPack
and a TTA file, and an MP3 with no track number, for what an APEv2 says; no
file of another format is opened again. A node whose mount sends no
events queues one at its start until a walk of the whole folder has read it
under that reader (`reread_due`; none where nothing of it is due). Since
2026-12-25 each folder's row says what it was read under
(`library_folders.tags_read_rev`, its pictures' `pictures_seen_rev`), so one
that is away stays due alone; before, one number stood for the whole library,
and a node with two folders walked it at every start (B-628). An album
that has no year, label or catalogue number takes them from its files read
again, and one that has keeps its own, whoever wrote it (`_fill_albums`). A
track whose files now name two or more identities is split. The **positional pass** (`canon/positional.py`, after
the cascade, on the copies it left without a group) binds a copy to the
one release group of its bound artists whose release's — or one medium's
of a release of several: a box's disc fits the box's group too — every
position fits the file's length (Digital Media 0.5 s, or [−0.5, 1.5) s where MB
keeps whole seconds; every other medium 2 s), `mb_match_confidence =
'positional'`; MusicBrainz's special-purpose artists are never its
candidates, nor any tier's (`canon.match.SPECIAL_PURPOSE_ARTISTS`; the
cascade, the name tier and the residue leave them out since 2026-12-24:
"Unknown Artist" is an alias of "[unknown]", and an untagged disc took a
stranger's tape for its recordings, its group and its title; a placeholder
name, `canon.match.names_nobody`, has no candidate at all, for MusicBrainz
has artists really called so); the album's copies are asked together (one group per album),
and since 2026-12-26 (CANON-FLOOR-2) the album whether the group may name it at
all ("A record's name takes four songs of five" below), for what lies beside
the copy that fits is on it too;
an album still arriving waits as in the cascade, and a copy it abstained
on is asked again only when what it was asked with changes
(`album_variants.positional_asked`). A group the AI canon gave (`'ai'`) is
no group to it: a sure fit replaces it, an abstention leaves it (since
2026-12-14, AI-CANON-ALBUM). A copy it bound, or one given its neighbour
edition's group, owes the pass its settle until it is made
(`positional_asked = 'owed'`, written with the group), and an album artist
it leaves with no album for the cascade is due again, the track layer's for
his other files (since 2026-12-24, CANON-MEND-1). It reads lengths, and an
album's instrumentals last as long as its songs: a copy that names itself
one takes no release that nowhere says so (since 2026-12-25, CANON-MEND-3).

**A canon pass goes in batches** (`content.canonicalize_pending`, since
2026-12-24, CANON-MEND-1). Its due artists are read once, those with an
album of their own first, and taken `CANON_BATCH` (200) at a time, each
batch whole before the next: the cascade, the editions, the merges and the
names, the bindings no longer confirmed, the settle of its copies. Then
comes the positional pass over every copy, once, and behind it an album
still without a group takes the one an edition beside it holds, never within
a batch: a copy's own lengths speak before a neighbour's title does. Its
artist's mark waits for that (`_editions_later`). Last come the track
layer's artists, in batches too, for its stamp reads the groups of the whole
pass. The mark (`artists.last_mb_sync`) is the last thing a batch writes,
and it says the time read before the batch read its artists' files, or the
start of the oldest transaction open then, whose files carry that time and
are not seen yet: what an import brings while the pass runs is due. An album
still arriving (`content.arriving_albums`: a total its files' tags say that is
not all here, "of N" being the disc's own count or, since 2026-12-27, one
through all the discs: 13 songs and 9 of "of 22") is left by a watcher's pass and
the trigger's, and taken as it stands by a whole pass a person's scan, the
start, a Rescan or a loaded dump runs: once, and again when that changed
(`_ask_the_arriving`, since 2026-12-26, SCAN-CANON-1; until then every such
pass took all their artists, 170 at each press of Scan on one library). The
pass keeps when it began, what MusicBrainz's rows were and how many files each
copy of those albums held (`user_settings`, `canon.arriving_asked`), and all
its marks say a moment before that. So the next one asks an artist of such an
album where he is marked later than that (a pass that leaves the album had
him), where a file of it is newer, where it holds fewer than it did or was
whole then, or all of them where MusicBrainz's rows are others. Files that
went leave nothing newer behind, and what removes them or moves them to
another album writes no artist's mark: it would wait, the files it took still
locked, for a pass that holds him, or be overtaken by one that had read them.
A batch
holds its artists at 'epoch', which is due to every reader, and marks only
those still there, so a wake (NULL) that comes meanwhile stays one. The
track layer holds its artists anew, for the group that woke one since is
what it reads; one with an album of his own keeps the first hold and its
time, for the cascade has not seen what came to him since, and so does
everyone on a node fed by slices, where a slice may be what woke him. A cut
costs the batch it fell in, and leaves due whom a later layer had yet to
see; the next pass goes on in the same order; until then the first pass over
a library remembered nothing before its last artist, and the mark was the
time of its end. What fails, an artist's plan or names, an album's editions
or a copy's settle, costs its artists alone another pass; where the
positional pass does, all that stands behind it is the next one's. A merge
of two artist rows (`identity.recanonicalize_artist`) marks nobody who names
a file. `tests/test_canon_pass_db.py` holds the pass to one outcome over
random libraries, wherever a batch ends and however a query is planned, and
a cut to a state the uncut library comes to by itself: not always the same
one, for albums of an artist whose titles come out alike — two editions of
one group, two groups of one name — trade their names, and the row they then
share, from pass to pass (B-307).

**An album's group is asked for by its files' own album tag**
(`album_variants.raw_title`, every owned copy's; since 2026-12-24,
CANON-MEND-1), never by `albums.title`, which the canon itself writes: an
album once filed under a live album's group and name was asked by that name
ever after. Of the releases that hold it both ways, first comes the one it
is, exactly its tracks at their lengths (2 s), unless one of its own name
holds every track and no length MusicBrainz has there says otherwise; then
those the content proves or that bear its name; then the likest name,
accents aside. A release of its own name that holds every owned track and
more than as many again keeps every other name out: four files of a
ten-track album fill less than half of it, and a shorter live album or EP of
the same songs is not what they are. But a release the copy holds whole is
not kept out where its lengths are no worse there than on that album, nor is
a single MusicBrainz has no lengths of: one tagged by its A side has its
songs on the album of that name too. An album kept from the other names is
the positional pass's and the residue's to weigh.

**A group whose name is not the album's stands on the lengths too** (since
2026-12-25, CANON-MEND-3; `_RG_BY_LENGTHS`, the same in `confirm._covers`). A
concert plays the studio album's songs under their plain titles, and until
then it took that album's group, its title and its recordings. A song more
than 10 s off its recording speaks against the group: under a name somewhat
alike (trigram 0.30: a transliteration, a pressing's own title) fewer than
half of the songs the group covers may be so far, unless two fifths of them,
three at the least, are within 2 s of a release's tracks and have the same
numbers there (`placed`): MusicBrainz has the lengths of a bonus disc wrong,
and the rest of the record says what it is. Lengths alone do not say it, for
two best-ofs share takes, nor the order alone, for two evenings of a tour
share that: of 3,043 pairs of an artist's records with names alike and half
their songs far apart, a third of the songs near lets 66 in, half of them in
order 831, both together at two fifths one. Under a name unlike the album's
fewer than a third may be far, and no more than half of them may be songs
MusicBrainz has no length of. A name that is the album's (`_bare`: edition, disc, year, a
series' prefix and the artist's name before either aside) needs no lengths: a
vinyl rip runs at its own speed. A regional retitle has the lengths and keeps
its group.

A pass that finds no group for an album takes none away (above), so what the
canon gave by titles alone before that day would have stayed:
`misnamed_albums_v1` (`canon/misnamed.py`, the owner's yes of 2026-12-25)
takes it back once at a start. A copy leaves its album where a release of the
group holds its songs by their titles, none does by the gate above (a bootleg
MusicBrainz files under the group is asked too) and the cascade has no other
group for it, all over this node's own MusicBrainz rows; it goes to the album its tag
names, with its listens and sessions, its artists are due again, and the log
has a line for each. Where it would come to a card that stands already, his or the
discography's, it stays as it is, and the log says so: a record of the same
name is another record. Which card that is the move itself says, made and taken
back: the one of its own title, and the one of the title the discs it is with
share (since 2026-12-25, CANON-ROADS-1; before, the name was worked out apart,
and a set in one folder, one with a copy of another title beside it, or one in
two albums of the group went to another record's card). A card the step itself gives up is free: the albums of
one wrong group go in one transaction, the group off first, so one best-of on
two cards by two spellings of its artist finds both its titles; of two under
different groups that would have one title the first has it
(`album_titles.leaving_in_turn`, for `trigram_letters_v1` and
`album_titles_v1` too). Asked is only a group of the cascade's own
(`overlap_verified`): none a person, the AI canon, another node, the
positional tier or a seed pick stands behind. An edition by its name stays,
and so does a copy whose tag has a disc's number, which would name the whole
album by one of its discs.

**Which take of a song** (`canon.versions`, since 2026-12-25, CANON-MEND-3).
A version one side names and the other nowhere says — live, a demo, an
acoustic reading, one without the voice, the voice alone — is another
recording, in every tier. Our side says it in the track's title or, surely of
every song under it, in the copy's album tag ("Live at …", "… Demos",
"(Unplugged)", which an acoustic or a live one is; never "Live Through This",
"Live and Let Die", "Demolition", "Demos & Rarities", a concerto spelt "Piano
Concert in A minor", nor the name of the band Live before its album's);
MusicBrainz in the recording's name and comment, the track's, and the names,
comments and types of the discs, releases and groups it stands on. Of a whole
catalogue (`_recs`) that word is read for the versions the files asked claim
alone: the artist's own files, in the residue and the AI canon's album tier
every file of the albums asked (`_load_recs`, since 2026-12-25,
RESIDUE-TIME-1). Where MusicBrainz calls three in four of a release's songs
one ("Harbour (live)" all down a concert) and the copy's tag is that release's
name or its group's,
the copy says it too (`_called`): the tag need not. A file within 2 s of the
recording is that take though MusicBrainz says nothing, except for an
instrumental, a karaoke or an a cappella, which last as long as the song. The
title pass, which proves who the artist is at any length, gives a file no
recording beyond the timed passes' 25 s: which take the file holds a title
does not say. So two concerts no word tells apart ("Paradiso, Amsterdam")
keep their names and get no group, but a song of theirs within 25 s of the
studio's still takes that recording. An album with no group takes its
neighbour edition's only where its title names no version that group has none
of. A title of marks alone is itself ("?" is never "*"; before, each of them
was the empty string, and one another's exact match).

**A copy that stands whole at an edition is of that edition**
(`canon.whole_copies`, since 2026-12-26, CANON-WHOLE-1). The matcher takes each
file alone, so an album whose songs the group holds in several takes was bound
to several pressings by whichever title read closest, and a song an edition
prints in other words to none. A copy of three files or more, each with its
place and its length, whose every file lies at its place of one edition of the
album's own group within two seconds, and that edition has no place more, takes
that edition's recordings. Shorter copies prove little (their lengths meet by
chance), and at three seconds and more the recording the matcher had is the
nearer one oftener than the edition's. Of several editions that fit: those of
the files' versions, of the disc's number, then those nearest in length (within
0.02 s a file of the nearest) where the nearest is the copy's to 0.1 s a file,
then in titles, then the one whose recordings the most releases of the group
carry (a "clean" edition is as long as the "explicit" one and prints the same;
asked song by song, 18 of the 28 copies that stand between such editions were a
mixture of two). Where none is exact, the nearest says nothing: "Purple Rain",
half a second a file off the album 466 releases carry, was a third off its
Dolby Atmos mix. The places that editions carried alike answer differently stay
the matcher's, and so do a song short, a song over, one length off, and a title
that names another song of the edition. A file that is gone and has another in its
place is none of the copy's. It reads files, groups and MusicBrainz's rows,
never a binding, so no pass undoes another's. The writers of bindings leave
those files to it (`content.apply_artist`, the track layer), the settle asks it
for the rest. The editions and the deal of names read recordings before both, so
whoever's files the settle or the track layer wrote is due once more: his disc
may be, song for song, a record of its own. A file's track, listens, lyrics and
analysis stay where they are; the binding of a recording no file carries any
more goes, its new one is sealed at the next signing, and a peer's copy of the
old one says of a recording what it said before. So `MATCHER_VERSION` stays 5:
which recording a file has moved, not whose a recording is, and a gate of an
older release takes the bindings as they are. The files that carry a recording
MBID of their own agree with it: 203 of 214 have the edition's, and in none of
the rest was the matcher's the tag's. `db_migrate`'s `whole_copies_v1` wakes the
artists of the copies it would change.

**An artist only near in name** (`canon.match.bearers`, `content._whom`,
`_borne_out`; since 2026-12-25, CANON-MEND-3). A name written with other
marks, spaces, case or accents is the name ("Dr Elm", "O.A.K. Unit"). The
dump's search also gives a misspelt one its artist ("Bonnie Tylor") and a
tribute act the band whose name it carries. What such a candidate's songs
prove by title is what a cover proves, so he needs the lengths: six in ten of
what was asked must match, and six in ten of the matched songs MusicBrainz
has a length of must be within 2 s of it. An act whose name says tribute,
karaoke or cover band has no near candidate at all, neither in the cascade
nor where its files' tag is read (`occurrence._choose`: an album under the
band's own title made it the band). An act that does not say so ("The Real
…") is still read as the band where its album has the title of one of the
band's and a song of it. Even borne out he is written at `name_fuzzy`, a tier
the cascade never renames an artist by, and his album takes a group, or his
loose files leave as one, only by songs that prove it so; the artist who
bears the name takes the MBID and the recordings back when his own files
come, from a row an earlier release wrote `overlap_verified` too. `phantom`,
`name_exact` and the rest are as they were.

**Of two tracks that carry one recording, one has its binding**
(`content._CLAIM_ORDER`, since 2026-12-25, CANON-MEND-3), and it is the same
one on two nodes with the same files, whatever came first: the track of an
artist the recording is credited to (by more than a near name), then the
one titled as the recording, then as a release prints it, the nearest in
length, the least id. The other's files keep the recording on their rows.

**Files that part keep their recordings** (`occurrence._move`, since
2026-12-27, CANON-LOWS-3). One song on two discs that were an album each is one
track with two recordings; when the discs become one album its files part into
the song's two places, and each takes the recording it carries along. Only what
nothing says goes, and the canon binds it anew: a recording that files at two
positions of the copy carry both, and a binding of the old track that no file
on it carries. Until then every binding of such a track went with the stamps of
all its files: 22 right ones, on 10 copies, when one library's cards were dealt.

**A pass drops only the bindings it weighed** (`_UNCONFIRMED_BINDINGS`). The
cascade weighs an artist's own albums, so since 2026-12-25 a binding whose
file sits on another's album, a compilation's or a guest's song, stays until
the track layer, which weighs every file of his, says otherwise.

**A record's name takes four songs of five** (since 2026-12-26,
CANON-FLOOR-1; `card_names._Weights.of_another_name`). The gates of the tiers
say which group is nearest an album, and none of them how much of the album it
is to hold: a best-of MusicBrainz does not have was called as the record with
half its songs. A group may name an album that its files call so — either title
goes on where the other ends, the artist's name and a shop's or a disc's mark
aside ("Ballads 1" and "Ballads 1 & 2", `called_so`) —, or one release of which
has four of every five of all the album's songs, by recording, title, or place
and length: the count the cards are dealt by (`_Weights.cover`). Or one release
of it stands whole in the album (`_Weights.stands_whole`, since the same day,
CANON-FLOOR-2): a record with bonus songs behind it, or beside a folder of
extras. Every song of the release is there, counted the same way, three of them
at the least; half of the album's songs are its; and four of every five of its
songs follow one another in one copy as on the release, whatever lies between
them, by the numbers of the files (the folders of a set are one copy; a file
with no number says no order). The order is asked because a larger best-of has
all the songs of a small one too: "Jump-The Very Best Of" of The Pointer Sisters
was called "The Very Best". The cascade, its lifts out of the loose tracks, the
positional tier (it says what fits one copy, and the album may have others), the
residue (it abstains with `weak_content`, and the AI canon's album tier may weigh
the album) and the group a neighbour's edition gives ask it before they give a
group, with the
recordings they are about to write; and the cards' deal asks it of the groups
the cards have, so that a pass over an artist takes a group back that is not
good enough any more, for what the tiers find is written over what is held and
finding nothing takes nothing away. The tiers ask the deal's other question
too where the deal would put the album on the row another node gave of that
group (a seed pick's): that row keeps no tier's verdict, so there it is the
songs that say whether they are the group's (`_Weights.leave`; since
2026-12-27, CANON-LOWS-3; until then such an album was bound, joined to the
row and taken off it again at every pass). The card is called by its tag then, what
came with the group goes with it ("Whose the plain title is"), the group is one
the artist lacks, and his next pass may find the album another. The songs keep
the recordings they are found to be, and no track's id hangs on it. Where the
evidence is thin the files' own words stand: a transliterated tag beside a
record of its name in other letters is read as another name, and has to have the
songs. Never asked is a group a person or the AI canon gave, or one of a row
known elsewhere by its id (a seed pick's, another node's); nor any on a node fed
by slices, which has some of a group's releases and is never told which it
lacks: there a group stands as its tiers gave it.

**An MBID nothing says is his** (`content.drop_silent_mbids`, since
2026-12-26, CANON-FLOOR-1 and -2). An artist's second MBID, a namesake's or another
line-up's that a name or an album of before gave him, listed its records as
those he lacks. It goes where another MBID of his is said and it is not: no
recording of a file he is on, as a guest too, no group of an album of his, and
no track he was heard on to the end, with a file here or none, is credited to
it. The credit of his albums that named it is emptied, and his shelf is derived
anew. An artist of two bands' records keeps both. Never one of the
`user` or `ai` tier, never one MusicBrainz's rows here do not have, and never on
a node fed by slices. It is asked behind the residue, the last of a canon run's
tiers, of the artists no pass is due for and none of whose albums is still
arriving: the positional tier and the residue look among the records of the
MBIDs an artist has, and a namesake's album whose lengths alone name it had lost
them its name when the MBID went first. Nor does an album give its artist an
MBID when it is left with neither a group nor a recording: nothing would bear it
out, and he had it given and taken at each pass. A listen of an imported history
that is not placed yet does not count. His name and his tracks' ids stay: an
artist a file names is named by the file and MusicBrainz, never by the MBIDs he
holds.

The **album residue** (`content.distill_album_residue`, since 2026-12-13,
CANON-BIND-2; the import's canon, the canon trigger and the dump's
post-load) takes an owned album still without a group (or with the AI
canon's, since 2026-12-14), under an artist
with an MBID, and binds it — `mb_match_confidence = 'overlap_verified'` —
only where the rule is sure (the owner's word: reliability over coverage;
an album left unbound is a later tier's, a wrong edition or performance is
no one's). A position is covered by a release when its track's length
(the recording's where the track has none) is within 2 s or 2 % of the
file, whichever is larger; a track with no length covers nothing, and
every owned position counts, whoever sings it. A position none of whose
primary artists is the album's is covered the same way by a track credited
to that position's artist, on a release where one of the artist's own
recordings fits — never a release reached through the others' songs alone
(since 2026-12-13, CANON-COVER-1: a soundtrack filed under one of its
artists binds as the soundtrack; on a node fed by slices one credited to
Various Artists waits for the dump). A track of another version than the
file names covers nothing (since 2026-12-25, `canon.versions`). A group named like the album binds first
(a compilation only when one release carries the album whole); without
one, a studio group one release of which covers 80 % of
the album and half its own tracks (under six positions, only with some of
the album's name) binds by content, unless a group of the album's own
title holds some of it. The pick binds only clearly ahead of every rival carrying
other recordings: no position the rival covers alone, and where both cover
one, its summed difference a second a position less and at most half the
rival's. A group of the same recordings is a duplicate, never a rival: of
those the tier itself would take, the one with more official releases
binds. An abstention keeps its reason, the group it would have taken and
its rival (`album_residue_asked`, local, private to the assistant; only
albums still without a group or with the AI canon's) and is asked again only
when its digest changes — the rule's version, `MB_DATA_MARK_SQL`, the
album's title, its artists' MBIDs, its files' titles and lengths, its
tracks' primary artists and their MBIDs —; a group already set is never
replaced but the AI canon's, which a sure pick replaces and an abstention
leaves (the AI's bind keeps the album's row: an unchanged album is not read
again). On a node fed by slices the
pick is re-made on MusicBrainz's answers by MBID (the artist's binding, the
release's group, type, status and size, the name on MusicBrainz's title,
every covered position on its tracklist, and one the node's rows covered
through another artist's credit credited there to that artist; the margin
on the node's rows with the answered lengths); a wait queues its
asks once, under subject `album_residue`, whose arrival wakes the
trigger's run for that album.

The **AI canon's album tier** (`canon.ai_album`, since 2026-12-14,
AI-CANON-ALBUM, B-428; part of the AI canon's run) weighs what the residue
abstained on with candidates in hand — `weak_content`, `titled_group`,
`comp_partial`, `near_tie`, `unconfirmed` — and only those: an album no
group fits (`no_fit`, `no_candidate`) is never asked, because nothing the
model could name would pass the guard, and neither is one its own files say
is still arriving (`content.arriving_albums`: a partial album fits the
single it is half of), whatever scan took it. The model is shown the album as its
files are (title, the folder below the library folder, each position's
title and length, another artist's name where none of the album's sings
it) and at most four candidate groups the residue's own SQL found
(`content.residue_tables`), each by the release that carries the most of
the album (year, country, format, catalogue number, size) with where each
position sits on it and the difference in length, plus up to two groups
named like the album that fit too little, shown apart without a GID. It
answers a candidate's GID or SKIP with `conf`. **The guard** is the rule's
content made again in the bind's transaction from the files and the
MusicBrainz rows as they are then: the pick must be one of those
candidate groups (half the album's positions within max(2 s, 2 %), another
artist's position only by its own credit) and a compilation must hold the
album as at least half of its own release; on a node fed by slices the
candidate is re-made on MusicBrainz's answers (`content.residue_answered`)
both when it is shown and at the bind. A run binds only `high`; a pick of
another level waits on the "Not sure" list with the names' (since
2026-12-19), where the owner's Apply is the same bind, his (the memo's row
kept, `approved_at`; Undo clears the group where it is still `'ai'`), and
his Not this one leaves the group out of the album's candidates
(`ai_album_refusals`), which asks the album again, and clears an AI bind
of that group. A bind
writes the group alone, `mb_match_confidence = 'ai'`, and **an AI album
binding is display-only: it shapes no id, gives no recording stamp,
carries no export and no carry anchor, and no derived data outlives it.**
The print never reads it (`occurrence._FILES_SQL`), nor the track layer's
stamp, the carry offer's anchor (`sync_queries.get_pushable_tracks`), the
Cover Art Archive fills (`caa.fill_held_album_covers`, a file's fallback,
`covers.standing`'s group), MusicBrainz's genres
(`canon.genres`) or the album credit (`credits._OWNED_BOUND_SQL`: it would
mint and own artists); the bind writes no copy's release (the evidence a
node fed by slices re-checks its artist's binding on,
`confirm.owned_content`) and no album artist's MBID. What it shows: the
discography shelf counts the group as owned (its phantom is not listed as
missing), the artist page folds another row of the group with it as an
edition, Home de-duplicates by it, Discovery links the group to the album,
and More → AI lists the decision. A deterministic tier's sure verdict
replaces it — the cascade's, the residue's, the positional tier's — and
nothing clears it; an identity merge keeps the other row's group over it
(`identity._update_album_uuid`, which takes a group and its confidence from
one row as a pair — the target's where it holds a group, unless the
group is the AI's and the other row holds one on other grounds, or both
hold the same group and only the other names its matcher (a copy re-ided
onto its mint keeps its label); else the other row's. Until 2026-12-14,
B-436, the two were coalesced apart, and a mint's group could end under
the other row's `'ai'`), and a row it grouped whose copy is gone is
never the group's phantom (`discography._upsert_phantom_album`, the
re-mint and the backfill). A
SKIP, a pick not applied and a refused one are kept in
`ai_album_abstentions` (local, private to the assistant) with a digest of
the text the model was shown and asked again only when it changes. On a
node fed by slices an album whose candidates' answers are not here waits
(subject `ai_album`, their arrival wakes its artists' run). The tier runs
when the residue abstains on an album anew (the import's canon and the
canon trigger wake it with those albums' artists) and in every AI canon
run. An `'ai'` group never leaves the node: the share export and the seed
write it as none (`seed_export.structural_sections`); on a row a share gave
with no group it is this node's own, never another author's
(`identity.AUTHORED_ELSEWHERE`). The AI's bind wakes nothing; another
tier's group replacing it (the same one too) wakes the track layer and the
album's credit as a group set does (`trg_albums_group_wakes_track_layer`,
`trg_albums_group_credits_due`: each fires when the group its reader reads
changes).

### A copy at the HQPlayer is a VARIANT, and "owned" means `owned_files`

**A copy at the HQPlayer is a VARIANT, and "owned" means `owned_files`.**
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
itself, streamed) and, since 2026-11-09, when its file's copy is away — or,
since 2026-12-26, the file by itself — while a copy of the track is here (it
moves to that copy). Since
2026-11-24 a slot's way in is also read again when the folder its file
lies in stops or starts answering (`scanner.gone_prefixes`, the process's
recorded observation — one look a folder of the library since
2026-11-26, LIBRARY-FOLDERS-1; its change is the queue's event,
`PlaybackManager.reach_changed` — the slot the output sounds is read when
the output leaves it), and a file that does not open here now — its
folder not answering, it or its copy away, or the file itself not found by the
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
(`play_stats.TRACK_LISTEN_LOCK_SQL`) — since 2026-12-05 (B-146). The demo
channel's ledger is written the same way (`play_stats.hold_track`) and asked
the same way, by the track the slot's uuid is now (`demo.consumed`, since
2026-12-25, B-643: a track renamed while it stood in the queue streamed in
full a second time). The save
is the one writer's of finished listens, which waits out such a rewrite
itself: the tick that ended the listen hands it over and returns, so no
output's thread — for DLNA the loop a person's Next or Stop waits on —
waits on the canon for a listen's write (`tracker._write_ended`, since
2026-12-06, B-275). It writes them one at a time in the order they ended:
a write that waits out a rewrite holds the later listens' rows, stats and
end-of-listen reports as long, and an import of the history stops short of
the first unwritten one. The listening sessions' writes ride the same line,
in the order they were handed over (since 2026-12-06, B-283): a play route's
rotation, under the queue lock, and the end of a queue's archive, on the
output's thread, read the queue where they are and hand the write over
(`sessions.rotate_session`, `close_active_session`, `tracker.hand_over`), so
neither a person's Play nor an output's thread waits on the canon for it.
The process knows the active session ahead of the database
(`sessions._current`; the database's own until it hands a write over): the
end of a queue archives the
session it saw only while that session is still the active one, and a queue
a Play's rotation archived first — the item the output last played no
longer its last — has none left to close. No other process
reads the active session; one that reads the cards (the backup's merge, a
CLI) sees a session's card once the writer lands it. A session's write that
is lost — the process stopped before the writer landed it, or a rewrite in
flight of a track it names that commits a rename or a merge (the
snapshot's foreign key) — is an `error` line naming the session: its card
missing, or after a rotation's the new queue left with no session of its
own and the session before it archived against that queue's slots by its
end or the next rotation — the same accepted loss as
a listen's write held past the stop, and never a refused Play; and
what else names a listen's track reads it as its row does, its file's
track else the map's (`play_stats.listen_track_sql`): the ListenBrainz
submission's MBIDs and the listening-session archive's slots (B-276). The stored
queue is moved through the map at the backend's start, which drops what
it read: the map lives one process's life. A slot that is a file is read by its `media_file_id`, never by
the track uuid its enqueue saw (the canon rewrites it). How an owned file reaches HQPlayer is read off its
address, never configured (`_stream_mode`, `hqp_library.is_here` as the link decided it):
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

### An owned artist is one rule in two forms

**An owned artist is one rule in two forms** (since 2026-12-10,
PHANTOM-STATS-1, B-348). An artist is owned when an owned file credits him in
any role or names him its composer, or when MusicBrainz credits him on the
current group of an owned album. Everyone else is a phantom.
`sql_queries.ARTIST_OWNED` asks this of one `artists` row, and
`ARTIST_OWNED_SET` gives the owned artists' ids, driven from `owned_files`.
`tests/test_artist_kin_db.py` holds the two forms to the same set.

**How the per-row form costs.** It stops at an owned artist's first owned
file, but it walks every track of a phantom (the MusicBrainz tracklists: ~8
on average on the master's data, ~57 for the phantoms Last.fm has a bio
of). The planner hashes it only where it expects many rows.

**What happened on the master (0.3.8).** The Streaming library's count of
phantoms with a Last.fm bio started from the bios. The planner expected
5 341 rows and met 39 078 phantoms, so it ran the predicate per row: 2.24 M
probes into `owned_files`, 3.5 s warm and 11.5 s cold. The count of all
phantoms beside it was hashed and took 0.6 s. Read as the set, both counts
take 0.3 s (measured on a copy, 2026-12-10).

**So.** A count of phantoms, or any pass that judges every artist, takes the
set, whose cost is the owned files' whatever the estimates. artist_kin's
round uses it too. The per-row form is for one artist.

**A page's row of many artists reads the performing arm from a set of its
own** (since 2026-12-11, ARTIST-PAGE-SPEED-1, B-410). The artist page's similar
tiles name up to ~90 neighbours, and for a neighbour not owned the per-row
arm, and the tile's cover and file beside it, walked every track he has: on a
composer's page, kin neighbours of ~8 000 tracks each, 5 M buffer hits and
2–5 s. The tiles now read their artists' owned performances once
(`track_artists` of those artists hashed against `owned_files`) and give that
arm as `sql_queries.artist_owned_given(...)`; the cover and the file are asked
only of an artist in it, since no file here names anyone else.

**One measured exception.** Discovery's artist sorts and corpus filters, and
the assistant's name match, keep the per-row form over their candidates.
Behind a broad gate those candidates can be most artists. On the master's
statistics the planner hashes the predicate there in every browse tried.
The set gained little on a filter browse (up to 15 %) and lost on a name
search (up to 2.3×). Their cost still rests on that estimate, which is an
open item of B-348.

**Reading the set.** Use `NOT EXISTS`, an anti-join. `NOT IN` reads no row
once the set holds a NULL. `album_credits.artist_id` is nullable and is
filtered in the set, and the anti-join stays exact without that filter.

### An artist's name in Latin letters is MusicBrainz's, read and never stored

**An artist whose name is in another script has its Latin form beside it**
(since 2026-12-25, LATIN-NAME-1, B-656), for who cannot read the script:
巫娜 (Wu Na). It is display alone: the name, the id, the tags and every order
are as they were. `sql_queries.ARTIST_LATIN` says it for a row of `artists`,
`sql_queries.mb_latin_name` for one of `mb_artist`; a page reads it with the
rows it reads anyway, and a name in Latin letters costs no read. It is a
fragment and not an SQL function, so the rule changes with the code and no
migration. The queue, Now Playing, the track rows, the album tiles and the
assistant's tools name the artist without it.

**Which form**, the first there is, and only in Latin letters:

1. MusicBrainz's primary English alias, but for a legal name (alias type 2),
   which is often not the one he plays under;
2. MusicBrainz's own name, where the card wears an alias of it
   (ガブリエル・フォーレ: Gabriel Fauré);
3. the sort name. A person's is turned round (Vysotsky, Vladimir: Vladimir
   Vysotsky), a group's stands where it has no comma. For a name in Han, kana
   or Hangul it is not turned and only loses its comma, except that a legal
   name of the very same words gives their order in English (Yumi Matsutoya).
   The apostrophe a soft or a hard sign leaves goes, one of the name's own
   stays.

**Where there is none.** The name on the card must be MusicBrainz's name for
that artist or an alias of it, so a joint credit bound to one of its people
and a garbled tag show nothing. An artist bound to several MBIDs has a form
where each of them gives the same one; an MBID this node has no row for gives
none. A node with no dump that searches another node's catalogue is given
none. It is never our own transliteration (`artists.name_latin` and
`artist_name_aliases` are the search's), and MusicBrainz's mistakes show as
they are.

### Autovacuum per table, and what a crash recovery takes from it

**The churned product tables vacuum at a share of their rows** (since
2026-12-11, DB-MAINT-1, delta 106): `track_artists`, `tracks` and
`album_tracks` at 1 % (analyze ½ %), `albums`, `album_genres`,
`media_files`, `embeddings` and `listening_history` at 5 % (2 %),
`embedding_segments` at 10 % (5 %), each insert-driven at its vacuum's
share. PostgreSQL's 20 % was 671 k–794 k dead rows on the master's three
multi-million tables, more than its churn between two hard power cuts, and a
crash recovery starts that count again: on the 0.3.8 copy 23–46 % of their
pages were all-visible, and one VACUUM made the reads that lean on the
visibility map 15–61 % faster (QUERY-AUDIT-1 § 6). The reasons per table
are in `106_db_maint.sql`.

**After a crash recovery the backend gives the counters back**
(`db_migrate.recover_maintenance`). It reads the recovery off PostgreSQL
itself: a clean shutdown writes the cumulative statistics out and the next
start reads them back, a crash recovery discards them and stamps every
shared counter as reset at that start — so
`pg_stat_archiver.stats_reset >= pg_postmaster_start_time()` is a server
that came back without them (`stats_lost`; a first start or a
`pg_stat_reset_shared()` reads the same, and is the same for autovacuum).
The pass runs at the backend's start and again whenever the database
answers after it went away — a server process the kernel killed, or
PostgreSQL's container killed past its stop timeout, is a crash recovery
the backend lives through — on the thread of a listener whose connection listens for nothing
and whose reconnect is the event (`start_maintenance`).
`tests/test_recover_maintenance.py` crashes the suite's own cluster to hold
both to that. The pass ANALYZEs every table with no analysis on record,
then, when the statistics were lost, VACUUMs (ANALYZE) each churned table
with no vacuum on record since, smallest first; each next table is asked
for again after the wait before it, so a backend restarted mid-pass goes on
with what is left and a clean restart finds nothing. It is background work
of the heavy class: before each item, where there is one, it waits while
HQPlayer plays here and through the quiet hours (the ANALYZE too: a crash
keeps the planner's statistics, `pg_statistic` being a catalog, and takes
only the counters), each statement its own transaction, `SKIP_LOCKED`, one
process at autovacuum's cost pace, a 30 s `lock_timeout`. One item's
failure is said and the pass goes on, naming what it left; the database
going away ends it, and the reconnect runs it again. The backend's stop
ends the pass's session in the server (since 2026-12-25, B-651: a cancel that
came between two statements was dropped, and the next one ran on after the
node), and one a killed backend left running there is ended at the next
start, before the deltas. It removes dead row versions only, no row anyone sees. The master's
whole-database VACUUM took 140 s on an x86 lab copy, 93 of them
`embedding_segments`' HNSW index: about 7–15 min on the Pi.

**A character(n) btree index built before PostgreSQL's 2026 minors**
claims a deduplication they rescinded for bpchar; amcheck flags it (eleven
on the master's 0.3.8 copy). The same pass rebuilds every btree index with a
`CHAR(n)` key and no INCLUDE columns — twelve on 2026-12-11, a few kB each —
with `REINDEX … CONCURRENTLY`, first of all and once under each server
version the node runs (marker `bpchar_btrees_<server_version_num>`, written
when every one was rebuilt): a node on a minor from before the rescission
builds them as it did, and its move to a later one needs them built again.
A failed rebuild's invalid copy (`…_ccnew`) is dropped in the same pass
(a transaction older than the lock timeout fails one after its build).
The rebuild is due from the backend's start and each reconnect until its
stage ends, however it ends — done, failed, nothing to rebuild, the pass or
its listener ended (`db_migrate.rebuild_due`) —, and our own similar
artists' rounds wait for it, its end their event (since 2026-12-11,
MAINT-ORDER-1, B-405): a round's snapshot, the start's longest, had failed
one rebuild at 0.3.9's first start. The analyses and vacuums after it wait
on no snapshot and hold no round. Another long snapshot — a backup's dump,
an import — can still fail one; it waits for the next start or reconnect.
The version's marker is written at the rebuild stage's end.
Their hex values have one image each, so no answer had been wrong.

---

## External services and their pace

### Rate-limit external APIs

**Rate-limit external APIs.** Last.fm: since 2026-12-10 (LASTFM-WORKER-1)
no node holds Last.fm's key or calls it. Every request goes to the network's
Worker (`worker/lastfm.js`, the Cloudflare Worker `sautium-lastfm`, its key
and secret its own secrets; `backend/lastfm.py` is its one client,
`lastfm.WORKER_URL`, which no setting overrides), the one licensee Last.fm's
rewritten terms see: at most 50 000 calls a month and an average of two a
second over any rolling five minutes (4.4). The Worker counts each call it
makes, exactly, in one Durable Object — 49 000 in any 32 days, in lanes
(since 2026-12-24, SERVICES-1: lookups 20 000, the history 12 000, scrobbles
13 500, the session exchange 2 500, now-playing 1 000 — split for the weeks
many people come, some 75 connecting a day), by the day since 2026-12-11 — a
call counts for 32 days at least and 33 at most, and no hour is kept, which
for the few nodes of a lane would be their listening hours — makes them a
pace apart (0.6 s), stops on Last.fm's 33, 26 or 10 or the owner's pause, and backs off on its 29; a
call still waiting for its turn when one of them comes is given back unasked,
uncounted and uncharged, and the answer to a call already on its way when a
29 came is that backoff's own — it neither ends nor doubles it. An answer
that is not the API's (a page, a block) is first read as one ask's own
(since 2026-12-23, SERVICES-1): that ask alone is held back, 30 s and twice
as long each time, a lookup answered as Last.fm's verdict of code 0, which
the node marks on that artist or tag as any error, a person's own ask as a
wait; a second, different ask that meets one before Last.fm answered any ask
well backs the whole desk off as a 29 does, and is itself held twice as long
as the desk, so that another ask is the first after the wait. The session exchange is bounded
by network as well (the same day): 5 a UTC day from one IPv4 address or IPv6
/48, counted at the turn in the desk's one transaction with the lane's token
— a lent one too — and given back with it, so no one network takes the
lane's day. One Last.fm itself failed (a 5xx, a page, its 29) is none of the
5, but 10 asks a day are the most, however they end (2026-12-24). Past it the answer is a 429 with `why: "network"` and `frees_at`,
the day's end, which `lastfm.WorkerBusy.day_ends` carries to the words of the
connect page; a node before it reads the 429 alone and waits an hour. The
desk keeps the count under an HMAC of the day and the address (its key
derived from the API secret), gone within hours of the day's end, and the
day's figures of how exchanges ended — connected, denied, network, busy, or
the refusal's name —, no key and no network in them, 400 days
(`connect_days`: the owner reads there whether people connect). Each node's key has a share of each lane: a water level over
the keys' counts — one per key and lane over its own 32 days from its first
call in them, never a day of it — between a floor and a ceiling, the keys
born in the last seven days sharing half of the lookups. Each answer carries
the word — spent, share and `renews_at`, when the key's 32 days end and its
count starts over (the next day for a key that has spent nothing), and for
a key at its share `moves_at`, the first instant before then that the
others' 32 days ending would raise its share past what it spent (none where
the floor or the ceiling holds it) — which the node keeps (`lastfm_shares`,
node-local) with the key whose certificate signed the request: after a
rotation the new key reads none of the old one's words and asks afresh
(`node_pubkey`, since 2026-12-11). At its share a lane asks nothing until
the earlier of the two, after a refusal nothing until the refusal's
`frees_at`, which is that earlier time for a spent share, and the refusal
says whose limit it was — this node's share or the network's lane
(`refused_own`, since 2026-12-11; `lastfm.budget_left`, `lastfm.held_back`,
`lastfm.BudgetSpent`); a share that falls below what the key already spent
is the same refusal. It costs a key at its share one refusal at each
boundary it asks at. Since 2026-12-11 (LASTFM-MBID-1, B-407) a node asks
an artist's name with its typographic marks folded to Last.fm's ASCII
(`lastfm.asked_name`: ’ ‐ “ ” … — the stored name and its identity keep
MusicBrainz's spelling), and once more by his one MBID only where the name's
page is found with no bio and MusicBrainz names him otherwise beyond case
and typography, that answer taken only as his MBID's page with a bio
(`LastFmService._info_by_mbid`); the artists asked under a typographic
spelling before were marked `reask` once (`lastfm_folded_ask_v1`), each of
their calls due again until Last.fm's word. The Worker keeps a
lookup's answer under exactly the name it asked Last.fm — composed and
trimmed, its case its own — so no spelling a node sends stands in for
another's; a kept answer carries the day it was fetched and the day it
expires (`fetched_at`, `expires_at`: UTC midnights since 2026-12-11 — a hit
costs nothing, so an instant would tell any node when one person asked),
and it lives to that very midnight: whole days from the start of its fetch
day, as many as its life allows (30 at most, a shorter `Cache-Control` or
`Expires` winning; under a day, nothing is kept), so a node asking an item
until its first miss learns the day it was fetched alone. The cache keeps
the day each item was last asked, never its moment. Since 2026-12-16
(LASTFM-WORKER-2, the owner's yes of 2026-12-15) it holds 50 MB (40 before;
key and answer, UTF-8 bytes): when it is full, what goes first is what the
fewest keys asked for each byte it holds, aged (GDSF, never the least
recently asked), and a newcomer enters only if it is asked more for its
bytes than what it would push out (TinyLFU) — popularity counted as keys
answered (from the cache, or once Last.fm has answered the call they made or
joined, before the admission reads it, so askers at once count as many;
never an ask refused at its admission or at its turn, never a key in its
first week), one vote a
key an item a UTC day (a Bloom doorkeeper in memory alone: a restart lets a
key vote once more that day), in a Count-Min sketch of fixed size (4 × 65 536
16-bit counters, hashed, no name in them, halved every 7 days, its changed
blocks written a minute after the first vote and at the sweep). An answer
whose votes outran its stored priority has that priority brought up to date
and is passed over: only a current one refuses a newcomer (the walk reads at
most 256 answers). Its figures — hits, misses, not-found, evictions,
refusals, expiries and the bytes held — are kept by UTC day, method and how
an item was asked (by MBID, name or tag), 400 days, and name no one
(`cache_days`). An artist is asked by name, canonised or not; by his MBID
only in B-407's second ask (the design session's call of 2026-12-16:
canonisation is no gate). Each lane fills a bucket at the pace its 32 days
allow — what is left of its number over the time to its count's renewal,
continuous, no jump at midnight: at today's totals a 33rd of its number a
day, 1 000 lookups — and holds a day of it, its tokens stored as a whole
number projected to the end of the UTC hour and held to a full bucket, with
that hour, never an instant (a full bucket stores the same number whatever
the minute of a take; a new instance reads back up to an hour's refill
short, never more);
a lane with no token takes one a full bucket would throw away, charged to
the lending lane's number (`lane_flows`), so no lane and not the network
ever pass their numbers. The turns go to a person's lookups first, then by
turns over the keys waiting, the key served going to the back; a background
lookup never takes the last quarter of the lookups' bucket. A node says a
lookup is a person's in the header `X-Sautium-Ask: person` — an opened
artist or genre page's asks alone (`lastfm.PAGE`; Now Playing and the
queue's next item are shown, not asked, and would spend the claims), sent by
`lastfm._send` — unsigned: it is the node's own claim, held per key past its
first week to 30 at once and 120 a day (a new instance starts every claim
empty, so a restart grants none) and served as background past that, never
refused; a node before it sends none and is served as background, and it
reads nothing back, so it works with the Worker before and after. The
claims bound each key, not a crowd: keys past their first week can take the
persons' reserve between them, each at its claims' pace and within its
share, and then share the persons' turns by turns (a limit, said). A second
asker of an item already on its way takes that answer only if Last.fm was
asked or on a stop or a spent cap, never the first asker's share refusal or
wait, and is answered as a hit is; a person's ask joining a background wait
lifts it to the persons' turns on its own claim, given back if no call comes
of it. A key that keeps asking an item it cannot be served (its share spent,
its first week) learns when another's ask first kept it — never whose. A hit
spends no share, no token and no claim. A key
at its share on a lane a full bucket could lend to is refused as its share's
(403 `share_spent`), not as the lane's. The desk's "come back later" (429,
its `retry_after`) says the whole minute of the clock to come back at — one
token's time at the lane's pace from the ask, or the end of a 29's backoff —
and up to 30 s more at random, at most an hour: never a bucket's level,
whose moves would date the others' asks (deep in the persons' reserve, a
background lookup so comes back sooner than a token: an ask more, no call);
the node holds only its lane that heard it (`lastfm._busy_until`). A
request is the node's birth certificate and an Ed25519 signature over its
path, its second, a nonce and its digest, good for a minute either side of
the Worker's clock, its signature kept a minute past that (since
2026-12-11), so a copy sent at the edge still meets it; the answer is Last.fm's data reshaped (no image; its licence
notices and urls kept), its verdict (`lastfm.LastFmError`), or the Worker's
refusal (`lastfm._ask_worker`). The node keeps a pace of its own in the
backend process — 0.6 s since 2026-12-09 (LASTFM-PACE-1; 0.34 s before); no
CLI command, `__main__` block, launcher or MCP server asks Last.fm
(`tests/test_lastfm_pace.py`), and never a sleep in a caller's loop — and
its lanes (`lastfm.Lane`): the pace gives its next slot to the lowest rank
waiting — a person looking (a page, Now Playing, the queue's next item) or
connecting their account, then the history's walk, then the background's
drain, which takes at most 70 % of the node's lookup share
(`BACKGROUND_SHARE`: the node's policy, which the Worker knows nothing of, so
`moves_at` never comes for it — at its 70 % the background waits for the
word's renewal or the next answer a person's ask brings; accepted
2026-12-11) — so a page waits at most one pace; the Worker's "come
back in N s" holds its own lane alone, out of the queue. `lastfm_calls`
(one row a month and lane) is the node's statistics of the calls the Worker
charged it, never a budget. An attempt whose connection never opened (no
name, no route, refused, a failed TLS handshake or proxy tunnel:
`lastfm._NotSent` over httpx's `ConnectError`, `ConnectTimeout`,
`ProxyError`) costs Last.fm nothing: when its retry finds the route still
down, the 'lastfm' cooldown is armed for its first window, 30 minutes, never
escalated (`api_cooldown.arm(escalate=False)`; a row no success has cleared
keeps its onset, so an outage is one notice, whose toast still up and rows
say the re-armed end — `notices.apply` amends a same-onset item's words);
the Worker's refusal of the node (stopped, stale, unborn, a bad signature,
a denied key) arms it escalating, and the reads wait it out — but a request
refused as out of its minute is signed again, once, by the Worker's time.
Every answer says that time (`now`, since 2026-12-11): the node signs by it
and keeps each time the Worker names on its own clock (`lastfm._skew`, to
the second; `lastfm._when`), so a clock ahead of the Worker's never asks
before the time a refusal named. The person's
listening reaches Last.fm through a durable outbox (`lastfm_outbox`,
`backend/lastfm_scrobbles.py`, since 2026-12-10): a listen is queued at the
scrobble rule's point by the one statement that reads the Scrobbling
switch, and sent while it is on (read again before each part a halving
sends, since 2026-12-11) — a full batch (50) at once, a partial one
after an event (the listening paused or stopped, the backend's start, a
connection, the switch turned on) at the lane's turn: the node's scrobble
share spread over the Worker's 32 days from the lane's last call
(`lastfm_scrobbles.pace`, 12.8 hours at the floor's 60). Held otherwise by
the road's word alone — a spent share's too, until it frees — never asked
again at once (a lost answer would reach Last.fm twice; a pass of its own
that failed arms the same backoff and looks again at its end, since
2026-12-11), it is dropped only
by Last.fm's word on that play (a batch halved down to it, a level at a time
and the oldest part first, within 2·⌈log₂ n⌉ + 1 calls, and only once
another part of it was carried: an error on every part may be the
request's, and the outbox waits out the backoff) or once it is two weeks
old (Last.fm takes no older scrobble): the one loss a held outbox can come
to. What a batch's calls leave unresolved is set aside
(`lastfm_outbox.next_try`, since 2026-12-11) for two of the lane's turns, or
as long again as it has waited, so it never holds up the plays behind it; a
batch with six or more refused plays spread over it may never resolve, and
its good plays can age out with it — keeping the halving's depth with the
plays is the next step if Last.fm's error 6 on a play is ever seen. The now-playing
is the person's choice (`lastfm.now_playing`, off until turned on), sent
once and never queued. The history import reads the newest 5 000 listens
(the Worker's `bound`) and says how many it left on Last.fm
(`lastfm_import.older_left`). One whole read is 26 calls, so the history's
lane holds the first reads of some 14 people a day; at 1 000 listens, 6
calls, of 60 (simulated on the Worker, 2026-12-24) — the owner lowers the
bound by the Worker's variable `HISTORY_BOUND`, without a deploy. The key and secret every release before
LASTFM-WORKER-1's shipped in `backend/app_keys.py` stay valid until the
owner deletes them, once the Worker is live and its release out: a node
that never updated loses Last.fm then (LASTFM-WORKER-1's record).
Last.fm's album images are asked no more: its terms forbid storing them
(4.1, 5.1.8), those kept until 2026-12-09 go with the update to 0.3.20
(delta 139, the owner's yes of 2026-12-24), and an album's outside cover is the Cover Art Archive's front
of its release group, where its disk has none ("An album's cover", below),
fetched through the phantom covers' own
cache and breaker (`routers/covers._art_lookup`). A share spent is said once
in the log (info) and on This machine's Background work group (since
2026-12-11, BG-ROWS-1: "Last.fm allowance · N of M used", what counts against
it and what has a share of its own, and when room comes back, from
`lastfm.share`: a refusal's `frees_at`, said by whose it is — the share's,
the first week's (the young keys' half), the network's; the whole share used,
`moves_at` for some and `renews_at` for all of it; the background's part (its
number) used, `renews_at` for the background; the count 0 once `renews_at`
passed); a page whose text
is not there says "Its description comes later.", and the history import's
status line pauses until the day the Worker named. MusicBrainz's web service: lookups by
MBID only, one pace per process (`musicbrainz.MIN_INTERVAL`, 1.05 s),
through the one queue's consumer (`mb_answers`), and only on a node without
the dump (since 2026-11-07): a 503 or 429 is a short jittered pause, a
failed connection or an answer that is not MusicBrainz's arms the persistent
cooldown, and an error tied to one entity backs that item off alone
(`mbws_queue.attempts`/`not_before`). The consumer takes the best priority
that is ready, its authors in turn, off the index in that order
(`idx_mbws_queue_turns`, since 2026-12-24, delta 144: 0.3 ms at 300,000
waiting, where sorting the queue took 250). The one other request is the genre vocabulary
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
and no transaction while it waits. LRCLIB (`lrclib.py`, since 2026-12-11,
LYRICS-2, within its API terms and docs): one pace per process, a request
begun at most every 0.7 s (`lrclib.PACE_S`: ~86 a minute, under the ~90 an
identified client may ask, past its 200–500 ms between requests), the waits
all the pace's (`lrclib._turn`); a 429 or a 5xx pauses every request until
its `Retry-After`, with jitter (1, 2 and 4 s where it names none; a
transport failure waits its own retry alone), the call waiting it out up to
10 s and otherwise ending as a retryable `error`, a 429 arming the persistent
cooldown only past 30 min or when it names no end; the User-Agent names Sautium and its
repository. A text is asked when its track plays or is opened (`lrclib.ask`:
a play, the stream's lyrics enricher, `GET /api/player/lyrics`), the owned
library's ahead only under the owner's switch "Lyrics for the whole library"
(`enrichment.lyrics_whole_library`, off by default), the background loop's
lyrics step, which waits while HQPlayer plays as every self-initiated pass
does; it takes the tracks not asked yet first, then those whose ask failed,
the longest ago first (since 2026-12-24: a batch of tracks that fail for
good held the pass at itself). A CLI `fetch-lyrics` is a process of its own, with its own pace.

**An album's cover** (`covers.py`; as below since 2026-12-23, DOORS-1). A file
wears the picture embedded in it, else the best sleeve of its folder
(`cover`, `folder`, `front`, `albumart`, `album`, in that order), else the Cover
Art Archive's front of its album's release group. It is looked for when a page
first shows it, a copy of the album at a time (`look_on_disk`): short reads and
writes, no connection held while a disk or the archive is waited for. A disk
that cannot be read now — away, stalled, one file of it — says nothing, and
nothing is kept (`NotNow`); until then it was read as "none", for good. Where a
better source could not be read and the next one could, that one is shown and
not kept. `media_files.cover_id` is NULL while it is to look for, and the
sentinel where the disk has none. Such a file (a damaged one, one nobody gave a
picture) is shown with what its album's other files wear
(`sql_queries.shown_cover`, since 2026-12-25, B-606): read at each showing,
never stored on it, so it follows them; an artist's loose tracks share none.
Where they have none either the archive is asked, at each showing, a miss known
for a day.

The cover follows its disk. A file whose stat moved is to look for again as
the scan reads it, but where the picture embedded in it is the one it wears, or
it has none and wears its folder's, or the archive's of the album its tags still
name (`scanner._REREAD_SQL`, since 2026-12-25). So are the files of a folder whose
sleeve came, changed or went, as the walk hands it in
(`folder_pictures.saw`, over `library_pictures`). A look that ends after a scan
met something newer keeps nothing (`covers._keep`). The first walk to hand in
the sleeves (`SEEN_REV` 2) finds all of them new, and marks only the files that
wear something else. Delta 139 marked what the older rule may have got wrong:
every "none", every front of the archive's, every file written since its
picture was kept. The look itself is each album's next showing.

A picture goes with the last that wore it (`covers.let_go`, since 2026-12-25,
B-606), in the transaction of the event that took it off: the scan that read a
file with another picture, a CUE sheet that no longer names a track (its rows
go in the scan that reads it), the walk that met another sleeve, the owner's own
removal of the files. Asked are the files, the sessions, the owner's and the
friends' avatars, the artists' photos and the folders' pictures (every foreign
key to `covers`, `covers._WORN_BY`). The queue is not asked, it stores no
cover: its rows, a renderer's track and the queue a start restores
read what their files wear at that moment (`playback.queue.read_covers`, since
2026-12-25, PLAY-MEND-2), as every other row does; until then the stored queue
named the covers it was queued with, and showed none where delta 139 had taken
one. No start and no timer sweeps, and no event takes a picture it did not
take off itself: one nobody wears may be one a look has just found. So what was
left behind before stays.

**Artist photos** (since 2026-12-22, PHOTO-FREE-2, B-560; `artist_photo.py`).
What an artist wears in his round place is, in this order: a photo the owner
set, a picture in the owner's own folders, one from Wikimedia Commons, the
sleeve of his best-known own album, his initials. The first three are photos:
`artist_photos` holds every one he may wear, and the view
`artist_photo_choices` is the one order (the enum `artist_photo_source`, then
`place`), the refused and the sleeves left out; the tiles, the artist page,
its credit line and the list of credits read that view. "Not this photo" keeps
the picture refused in `artist_photo_refusals`, one of his folders by its
bytes (`covers.id` is their hash), one from Commons by its file, so the next
one may show; "Back to automatic" takes back the owner's photo and every
refusal. The bytes are `covers` rows, by the same bounded reader, turned as
the camera says and with nothing else of its metadata kept.

*From the folders* (`folder_pictures.py`): a file named as an artist (his
name, an alias of MusicBrainz's or our Latin spelling; `name_key.py`) is his
where files of his the owner has lie in that folder or below it, a composer's
by his credits; `artist.*` is the one primary artist's of every file in and
below its folder, nobody's where there are two; `cover.*`, `folder.*`,
`front.*` never. Beside the tracks of one real album (its editions and discs
are one) with no music below, a picture named as the artist is that album's
sleeve; one whose image is a cover of his
(the same bytes, or a perceptual hash within 10 bits of 64) is a sleeve
wherever it lies. The walk hands in names, sizes and times — the sleeves'
too, for the albums' covers —
(`library_pictures`), never a byte; whose they are is derived again
(`artist_photo.recheck`) at a scan's end, files removed, each start's connect
sweep, a canon run's end and a dump load, so an alias that comes later needs
no walk. A batch of imported names is one run here and not one a name, and
one that bound no artist anew asks for nothing (`canon.algo_pass`, since
2026-12-25). The first walk after the update is the one each start queues where
the folder watch is armed; where no events come a start queues one, once a
folder (`scanner.reread_due`), and no audio file is opened again for it. A
picture is read when a page first shows its artist.

*From Commons* (`commons.py`): which picture there is of an MBID, by whom and
under what licence comes from one published file, Wikidata's whole list with
Commons' credits (`scripts/commons-list.py`, format `desktop/commons_list.py`,
pin `backend/commons_list.json`), read into `commons_pictures` at a start
where the pin is another than `user_settings` `commons.list` says. Nobody is
asked about an artist. The picture itself the node fetches once, when a page
shows the artist, from `upload.wikimedia.org` at 960 px, one at a time half a
second apart under the project's User-Agent; a 429, a 5xx or no answer arms
the persistent `wikimedia` cooldown, no shorter than its `Retry-After`; a file
it has not is marked `gone` until the next list. Such a photo hangs on its row
of the list by a foreign key, so none is here without its credit, and one that
leaves the list goes with its bytes. The artist page says the credit while it
is worn, Library › Picture credits lists them all.

On a row of several MBIDs (namesakes) Commons' picture is of the one his OWNED
tracks' recordings credit, then his completed listens' (`artist_photo.decide`);
the phantom layer never decides it, and with neither there is none.

*The one worker* (PHOTO-FILL-1, 2026-12-22, `routers/covers._fill_photos`): no
showing waits. The route answers with what he wears, or 404, and leaves the
artist to the worker, in memory, each once, at most 200 (`_PHOTO_ASKS_MAX`):
the artist page's own photo first, then what was shown last. The route takes no
signature (an `<img>` cannot sign), so it has only the owner's own pictures
read; the page asks for whom it shows with none by a signed request
(`POST /api/artists/photos`, since 2026-12-23), and for those alone is Commons
asked. What comes, or
goes, is said to every page as the Library's word `photos`; an empty one says
that more may be had than before (the list came). A page asks again for what
it misses at each connect of its stream. A photo is served `private, no-cache`
with an ETag: the browser asks each time and is answered 304.

*The sleeve* (`GET /api/covers/own-album/{artist_id}`, `own_albums`): of the
albums credited to him alone, no compilation and not his loose tracks, the ones
with a file here before the rest, and of either the one ListenBrainz counts the
most listens of; the next where that has no art. What the Cover Art Archive
sends late is said on the stream (`photos`, "sleeve"). It is
never stored as his photo, and the page draws it as a sleeve, square inside
the circle.

All of it is node-local: no sync, seal, carry, share or seed; the owner's
backup holds it. Until 2026-12-22 the photos came from the Deezer public API;
`db_migrate`'s `photo_free_v1` let go of what that left (its picks, bindings
and addresses, and the "lastfm-artist:…" images of the source before it that
nothing wears).
Query translation: ASCII queries bypass MT entirely.

---

## The enrichment pipeline

### Each step checks its own precondition

**Each step checks its own precondition.** The bio step
(`background_enrichment._step_missing_artists`) picks only top-set artists
with no Last.fm bio and no recent verdict (`sql_queries.ARTIST_BIO_DUE`, the
same for every on-request ask: "not found", "found, no bio" or an error), or
with the bio alone (an `info` row in `external_metadata`); the gender and
vocalist classifiers (`LastFmService._update_artist_gender`, its rule
`bio_gender_reading` in SQL, and `_update_artist_is_vocalist`) run only on
a bio just stored, etc.

### Anything that fans out per artist is gated on human engagement

**Anything that fans out per artist must be gated on HUMAN ENGAGEMENT** —
an OWNED file (`track_artists JOIN owned_files` — here or at the HQPlayer) or a COMPLETED listen
(`listening_history.completed AND NOT skipped`, the scrobble rule) — never
on `track_artists` alone: phantom tracklists made that column meaningless
as "in catalog". Both signals are linear in user behavior, so a minted
similar-stub only becomes a seed via a new human listen — no transitive
expansion. Last.fm similars (`lastfm.backfill_similar`, the background
`similar` step) and the sync's core pull (`sync_queries.gap_tracks_sql`)
carry this gate — an imported Last.fm scrobble or ListenBrainz listen
placed on a canonical track is such a listen; the DHT announce tail is gated differently — on
held analysis ("serveability", `ANNOUNCE_TAIL_SQL`), which name-only
stubs never enter, of the tracks an artist is the first on (since 2026-12-23,
B-569: a guest unknown to Last.fm ranked among the rarest and pushed a rare
first artist out — 58 of the 150 on the maintainer's copy), and on the SIZE of the network (`desktop/p2p/network_size.py`:
per-artist keys are announced AND searched only past ~1000 reachable
nodes — below that the node key lists everyone and a per-artist key can
name nobody it doesn't; the rare search set is the ENGAGED artists with
an audio gap on a track they are the first on, never the phantom layer). Tail announces and rare lookups
share one traversal lane in `dht_service` — one initiation per ≥3 s,
alternating. Without a gate every hop multiplies by ~50 Last.fm entries
and the pipeline walks all recorded music.

**A read gated on engagement starts from the engaged set** (since 2026-12-11,
CANON-READS-1). The planner reads `ARTIST_ENGAGED_SET`'s UNION at about 40
times its size (189 k for 4 734 artists on the master's copy), so as a filter
it joins last: the credit heads (`canon.phantom.canonize_engaged_credit_heads`)
scanned every artist and probed `track_artists` for each, 1.2 s a pass with
nothing to decide. Its ids as an array (`a.id = ANY(ARRAY(...))`) make every
other gate an index probe per engaged artist: 157 ms, the set itself ~130 of
it. The phantom name probe (`canon.phantom.NAME_PROBE_SQL`) compares
`lower(name)`, served by `idx_mb_artist_name_lower`: MusicBrainz's schema
holds every artist name to `controlled_for_whitespace`, so trimming its side
changed nothing and only kept the index out of reach.

**Last.fm is asked ahead for the top set alone** (since 2026-12-09,
LASTFM-LAZY-1, the owner's word under Last.fm's rewritten terms). It
replaces the rule of 2026-08-28 that the bio step was one hop wider than
engagement — engaged, OR an MB anchor, OR an edge in `similar_artists` — so
that every page of the discovery graph had a bio before anyone opened it:
a node's share (above) cannot fetch that graph, and a person reads few of
its pages. The top set (`sql_queries.LASTFM_TOP_SET`, computed per node)
ranks artists by the person's own listening time over 90 days (completed,
unskipped listens, native and imported, of each track's primary artists),
then by owned duration; K is the smallest count whose artists hold 80 % of
that listening, clamped to [50, 100], so a node with no recent listening
ranks by owned duration alone and takes the floor. The clamps come from the
master's listening on 2026-11-30: 31 artists held 80 % of its 90 days (56
held 90 %; over 365 days 130 held 80 %), 2–3 of them new each month; a
set's first fill is three requests an artist, so the ceiling's 300 fit one
month's background share of the 500 a node had then; since 2026-12-10 the
share is the Worker's word (above), and a fill it does not hold goes on
once the word renews. Only the top
set gets the full set ahead (`artist.getInfo`, `getTopTags`, `getSimilar`):
the bio step and the similars step (`lastfm.backfill_similar`) read it.
Neighbours and phantom stubs are never fetched ahead. The rest is asked
when a person is shown it (`lastfm.ask_page`, `ask_shown`, `ask_genre`):
an opened artist page asks the full set, whether or not he is in the top
set, as whichever of the three calls he still lacks
(`sql_queries.ARTIST_LASTFM_LACKS`: getInfo while his bio is due,
getTopTags where only a bio was fetched, getSimilar where none was ever
answered), each counted — so does the top set's fill; Now Playing and the queue's next item (`PlaybackManager._ask_shown`)
ask `getInfo` alone, of which the bio is kept (its tags and similars carry
no weights) and an `info` row marks the full set still owed; an opened
genre page asks its text, which nothing fetches ahead any more. The
fetch's end fires the `artist` event with the entity's id, on which its open
page alone re-reads (since 2026-12-11, B-410: `{ids}`, or `{all}` for an end
that answers no one page, as a kin round's); it says the text is on its way
(`bio_pending`, `text_pending`) without a loading slot. Various Artists
(MusicBrainz's special-purpose MBID, `sql_queries.ARTIST_VARIOUS`) is never
asked: his page is his owned compilations, with no phantom shelf, sync or
neighbours (since 2026-12-11, B-410). The history import no longer pulls the bio step: a
scrobbled artist enters the top set only by his recent listening. One fetch
of an entity runs at a time, whoever asks — a page, playback or the
background's steps (`lastfm.claim`/`release`); one that finds it in flight
waits for its end's wake and asks for what is still missing. An artist's
gender and type come from MusicBrainz where it states them
(`mb_artist_word`, `mb_artist_type`: every MBID of the name has a row here
and they agree on the type): a Person's gender (`mb_artist_gender`), a
Group's or a Choir's voice (`mb_artist_voice`, since 2026-12-10,
VOICE-BUILD; the owner's word: a group's Gender is its singer's voice), none
for an Orchestra, an Other or a Character. A group's voice is its OWN
singers' — the group itself and every member MusicBrainz names (past ones
too), never a guest — on the recordings its credits name: on each, their
lead credits if any, else their plain vocal credits (background, choir and
other vocals never count); a recording sung by women only, men only or both
(half each way); female at two thirds or more of at least 5 recordings, male
at a third or less, else mixed. Under 5, the members' own "member of band"
attributes (lead vocals, then vocals) by their number; else `unknown` (an
instrumental act, a producer act with guest singers). It reads four tables
the dump loader filters at COPY time (`mb_link` of types 149 "vocal" and 103
"member of band", `mb_link_attribute`, `mb_l_artist_artist`,
`mb_l_artist_recording`; ~0.43 GB, the two relation members spooled until
`link` is in), and the vocal attribute tree (`mb_link_attribute_type`, 18
rows under 3), which 001 ships and nothing loads or carries: no slice author
can move a voice type from lead to background on every node. Until the node
holds a group's voice facts it keeps the bio's word (`mb_artist_voice` NULL,
the window): on a dump node, until the four tables are loaded (a dump loaded
before 2026-12-10 lacks them; its next Update — tonight's, with automatic
update on — fetches the core archive again for them); on a dump-less node,
until every MBID of the artist is a subject of an answered v4 slice whose
rows landed (matched, not void, its blob not contested). Then it changes
once and its `bio_gender` is cleared for good. `apply_mb_artist_facts` derives `artists.artist_type` and
`gender` again from their inputs alone — MusicBrainz's word, else the word
a seed or a share carried from its exporter's (`carried_gender`), else the
bio's reading kept apart in `bio_gender` — where one changes: an MBID bound or
unbound (`artist_mbids`' triggers, once a statement over the artists whose
bindings it moved), a dump load or its removal, a slice's `mb_artist` rows,
a bio read, a split or its undoing. It locks its artists in id order first
and derives after, so it reads what a writer it waited for committed; it
writes only the rows whose values move. So a word MusicBrainz withdraws goes with
it. A Person's
male or female wins over the bio's pronouns. A Person MB states no gender
for, a collaboration and a name with no MBID keep the bio's word, as
`is_vocalist` stays the bio's. The bio's word (F1, since 2026-12-10) is she
or he only — never `mixed` — and none for a page about several artists of
the name; a Group's or a Choir's story is never read. The seed and the
share export carry MusicBrainz's word alone — the node's own, else the one a
bundle carried here; `'unknown'` where there is none and for a
collaboration; never the node's own for an artist holding an AI canon link
(since 2026-12-14, B-433) — and the bio's reading never travels (D5). A node keeps a
bundle's word (its row's `mb_gender`) in `carried_gender`, which the Last.fm
writer never touches, until its own MusicBrainz rows give one; a bundle made
before 2026-12-10 carries its exporter's bio reading in `gender` alone, kept
as a bio's word (`bio_gender`). An artist Last.fm does not know is asked
once a year (since 2026-12-16, LASTFM-WORKER-2, the owner's word of
2026-12-15; 90 days before; an error 7 days, `sql_queries.VERDICT_KEPT`):
the verdict's `updated_at` is when it was asked; so is
one it knows and has no bio for — an answer that is its link line alone
is no bio (`lastfm.bio_text`, since 2026-12-05: the row keeps its page and
counts, the text is not stored, and the embedding pass embeds the text
without Last.fm's notices). The page shows those notices — its link back,
the CC BY-SA licence, a Wikipedia article's — small, under the bio or a
tag's text (`lastfm.bio_notice`, the API's `bio_notice`/`text_notice`;
since 2026-12-09): the terms' 4.2.4 asks them kept intact, and the text's
own licence its attribution.

---

## The Last.fm layer: its normalized tables

The four Last.fm tables below are **node-local**: no seal columns, never on
the P2P wire, in a share file or in the seed bundle (since 2026-09-19 —
Last.fm's API terms do not allow redistributing its answers). Every node
fetches its own by name; only `artist_bios.listeners` is read as a local
rarity proxy. `track_stats` is gone (2026-09-20, migration 020): track
listening statistics live in `lb_recording` / `lb_artist` — per-MBID listen
and listener counts aggregated from the ListenBrainz statistics dump (CC0,
LOWER BOUNDS: each LB user's top-1000 list), reached through `track_mbids`,
held whole on a dump node or as per-artist P2P slices
(`lb_slice_fetches` / `lb_slice_blobs` / `lb_slice_requests`).

**The node's copy follows the Worker's clock and a cap of its own** (since
2026-12-16, LASTFM-WORKER-2, the owner's word of 2026-12-15;
`backend/lastfm_layer.py`). Each part of an artist's answer is kept until
the Worker's `expires_at` on it, a day at least (`lastfm.kept_until`;
`artist_bios.info_expires_at`, `tags_expires_at`, `similar_expires_at`,
`genre_descriptions.expires_at`); past it the top set's step asks that part
again (`sql_queries.ARTIST_LASTFM_EXPIRED`) and so does a page that opens
him (a page is asked at most once a day in a process), while a refresh Last.fm
answers "not found" or with an error keeps the copy and waits out its
verdict; a refreshed list of tags or similars replaces the old one (an edge
Last.fm no longer gives goes; the neighbour's artist row stays). A page a person opens marks the row
(`opened_at`, at most once a day). At the end of each background pass, the
step "the Last.fm layer's cap" (`lastfm_layer.keep_to_cap`, HARDWARE-TIERS
§ 7) removes the layer of every artist no one here engages with
(`ARTIST_ENGAGED_SET`) whose page no one opened within 30 days and every part
of which is past its time — bio row, tags, similars (the neighbours'
artist rows stay) — and the text of a genre no owned album
carries likewise; then, while the layer's UTF-8 bytes exceed 50 MB
(`LAYER_CAP_BYTES`, the Worker's cache cap), whole items from the bottom of
the node's own rank (the top set, the pages opened, the owned albums'
genres, the other engaged artists, the rest). Idempotent. What was derived
stays, each marked as Last.fm's by its table or column: the bio's and the
genre's vectors (`artist_bio_embeddings`, `genre_desc_embeddings`, which
keep no chunk's text since 121 — only its digest, `text_md5`, so a text that
returns unchanged is not embedded again; a vector made before 121 reads as
made from the text stored now, and whatever replaces or removes that text
pins its digest first, `lastfm_layer.pin_bio_digests`), a track's vector
made with his tags (`text_embeddings.lastfm_tags`, NULL before 121, read as
such), `bio_gender` and `is_vocalist`. Last.fm's 9.3 (delete its data and
what was derived from it) is one written step a person runs, never the
node: `python -m lastfm_layer forget --confirm` (`forget_all`; the person's
imported listens stay — his data). On the master's copy (rel038's clone,
2026-12-16): 89 MB before, 28 980 artists' layers (72.6 MB of bios, 259 509
tags, 14 338 similars) and 1 795 genres' texts (1.7 MB) go on the first
pass, ≈ 15 MB stay, none evicted by the cap; their 22 481 vectors are
pinned first, in batches of 1 000 between seams (~42 s on the reference
rig); the delta takes 3 s. A node with a person's library holds under a
megabyte at first, ~2.8 KB an engaged artist.

### `similar_artists` - Artist Similarity Relationships

```sql
similar_artists:
  artist_id → artists (who)
  similar_artist_id → artists (similar to whom)
  match_score (0.0-1.0)
  source — only 'lastfm' is written (a column for a second source)
```

**Purpose**: Many-to-many artist relationships with similarity scores
**Sources**: Last.fm (73,171 rows on 2026-09-18). Minted neighbours become phantom artists —
see `docs/design/PHANTOM-DISCOVERY.md`. Since 2026-12-09 radio's kin arm, Discovery's
`seed_kin` and the artist page read the node's own `artist_kin` first and these rows only
for an artist it has no ranked row for (§ "Our own similar artists are computed on the node")
**Use cases**:
- "Find artists similar to X"
- "Show me music like Y"
- Recommendation engine

---

### `tags` + `artist_tags` - Universal Tag System

```sql
tags:
  id, name (UNIQUE)
  name_key (STORED: replace(public.compare_key(name), ' ', ''), indexed)

artist_tags:
  artist_id → artists
  tag_id → tags
  weight (0-100)  -- relevance score
  source ('lastfm', 'user')
```

**Purpose**: Flexible tagging system for artists (can be extended to albums, tracks)
**A tag names a genre by its key** (since 2026-12-11, UI-READS-1,
`109_tag_name_key.sql`): `tags.name_key = genres.name_key`, both stored and
indexed — "Hip Hop", "hip-hop" and "Hip-Hop" are one genre. Computed per row
in the query, the key made the genre page read every tag (11 s cold on the
master's copy, QUERY-AUDIT-1).
The key reads every script since 2026-12-22 (KEY-SCRIPT-2, B-546,
`132_compare_key.sql`): `public.compare_key` gives the answer of
`backend/compare_key.py` for every code point, whatever the database's
character type — "Équinoxe" is "Equinoxe", "Ёлка" is "Елка", while й, ї and ґ
stay letters of their own. The key of before kept a-z0-9 alone, so every
Cyrillic or Japanese genre had one empty key: an artist wore them all, and
each one's page listed the same artists. A stored key does not follow a change
of the function's body: the delta that states the function anew also rewrites
both columns (`ALTER COLUMN … SET EXPRESSION`).
**Tag types**: genres, moods, eras, styles, demographics
**Sources**: Last.fm (285,188 rows over 23,548 tags on 2026-09-18); the `source` column
leaves room for user tags
**Use cases**:
- "Find all artists tagged as 'psychedelic'"
- "Show me 70s krautrock artists"
- Genre/mood-based recommendations

---

### `artist_bios` - Artist Biographies

```sql
artist_bios:
  artist_id → artists
  source VARCHAR — only 'lastfm' is written
  summary (short, 1-2 paragraphs)
  content (full biography)
  url (source link)
  listeners, playcount (Last.fm specific)
```

**Purpose**: Artist biographical information with popularity stats
**Sources**: Last.fm (36,843 rows on 2026-09-18), the only source written —
others are under "Sources" below
**Use cases**:
- Display artist info in UI
- Rank by popularity (listeners/playcount)
- Text embeddings for semantic search (`bio` is a relevance source in the
  Discovery engine)

---

### `genre_descriptions` - Genre Information

```sql
genre_descriptions:
  genre_id → genres
  source VARCHAR — only 'lastfm' is written
  summary (short description)
  content (full description with history)
  url (source link)
```

**Purpose**: Detailed genre/style descriptions
**Sources**: Last.fm (2,308 rows on 2026-09-18), the only source written;
since 2026-12-09 (LASTFM-LAZY-1) asked only when a genre page opens
(`lastfm.ask_genre`), never ahead
**Use cases**:
- Display genre info to users
- Text embeddings for genre-based search
- Understanding genre relationships

---

## Fetch Ledger

### `external_metadata` - what was asked, and what came back

```sql
external_metadata:
  entity_type metadata_entity_type  -- artist | album | track | genre
  entity_id   TEXT                  -- polymorphic, NOT an FK: the entity's
                                    -- uuid as text (genres included)
  source      VARCHAR(50)           -- 'lastfm' | 'lrclib' | ...
  metadata_type metadata_kind       -- bio | info | stats | lyrics | description | reask
  data        JSONB                 -- the response, or what identifies it
  fetch_status fetch_status         -- success | not_found | error
  UNIQUE (entity_type, entity_id, source, metadata_type)
```

**Purpose**: the memory that keeps enrichment idempotent. The metadata itself
lives in the normalized tables above; this table records the *call* — which
source was asked about which entity, and whether it had anything. The value is
mostly in the negatives: an artist with no Last.fm bio, a track LRCLIB has
never heard of. Without the row, every pass of the background loop would ask
again, and the rate limiter would spend its budget re-learning the same
absence (§ The enrichment pipeline, "Each step checks its own precondition").

Written by `backend/lastfm.py` and `backend/lrclib.py` (`backend/genius.py`
too until 2026-12-11, when Genius left the code and its rows went with
`db_migrate`'s `genius_lyrics_removed_v1`, LYRICS-2).

**Measured 2026-09-18** — 79,118 rows, of which 42,984 are `not_found`:

| source | metadata_type | success | not_found | error |
|---|---|---|---|---|
| lrclib | lyrics | 32,772 | 21,932 | 138 |
| genius | lyrics | 2,993 | 17,881 | — |
| lastfm | stats | — | 3,060 | — |
| lastfm | bio | 83 | 111 | 40 |
| lastfm | info | 92 | — | — |
| lastfm | description | — | 16 | — |

The `lastfm` / `stats` rows left two days later with migration 020
(2026-09-20), when track statistics moved to ListenBrainz. Nothing writes
`stats` since, though it remains a value of `metadata_kind`. Last.fm's calls
are ledgered as `bio` and `description`; two kinds are marks of the node's
own, no call: `info`, an artist whose bio was fetched alone and whose tags
are owed (since 2026-12-09, LASTFM-LAZY-1), and `reask`, an artist asked
under a spelling Last.fm is no longer asked by (since 2026-12-11,
LASTFM-MBID-1).

The ledger is node-local: it describes this node's own calls, so it rides in a
node backup but in no share file and in no sync category
(`docs/design/BACKUP.md` § Data classes).

### When to write a ledger row
✅ An external source was asked about an entity
✅ ...especially when it answered "nothing" — that is the row that saves the
   next pass a call
✅ The step that asked can read it back as its own precondition

**Examples**: `LastFmService.enrich_artist` marking an artist Last.fm has no bio for;
`lrclib` marking a track LRCLIB does not carry.

---

## History: from JSONB to normalized tables

All existing metadata has been normalized:

| Metadata Type | From | To |
|---------------|------|-----|
| Similar artists | `external_metadata` JSONB | `similar_artists` table |
| Artist tags | `external_metadata` JSONB | `tags` + `artist_tags` |
| Artist bios | `external_metadata` JSONB | `artist_bios` |
| Genre descriptions | `external_metadata` JSONB | `genre_descriptions` |

**Result** (2026-09-18): the normalized tables hold the data — 285,188
artist_tags, 73,171 similar_artists, 36,843 artist_bios, 2,308
genre_descriptions — and `external_metadata` holds the 79,118 fetch
records behind them. A fifth table, `track_stats` (36,358 rows), was
dropped on 2026-09-20 with migration 020; ListenBrainz carries listening
statistics now.

---

## Query Examples

### Find artists similar to Klaus Schulze
```sql
SELECT a2.name, sa.match_score
FROM artists a1
JOIN similar_artists sa ON a1.id = sa.artist_id
JOIN artists a2 ON sa.similar_artist_id = a2.id
WHERE a1.name = 'Klaus Schulze'
ORDER BY sa.match_score DESC;
```

### Find all artists tagged "psychedelic"
```sql
SELECT a.name, at.weight
FROM artists a
JOIN artist_tags at ON a.id = at.artist_id
JOIN tags t ON at.tag_id = t.id
WHERE t.name = 'psychedelic'
ORDER BY at.weight DESC;
```

### Top artists by popularity
```sql
SELECT a.name, ab.listeners, ab.playcount
FROM artists a
JOIN artist_bios ab ON a.id = ab.artist_id
WHERE ab.source = 'lastfm'
ORDER BY ab.listeners DESC
LIMIT 10;
```

### Artists with both tags: "electronic" AND "ambient"
```sql
SELECT a.name
FROM artists a
WHERE EXISTS (
    SELECT 1 FROM artist_tags at
    JOIN tags t ON at.tag_id = t.id
    WHERE at.artist_id = a.id AND t.name = 'electronic'
)
AND EXISTS (
    SELECT 1 FROM artist_tags at
    JOIN tags t ON at.tag_id = t.id
    WHERE at.artist_id = a.id AND t.name = 'ambient'
);
```

---

## Sources

Audio features are derived here, not bought: `audio_features` comes from
librosa over the file itself (`backend/audio_analysis.py`), the instruments
(`track_instruments`) from the AST + PaSST ensemble, and the zero-shot values
from the CLAP segments in SQL (`zero_shot_scores`) — no catalog API is in
that path, and none is planned.

MusicBrainz anchors identity (`artist_mbids`, `track_mbids`,
`album_tracks.recording_mbid`, from the optional `mb_*` dump or the P2P
slices) and the `mb` rows of `album_genres` and the minted tracklists, but
feeds none of the Last.fm tables above. Sources still open (2026-12-05):
- MusicBrainz as a source of prose (bios, descriptions) and of composer
  credits: `track_credits` has the `mb` source value, which nothing writes
  yet (`backend/credits.py` leaves it to CREDITS-MB)
- Wikipedia: structured data, infoboxes
- User-generated: custom tags, ratings, notes

---

## Key modules

- `backend/musicbrainz.py` + `backend/mb_answers.py` + `backend/canon/confirm.py` — MusicBrainz's web service by MBID only (one pace, the persistent cooldown, the project's User-Agent), its answers kept by MBID with the queue that asks for them, and the premises every irreversible canon decision of a node without the dump is re-made on
- `backend/lb_dump_load.py` + `backend/dump_common.py` + `backend/dump_job.py` — The ListenBrainz statistics loader (the package the tree names, COPY its two texts into new tables, index, swap; made by `scripts/lb-tables.py`), the download/checksum/index mechanics both loaders share, and the one background-job runner both dump families use (queued one at a time)
- `backend/play_stats.py` — `local_play_stats` is DERIVED from `listening_history` — the one statement the play tracker and the merge share; never increment those counters in place. Also the one "same listen" rule (`same_listen`, `LISTENS_LOCK_KEY`) and the repair of pre-2026-09-24 naive listen starts
- `backend/lastfm_history.py` + `backend/canon/scrobbles.py` — The Last.fm history import: the walk into the waiting room (single flight, resumable, event-triggered) and the canon that places waiting scrobbles on canonical tracks (stages A–E, one consumer thread woken by events; `python -m canon.scrobbles --eval / --gap` measure it read-only, never asking Last.fm)
- `backend/artist_kin.py` — Our own similar artists (`artist_kin`): the formula and its named constants, the round that brings the table to the node's data (marks, diff writes, the event-driven worker), a not-owned artist's first open, and `KIN_SQL`, the one fragment radio's kin arm and Discovery's `seed_kin` read.
- `backend/track_similarity.py` — The ONE "similar tracks" scorer — recall by mean-KNN plus a kin arm, rank by segment chamfer minus a Last.fm tag bonus — behind radio, the Now Playing Similar shelf, `play-similar` and Discovery's seed (`_SEED_SCORE` imports its weights). Radio itself (the drifting batch fill, the refill observer on the status tick, `manager.radio_mode`) is `backend/routers/player.py` § "Radio mode"; the decisions are in PROGRESS.md § "Radio and track similarity"
- `backend/hqp_library.py` + `backend/playback/substitute.py` — An HQPlayer's own library as album variants (`<LibraryGet/>` → `scanner.import_metadata` with an HQPlayer `FileSink`; `hqp_endpoints` as the library's identity and the registry of chosen HQPlayers; a sync never removes rows) and what the ACTIVE output opens for each queue slot (`QueueItem.play`, re-read on an output switch: a rip here, that HQPlayer's copy, else a stream fetched lazily a lead window ahead of the playhead)
- `backend/zero_shot.py` + `backend/zero_shot_labels/labels.json` — The zero-shot values as readers see them: the release's label embeddings (made once by `scripts/make_zero_shot_labels.py`, loaded only under the pinned digest), the read-time thresholds (`MOOD_MIN`, `DANCEABLE_MIN`) and the SQL fragments the gates share. The derivation itself is SQL — `zero_shot_derive` and the two triggers on `embedding_segments` in `001_initial.sql`; `db_migrate`'s `zero_shot_labels_v1` loads the labels and scores what a node already held
