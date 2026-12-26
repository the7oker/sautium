# Backup, restore and portable data

> **Status: Phases 1–3 (Products A, B, C) BUILT 2026-09-13/14.** Origin:
> Valerii's idea 2026-09-13 — make the database backup a Sautium feature,
> split it by data class (MusicBrainz / enrichment / life data), make the
> enrichment part mergeable into another user's database, and protect the
> personal part with a key derived from what the user already has. Where
> the build departed from the sketch below, § "Phase 1 as built" says how
> and why; the sketch is kept as the record of the decision.
> **Relates to:** `P2P-SYNC-INTEGRITY.md` (signed records, the import gate —
> the merge machinery this reuses), `P2P_NETWORK.md` § carry (the selection
> gates), `backend/seed_export.py` / `backend/seed_import.py` (the existing
> file-shaped export), `desktop/node_identity.py` (the identity whose seed
> keys the file since format v2, 2026-11-26), `desktop/db_init.py`
> (migrations runner the restore hands over to).

## Problem

A node is a PostgreSQL database plus a handful of files. Moving to another
machine, surviving a disk failure, or handing curated enrichment to another
collector all need a portable form of it, and today the only tool is a
hand-run `pg_dump`. Three different needs hide behind "backup":

1. **Restore my own node** — byte-faithful, complete, fast. A clone.
2. **Share enrichment with another node** — selective, verifiable, merged
   under the network's provenance rules. Not a clone.
3. **Merge my own life data** across two of my nodes or after a rebuild.

Conflating them produces a format that is bad at all three. They are
three products sharing one file toolkit.

## Non-goals

- Sautium is not a cloud backup client. It writes files; where they go
  (external disk, restic/Kopia, object storage) is the user's choice.
- No backup of the MusicBrainz layer (`mb_*`, 26 GB) or the ListenBrainz
  statistics layer (`lb_*`): both are re-loadable from their dumps or
  refilled by P2P slices, and the same on every node.
- No backup of re-creatable state: model cache, transcode cache, TLS
  certificates, the DHT routing table, the gate pool, contact events.
- No "backup into the P2P network" (friends holding encrypted blobs) — a
  different product with a different abuse surface.

## Data classes

Measured on the master, 2026-09-13: database 33 GB, of which `mb_*` 22 GB;
own data ≈ 11 GB live, ≈ 3 GB as a compressed dump.

| Class | Tables / files | Backup | Share | Merge own |
|---|---|---|---|---|
| **MusicBrainz layer** | `mb_*` (the slice ledgers and blobs included), but for `mb_refuted_bindings` and `mb_link_attribute_type` (they ride: "`mb_*` and `lb_*` data are excluded", below) | no (re-load / slices) | no | no |
| **ListenBrainz statistics layer** | `lb_*` (counts + the slice ledgers) | no (re-load / slices) | no | no |
| **Catalog** (identity graph, owned + phantom) | `artists`, `albums`, `tracks`, `album_tracks`, `track_artists`, `album_artists`, `artist_mbids`, `genres`, `embedding_models` | yes | yes — the structural rows the records hang off, in FK order (`seed_export.structural_sections`; `embedding_models` is minted by the import gate, not carried), but the AI canon's verdicts: an `'ai'` album group, an `'ai'` artist MBID, an album credit naming one, this node's MusicBrainz word and type of an artist holding one, and an album no copy holds minted off one (since 2026-12-14, B-433; an import drops a file's); nor a guest only a file's tag or title names (`track_artists.source = 'tag'`, since 2026-12-23, B-539) | — |
| **Catalog, node-local** | `media_files` (this node's files and their cue bounds), `album_variants` (local ones and, since 2026-09-27, the copies held at an HQPlayer — migration 026), `hqp_library_files`, `hqp_endpoints` (migration 030, 2026-09-28), `artist_name_aliases`, `artist_members`, `seed_picks`, `stream_providers` (the snapshot of every provider manifest this backend has loaded), `stream_refusals` (the streams found to be another title's audio, by the provider's item — since 2026-12-23, migration 135) | yes | no — nothing here means anything on another node | — |
| **Analysis** (sealed, travels) | `embedding_segments`, `embeddings`, `analysis_sources`, `signing_batches`, `audio_features`, `track_instruments` (since 2026-11-10), `track_mbids` | yes | **yes — sealed records only**, own and received alike, each under its author's seal (decided 2026-09-14; the sketch said first-hand only). A source's `provider_id`, `provider_ref` and `matcher_rev` (where a stream came from) are in no file. Analysis travels as segments with their provenance and batch map; the track-level mean is derived by the importer | — |
| **Last.fm layer** (node-local) | `artist_bios`, `artist_tags` (and the `tags` it names), `similar_artists`, `genre_descriptions` | yes | no — Last.fm's API terms do not allow redistribution: out of the protocol, the share file (format v2) and the seed bundle since 2026-09-19; every node fetches its own by name | — |
| **Album-grain enrichment** | `album_genres`, `album_descriptions` — outside the sync contour (albums never sync by UUID), but structural rows in a file, where albums do travel under their seal | yes | yes | — |
| **Text vectors** (derived) | `text_embeddings`, `lyrics_embeddings`, `artist_bio_embeddings`, `genre_desc_embeddings` | yes | no — a BGE-M3 vector is a deterministic function of text the file already carries and of the local metadata composed around it; every node encodes its own in background enrichment, on every profile (`lite` on the CPU, smaller slices). Lyric vectors travel without their text through the walk since 2026-12-12 (LYRICS-VEC-1, B-401), never in the seed or the share file | — |
| **Local ledgers** | `external_metadata` (which source was asked for what and whether it answered — `not_found` included, so a step never re-asks), `covers` (fetched art) | yes | no — a record of this node's own fetches | — |
| **Artist photos** (node-local, since 2026-12-22, migration 131) | `artist_photos`, `artist_photo_refusals` (what the owner set and refused, and the pictures brought), `library_pictures` (the pictures a scan met; derived), `commons_pictures`, `commons_licences` (the published list, read again when its pin moves) | yes (in the dump, the pictures as `covers`) | no, never — the pictures are the owner's or their authors' | not merged: the photos set by hand stay with the node they were set on |
| **Files not added** (since 2026-12-23, migration 137) | `library_left_out` (the owner's file names with why a scan left each out) | no: the next scan makes it again | no, never | no |
| **MusicBrainz answers and slice provenance** (node-local, migrations 051–052, 2026-11-08) | `mbws_*` (the web service's answers kept by MBID, and the queue that asks), `slice_*` (which author's slice said what, the evidence, penalties and clashes), `mb_refuted_bindings` (the bindings the answers refuted) | yes (in the dump — the backup's `mb_*` exclusion does not match `mbws_*`, and names `mb_refuted_bindings` as riding since 2026-11-28, RESTORE-FIT-1: without it a slice still carrying a refuted claim binds the pair again) | no | no |
| **Zero-shot values** (derived, since 2026-11-10, migration 054) | `zero_shot_labels`, `zero_shot_scores` — kept by triggers on `embedding_segments` against the release's label set | yes (in the dump) | no — never sealed, never travels; every node derives its own | no |
| **Seal counts** (derived, since 2026-12-11, migration 108) | `embedding_seals` — each bundle's segments, unsigned and stamped, kept by triggers on `embedding_segments` | yes (in the dump) | no — never sealed, never travels | no |
| **Our own similar artists** (derived, since 2026-12-09, migration 100) | `artist_kin`, `artist_kin_seeds` — a function of the node's analysis, its MusicBrainz rows, its credits and its own listens (`backend/artist_kin.py`) | yes (in the dump) | no — never sealed, never travels; every node computes its own | no — a restored row whose seed's mark is not the data's is computed again by the next round |
| **Lyrics** | `track_lyrics` | yes | no, never — the one category that is verbatim copyrighted text; its text out of the sync protocol since 2026-07-11 (its vectors travel, above), every node fetches its own from LRCLIB: since 2026-12-11 (LYRICS-2) the tracks it plays or opens, its whole library only at the owner's switch | — |
| **Life data** (personal) | `listening_history`, `demo_plays`, `listening_sessions`, `session_tracks`, `local_play_stats`, `friends`, `friend_rights`, `friend_grants`, `friend_grant_rights`, `invite_tokens`, `invite_token_rights`, `sent_invites`, `friend_requests`, `p2p_messages`, `chat_sessions`, `chat_messages`, `user_profile`, `user_gear`, `gear_pair_notes`, `pending_key_rotations`, `p2p_identities`, `p2p_node_bans`, `p2p_witness`, `support_*`, `diag_*` | yes, encrypted | no — no row; an exported analysis payload's `authors` map carries its authors' certificates, and a verified author's proof, read from `p2p_identities` and `p2p_witness` (P2P_NETWORK.md § "Segment bundle") | **yes, keyed dedup** for the tables § Phase 3 lists; `local_play_stats` is recomputed; `invite_token_rights`, `pending_key_rotations`, `support_*` and `diag_*` stay with the node that wrote them |
| **HQPlayer DSP measurements** (node-local, since 2026-10-02, migrations 033–043) | `hqp_dsp_samples` (90 days of samples), `hqp_dsp_speed` (the rollup), `hqp_benchmark_runs`, `hqp_benchmark_points` (what each run asked and how it ended), `hqp_ab_slow_starts` (a start HQPlayer was silent in past a comparison's bound, since 2026-12-11) | yes (in the dump) | no | no — keyed to this node's `hqp_endpoints` ids, which mean nothing on another node and have no reliable natural key (an Embedded box calls itself "HQPlayerEmbedded", its address moves); listening measures again within minutes, a benchmark fills the rest |
| **Last.fm history import** (node-local, since 2026-09-24, migration 021) | `lastfm_import` (the walk's cursor), `pending_scrobbles`, `pending_scrobble_artists` (the waiting room of raw strings, kept only until placed) | yes (in the dump) | no | no — a placed scrobble merges as its `listening_history` row (`source = 'lastfm'`); the cursor and the waiting room stay with the node that walked |
| **Gear catalogue** | `gear_brands`, `gear_models`, `gear_specs`, `gear_spec_attributes`, `gear_technologies`, `gear_model_technologies`, `gear_sentiment_terms`, `gear_measured_caveats`, `gear_registry_entries` | yes | no | the `gear_brands` / `gear_models` rows the owner's chain names come along with `user_gear`; research stays where it was done |
| **Node settings** | `user_settings` | yes (in the dump); onto another machine the settings that describe a machine (`node_backup.MACHINE_SETTINGS`) stay as that machine has them, and a dump's marker never rides (§ "What a restore leaves behind") | no | allowlist only |
| **Runtime, re-creatable** | `p2p_gate_pool`, `p2p_contact_events`, `p2p_action_costs`, `p2p_dht_state`, `p2p_nodes_seen`, `external_api_cooldown`, `analysis_pace`, `pairing_codes` (the pairing codes minted, by digest — since 2026-12-01), `sign_in_link_codes` (the sign-in links paired browsers made, by digest — since 2026-12-13), `host_requests`, `_schema_migrations` (travels with the dump, see restore), `seed_attempts` (the seed import's attempt beside its marker, since 2026-12-08: an open one restored is said and loaded again by the owner, as on the machine it came from) | in the dump, harmless — but `host_requests`, the host agent's answers, which onto another machine are that machine's | no | no |
| **Files** | identity dir: `node_info.json`, `birth_certificate.json`, `identity_proof.json`, `previous/` (rotation archive) — never a key, `account.json` or `.api_secret` (format v2) | yes, encrypted | no | — |
| **Files, elsewhere** | `.env`, MCP config, launcher `config.json`, a provider plugin's `secrets.json` | **not here** — the maintainer's private repo / the user's own secret store | no | no |

The private Ed25519 seed is never written to a backup: since format v2
(2026-11-26, SEC-S5) it is the key that opens the file, so it cannot travel
inside it — the identity comes to a machine first (its identity file, or
the account made with the same nickname and password), then the backup.
Neither the account file (`account.json`: its sign-in hash would be a cheap
test of the password) nor `.api_secret` is a member: a restore keeps the
node's own.

---

## Product A — node backup and restore (Phase 1)

### The file

`sautium-backup-<node-short>-<YYYY-MM-DD>.sbk` — one encrypted container:

```
header (plaintext, authenticated as AAD)
  magic        "SAUTIUM-BACKUP\0" + format version u16 (2 since 2026-11-26; v1 had a kdf block)
  wrapped_key  {"kind":"seed"} AEAD(nonce_random, KEK, data_key)   # 32-byte data key
  chunk_size   u32 (16 MiB)
  node         pubkey hex, username (for the "wrong account" message)
payload (encrypted stream)
  chunk i      SecretBox(nonce = prefix16 || counter64(i), data_key, plaintext_i)
plaintext inside the stream = a tar:
  manifest.json   format_version, created_at, app commit, applied migrations
                  (from _schema_migrations), node pubkey, table row counts,
                  the excluded tables and those that held rows, the machine
                  (its id, platform, runtime),
                  sha256 of every member
  db.dump         pg_dump -Fc --exclude-table-data=public.<each mb_/lb_ table
                  but mb_refuted_bindings, mb_link_attribute_type> music_ai
  identity/       the identity folder's files, no key (see "Identity" below)
```

- **KEK = HKDF-SHA256(ikm = the identity's 32-byte Ed25519 seed, salt "",
  info = `"sautium-backup:v2:kek:"` ‖ the raw public key)** (format v2,
  since 2026-11-26, SEC-S5; `node_backup.backup_kek`). It replaced v1's
  Argon2id over the account password in its own salt domain, which kept a
  backup key from ever being turned into the node key: with the key at
  ×1000 a backup could not cost minutes of derivation, and an anonymous
  identity had no password to key on. The price, said plainly: **whoever
  holds the seed opens every backup of that key.** The encryption guards
  the copy that leaves the machine, not the machine — the disk that holds
  the seed holds the database too. The reader matches the header's public
  key against the seeds the node holds (the live key's, then its retired
  keys' in `previous/`) before any unwrap, so another identity's backup is
  said as such. A v1 file is refused with words: this version makes no key
  that opens it.
- **Envelope, not direct encryption.** The payload is encrypted under a
  random per-file `data_key`; the KEK only wraps that key. A key change
  re-wraps 72 bytes instead of re-encrypting 3 GB, and a second
  recipient (a printed recovery key, later) is one more wrapped copy in
  the header. The key is deterministic; the ciphertext never is.
- **Chunked SecretBox** (PyNaCl, already in the stack: `nacl.secret.SecretBox`,
  XSalsa20-Poly1305) so a 3 GB dump streams through a fixed 16 MiB buffer;
  the nonce is a random 16-byte prefix plus the chunk counter — unique by
  construction under a per-file key. Per-chunk Poly1305 plus the manifest's
  sha256 list give integrity; the header is authenticated as associated
  data of chunk 0 (a tampered KDF block fails before any password is
  tried on it).
- `--exclude-table-data` (each `mb_*` and `lb_*` table by name, read in the
  dump's snapshot), not `-T`: the schema of the dump tables rides along empty, so a restored database is complete and
  the loaders / slice cycles fill them later; `-T` would leave the tables
  missing after the migrations runner skips the already-recorded `001`.
  A backup made while the MusicBrainz dump loads carries the schema of that
  moment, a table's indexes down until the load has built them again (its keys
  too in one made before 2026-12-25, when they began to come with the table);
  since 2026-12-24 (B-619) the restore builds what is missing against `001`,
  on the staged database after its migrations
  (`db_init.complete_dump_tables`). Such a backup made before restores whole
  too, and the step reads no row (27 ms where nothing is missing).
- The failure domain is the identity: losing it (no folder, no identity
  file, no pair that derives it) loses the backups with it, so the backup
  adds no new thing to remember. Since v2 that holds for an anonymous
  identity too — its identity file brings it back, and nothing else does, so
  a node with no password says it wherever a backup is made or the node goes
  (since 2026-12-23, OWNER-DATA-1): the Web UI's sheet, the launcher's
  Backup & Restore, the end of `python -m backup create`, `./sautium remove
  --data`. One rule tells such a node (`desktop/console_command.way_back`), one
  place holds the words (`way_back_words` there), and a node with a password
  never hears them — but for an identity made before 2026-11-26 with a nickname
  and no `account.json`: its password makes another key since, and no identity
  file is made of it, so it is told to keep a copy of its identity folder.

### Creating a backup (backend job)

_Superseded 2026-09-14: the backup became a launcher function and a CLI,
see § "Phase 1 as built". The sketch stays as the record of the job's
policy, which is unchanged. The Web UI makes one again since 2026-11-19 —
"Back up now", `POST /api/backup` (`backend/routers/backup.py`,
`backend/backup_job.py`): no password, the file kept on the node, no route
serving it — so the `/api/settings/backup` routes below are the sketch's,
never built (corrected 2026-12-05)._

`POST /api/settings/backup` `{password}` → the job:

1. Verify the password derives this node's pubkey (`derive_account_identity`
   vs `get_node_id`); a wrong password is refused before any work. The
   KDF runs under the same semaphore as device-auth login (256 MiB per
   attempt, one at a time). (Since format v2, 2026-11-26, there is no
   password and no KDF: the job keys the file on the node's own seed.)
2. Check free space in the target directory ≥ 2 × the last dump size
   (or 3 GB when unknown).
3. Stream `pg_dump` stdout → tar writer → chunk encryptor → file; never
   a plaintext temp file. `pg_dump` comes from `PG_BIN` (launcher passes
   `pgsql/bin`; the Docker image gains `postgresql-client-18`).
4. Progress = bytes encrypted, said as a Library wake on the page's one
   stream (`/api/events`, since 2026-12-01; before it the Library's own
   `/api/settings/library/stream`), the end and its failure the same way;
   the page reads the job's state again at each (`backend/backup_job.py`).
   No polling anywhere: the writer loop is the event source.
5. Output: `<data_dir>/backup/` (launcher) or `./data/backup/` (Docker bind
   mount). The UI lists what is there (`GET /api/settings/backup`), shows
   the path, offers "reveal in folder" on the launcher. Retention is the
   user's (their storage, their restic).

The password lives in process memory for the KDF only; nothing is stored.
Playback is not blocked: `pg_dump` takes a consistent snapshot; the job
runs at below-normal priority and yields to the load meter like the miner.

### Restoring

Restore is a **launcher / CLI** operation with the backend stopped, because
it replaces the database the backend is serving:

- Launcher: Settings & Tools › Backup & Restore › "Restore from backup…" and the wizard's
  first-run screen ("Restore from a backup" beside "Create account").
- Docker: `python -m backup restore <file>` inside the backend container
  with the app stopped (`docker compose stop backend`), or on the host
  against the published Postgres port.

Steps (as sketched; since format v2 nothing is asked — the seeds the node holds open it, and
another identity's backup is refused until that identity is brought here): ask password → derive KEK, unwrap, read manifest → refuse when the
manifest's newest migration is newer than the code's (`update first`) →
compare manifest pubkey with the identity the password derives (mismatch =
another account; the user may still restore *data only*) → create an empty
database (`music_ai`, or a fresh name then swap) → `pg_restore -Fc
--no-owner --exit-on-error` → `db_init.apply_migrations` for deltas newer
than the dump → write the identity dir (the restore asks whether this
machine becomes the node: **identity is moved, never duplicated** — two
live nodes with one key confuse the DHT, relays and the support desk) →
start the backend → `_schema_migrations` and `identity_rule_v*` markers
are inside the dump, so the data-migration ledger is consistent.

### Verification (integration, real database)

`python -m backup selftest`: dump this node → restore into `music_ai_test`
→ compare row counts of every table outside `mb_*` / `lb_*` (`user_settings`
less the dump markers the restore removes) and the sha256 of the
manifest → drop the test database. Pure-logic tests
(`tests/test_backup_format.py`): KDF vector, chunk round-trip, truncated
stream, flipped header byte, wrong password — each must fail closed.

---

## Product B — share export / import (Phase 2)

"A dump another user can merge" already exists as a wire format: the sync
payload. The seed bundle (`backend/seed_export.py`, `backend/seed_import.py`)
is its file form — structural rows plus sealed analysis for a pick list,
imported through `desktop.sync_client.import_pushed`, the same
seal-verifying gate carry uses. Phase 2 generalises the pick list; it does
not invent a format.

- **Selection** = the carry gates: owned files or engaged artists
  (completed listens), or an explicit list of artists / albums from the UI.
  Never the whole phantom layer (3M tracks).
- **Content** = what `build_bundle` produces: structural rows the records
  need, then first-hand sealed records per sync category. Imported P2P
  rows are excluded (`_SIGNABLE_SRC`), local-only tables are excluded by
  design.
- **File** = `sautium-export-<date>.json.gz` (gzip JSON, the seed format)
  plus a detached signature by the node key over its sha256, so a recipient
  knows who packed it — the records inside carry their own seals anyway.
  Not encrypted: it is the data the node serves openly.
- **Import** = per category through `import_pushed` (as built, no
  classifier runs: the artists' `gender` — MusicBrainz's word alone since
  2026-12-10, the bio's never — and `is_vocalist` ride in their
  structural rows — see "Import = the gate" below). First-hand rows on the
  receiving node are never overwritten; the source label is
  `p2p:<sender pubkey>`. Size guard: refuse a file above the carry budget
  unless the user confirms.
- UI: Settings › Library › "Export for sharing…" (pick scope) and
  "Import enrichment…"; both report through the same SSE events.

Side benefits: offline transfer between two of one's own nodes, and
distribution of curated bundles (the seed bundle becomes one instance).

---

### Phase 2 as built (2026-09-14)

`backend/share.py`, the `export` / `import` subcommands of `python -m
backup`, the "Share enrichment with friends" section of the launcher's Backup & Restore tab
(desktop/backup_task.CliRun.export / plan_import / apply_import — the
launcher runs the CLI, as for backups). Departures from the sketch above:

- **JSON lines, not one JSON document.** An "everything I own" export of
  the master is 36.6k analysed tracks × ~46 KB ≈ 1.7 GB of segment
  bundles; a single document would have to be held whole on both ends.
  The file is gzip'd lines — header, structural sections in FK order
  (`batches` first, ≤500 rows per line), one line per pull-handler
  envelope (≤500 entities), a summary, then a trailer `{"end", "sha256",
  "signature"}`: the exporter's node key over the running digest of every
  byte above. **The signature is inside the file**, not detached: one
  thing to hand over, the same guarantee (who packed it, nothing cut or
  edited). Both ends stream; memory is one chunk. The file is
  `sautium-export-<node>-<date>.jsonl.gz`, `<node>` being the first 12 hex
  digits of the exporter's key.
- **Two passes on import.** A streamed import can take nothing back, so
  pass one reads the whole file — hash, trailer, header (format, version,
  identity rule), summary — and only a file that passes is applied in pass
  two. The launcher shows pass one's summary and the carry budget before
  asking; `import --dry-run` is the same step on the CLI.
- **One builder for the seed and the export.** `seed_export.structural_
  sections` / `envelope_chunks` are generators now; `build_bundle` (the
  seed) collects them into its dict, `share.export_file` streams them.
  Verified byte-identical against the previous code on the master.
  Structural means the album grain too: `album_genres` and
  `album_descriptions` ride in a file although they stay out of the sync
  contour — on the wire albums never travel by UUID, in a file they do,
  under their seal.
- **Full export, not first-hand only.** The sketch restricted the file to
  this node's own observations; Valerii's call (2026-09-14): "what I know"
  is more than "what I analysed" — the file carries every sealed record
  the node holds, own and received, each under its author's seal, exactly
  what the node serves on the network. The pull handlers are untouched;
  so a kind the owner withheld for a track (since 2026-12-13,
  `withheld_records`, P2P_NETWORK § Lyric vectors) is in no file either,
  nor a grid of a model other than the one a segment is of (since
  2026-12-21, `record_sig.SEGMENT_MODEL_UUID`, SYNC-SEAL-2).
  "Every sealed record" is the seed bundle's analysis categories —
  `segments` / `audio_features` / `instruments` (since 2026-11-10) /
  `track_mbids` per track (`seed_export.ANALYSIS_CATEGORIES`). Until 2026-09-19 the file also
  carried `artist_bios` / `artist_tags` / `similar_artists` per artist;
  that layer is node-local now (Last.fm's terms), and the format moved to
  v2 so a file that carried it is refused rather than half-read.
- **Two import modes.** Default: add what the file names — new artists,
  albums and tracks land as phantoms so their records attach (like the
  seed and a carry push). `--existing-only` (launcher: "Enrich only what I
  already have"): no artist, album or track row is created; link rows and
  records land only where every entity they reference already exists, the rest is
  dropped (`share.keep_existing`). The plan reports how much of the file
  is already here (`existing` / `named` per table), and with the streaming
  library switched off only this mode is offered.
- **Scope.** `--scope analysed` (every album with at least one track
  carrying sealed audio analysis here — own, seeded or synced: a
  streaming-only node owns nothing and may have listened to nothing, yet
  holds the seed's picks and what the network gave it, and that IS its
  enrichment — Valerii, 2026-09-14), `--scope engaged` (albums owned or
  with a completed listen — the carry gate; the CLI default), `--scope
  owned`, `--artist NAME` (name, uuid or a Latin alias; repeatable),
  `--album UUID`. Never the minted catalog itself. The launcher's dialog
  runs `export --plan` first and shows each scope's album count; an empty
  scope cannot be picked.
- **Its own folder.** Exports land in `EXPORT_DIR` — `./data/export` on
  Docker (bind mount), `<data_dir>/export` under the launcher — not beside
  the backups: a backup is for this node's return, an export is a file
  handed to someone else, and the weekly task prunes the backup folder by
  age. Each row in the launcher has a "Folder" button.
- **Import = the gate.** Structural sections through
  `seed_import.insert_structural` (ON CONFLICT DO NOTHING — a node keeps
  its own rows; since 2026-12-07 a tracklist slot takes the place of this
  node's track of its recording on an album with no copy here,
  `_take_places`), envelopes through `SyncClient._import_items` (seal
  verification, first-hand precedence — a receiving node's own records
  are never overwritten). Provenance is what the seals say: `imported`
  rows under the author's pubkey. The artists' `gender` (MusicBrainz's
  word, kept as the receiver's fallback until its own rows give one) and
  `is_vocalist` arrive as columns of their structural rows (`seed_export`), so the import
  runs no classifier — the sketch's post-import classifiers were never
  built. Since 2026-12-23 (SERVICES-1) the structural rows have a gate of
  their own, for the signature says who packed the file and never that it is
  right. An artist, album, track or genre whose id is not the one its name
  makes is left out with what names it, unless this node holds it already
  (`share._Names`); an album of two or three artists may be made with their
  names as one credit, as a scan reads a tag that joins them. Of a real
  library's file of 107 826 tracks 55 of 9 305 albums are left out, and no
  track, artist or genre; what made those 55 ids is not known: with the
  titles they carry, no artist's name in the file does, nor any joining of
  their own artists'. The plan counts what is left out (`left_out`), and the
  CLI and the launcher's question say it before the import. Music with a file here
  (`owned_files`) keeps this node's word: no credit and no tracklist row
  lands on its tracks and albums, no MBID on its artists nor on those its
  albums are credited to, the credit of another album names such an artist by
  an MBID only where it is bound to him here (`share._own_word_stands`), and
  a track merged into one with a file here brings it no credit
  (`seed_import._take_places`, which the seed's import takes too; the rest of
  the gate is the shared file's). A line is written up to 48 MiB, whole
  records, and read up to 128 and to 2 million values; a file holds 3 million
  structural rows at most, and a name past its column's 500 characters is not
  kept (`LINE_BYTES`, `LINE_MAX_BYTES`, `LINE_MAX_VALUES`, `ROWS_MAX`,
  `NAME_MAX`). Above the carry budget
  (`sync.carry_limit`) only with `--yes` / the launcher's confirm.

Acceptance run 2026-09-14: three artists exported from the Docker master
(55 albums, 447 tracks, 373 analysed, 12.5 MB) and imported on the
launcher stand through the gate — every album, track, artist, feature,
segment bundle and track_mbid present afterwards; a copy with one bio
record altered and the file re-signed with the exporter's own key passed
the outer check and lost exactly that record at the gate (16 of 17 bios);
the clean file then landed the 17th; a second import of the clean file
changed no row count.

## Product C — merge my own life data (Phase 3)

For the "two nodes, one person" case (laptop + desktop, or an old backup
after a rebuild): union, keyed so that a second import changes nothing.

| Table | Key | Rule |
|---|---|---|
| `listening_history` | `(track_id, started_at)` between two native rows; the start within 10 s (`play_stats.same_listen`) where one side is an imported Last.fm scrobble (`source='lastfm'`, since 2026-09-24) | insert missing rows only — except that a native completed listen replaces the imported record of the same listen; the other machine's `media_file_id` becomes this machine's file for the track, or NULL. Cards generated from imported listens are not merged but rebuilt |
| `local_play_stats` | — | **recompute** from history for every track the merge touched, never merge counters |
| `demo_plays` | `track_id` | the one full demo stream of a track is spent on whichever machine heard it first: insert missing, and an earlier `played_at` replaces a later one |
| `withheld_records` (since 2026-12-14, TERMS-1) | `(track_id, kind)` | what the owner withholds from serving — his word to a rightholder (TERMS.md clause 8) holds on the machine he moved to: insert missing, a row here keeps its own note and time; one naming a track this node does not know waits for it. His acceptance of the network's terms (`terms_accepted`) is never merged: a node set up anew asks for them again (the owner's answers of 2026-12-14) |
| `listening_sessions`, `session_tracks` | session uuid | insert missing **closed** sessions whose tracks are all known here (an open one is the other machine's live queue; a partial card would never complete). A session both machines hold, which a Play from Listening history went on with on either (since 2026-12-20, B-503), becomes the **union**: every span it was the live queue (`live_spans`), the first start, the last end, this node's slots as they are and the other's besides after them (`sessions.grown_snapshot`: a track held twice is two slots), the stop of the later listen — the other's, none if it was heard out, where it ended later — and a mix's name where this one's is the placeholder. A session held whole here (its spans and every slot) is left as it is, so a second merge changes nothing; one whose added slots name a track this node does not know waits whole, and one that is the live queue here waits for a merge after its archive (its row is the one writer's, never held by the merge's transaction) |
| `friends`, `friend_rights`, `friend_grants` | friend pubkey | insert missing; rights = union; blocked on either side = blocked; a friend who rotated is one row under the newer key; a `pending:<invite>` row binds when the other side has the key — one bound to a key's fingerprint (a long code, an accepted invite; 2026-11-07) only to the key it names — and, waiting on both sides, takes the fingerprint the backup's names when it names none |
| `p2p_messages` | `message_uuid` | insert missing (already the dedup key), with a received message's sender signature and the time it signed |
| `chat_sessions`, `chat_messages` | session `created_at`, message `(created_at, role)` | insert missing, how each reply ended with it — the tables have no uuid; the agent session ids (`claude_session_id`, `codex_thread_id`) stay behind, they name a session on the other machine |
| `invite_tokens`, `sent_invites` | token uuid, the invite's id | insert missing; revoked on either side = revoked (tokens are parents of `friends.source_token_id`); taken on either side = taken; a sent invite from before invite ids (2026-11-07) is left behind — it matches no acceptance |
| `friend_requests` | the adder's code | insert missing; the later add's time; dismissed on either side = dismissed; the later answer holds; one under a code another key's request holds keeps this node's; one a merged contact holds is answered (2026-11-07) |
| `gear_brands`, `gear_models`, `user_gear`, `gear_pair_notes` | deterministic ids | insert missing (the catalogue rows the chain needs come along; a model already here keeps its own research) |
| `user_profile` | the one row | fields empty here fill in |
| `p2p_identities`, `p2p_node_bans` | pubkey, `(pubkey, addr)` | insert missing; a ban on either side is a ban |
| `p2p_witness` (since 2026-11-02, migration 044) | `(subject, cert_sig, channel)` | insert missing, never the dump's `id`; nothing else — a witness record is evidence, which the database never lets change or go (its guard refuses UPDATE of a sighting, DELETE and TRUNCATE), so of two records of one sighting the one here stays, even when the other machine's is earlier. As the recorder would, it takes no row of a key refused here (a ban row, or a proof that failed here), none delivered by such a key (since 2026-11-09), none of this node's own or retired keys, and a row the other machine had not signed yet only from a backup written under the current key (signed here, it must be by the key that saw it). A backup written before the table existed merges it as empty |
| `hqp_ab_sittings`, `hqp_ab_duels` (since 2026-11-17, AB-1), `hqp_ab_slips` (since 2026-11-24, AB-2) | `(the HQPlayer's row, started_at)`, duel and slip `(sitting, n)` | the person's comparisons by ear: insert missing ended sittings with their duels and slips, under this node's row of the same HQPlayer — the one reporting the same name and product (`hqp_name`, `product`), else the same label; `hqp_endpoints` is read for that mapping and never merged; a sitting whose HQPlayer has no row here waits (counted), one still going stays behind, a merged one owes no put-back |
| `user_settings` | key | **allowlist only** (`life_merge.SETTINGS_ALLOWLIST`, inside the restore's `PERSON_SETTINGS`: phantom layer, sync switches and budgets, gate mode, the background enrichment switch, the lyrics-for-the-whole-library switch (since 2026-12-12, LYRICS-2), the wait after the music (`enrichment.after_music_min`, since 2026-12-12, LISTEN-YIELD-2), scrobbling, album sort, language, diagnostics); a key set here wins; never machine state or machine-specific keys (`hqplayer.host`, ports, paths, `sync.last_at`, secrets) |
| identity `previous/` | pubkey | union of rotation records (the notice, certificate and proof of each retired identity the backup lists and this node does not) |

Input = a Product-A file of one's own (same account: the manifest pubkey
matches or is a `previous/` key, and since 2026-11-26 the seed the node
holds of that key unwraps it — no password). Enrichment inside
such a file is not merged this way — it goes through Product B's gate like
anyone else's.

### Phase 3 as built (2026-09-14)

`backend/life_merge.py`, `python -m backup merge <file.sbk> [--dry-run]`,
and "Merge from backup…" in the launcher's Backup & Restore tab (the same
CLI, `desktop/backup_task.CliRun.merge`). Departures from the sketch, each
for a reason found while building:

- **Sessions are not derivable from history.** `listening_history` has no
  session column; a session is a queue snapshot with an origin, a card and
  positions. So sessions merge by their uuid like everything else (since
  2026-12-20 a session two machines both went on with unions its spans and
  slots, B-503: either order gives the same spans, ends, stop and slots,
  each machine keeping its own order and the other's slots after them), and only
  `local_play_stats` is recomputed. Recomputing is also the *right* thing:
  measured on the master, the incrementally kept counters had drifted from
  the history they summarise (567 of 2,205 tracks carried a skip's seconds
  as listening time — the first row for a track being a skip landed in the
  INSERT branch of the upsert). The tracker now runs the same statement
  (`backend/play_stats.PLAY_STATS_SQL`) after every listen, and a one-time
  startup step (`db_migrate`, marker `play_stats_derived_v1`) re-derives
  the rows every node already has, so the stats are a function of the
  history everywhere, and two histories merged in either order give one
  answer.
- **A scratch schema inside the live database, no scratch database.**
  PostgreSQL cannot query across databases, and a plaintext dump on disk
  is what the format forbids. The dump member streams once through
  `pg_restore --data-only -t <life tables> -f -` — pg_restore selects the
  life tables (`life_merge.LIFE_TABLES`, 23 since `friend_requests` joined
  on 2026-11-07) out of a non-seekable stream in one pass (3.3 GB in ~20 s
  on the master) — and the `COPY … FROM stdin` blocks of the script it
  emits are parsed and COPY'd into `_merge.<table>` (`LIKE public.<table>
  INCLUDING DEFAULTS`, dump-only columns added as text). The keyed inserts
  run in the same transaction; `--dry-run` is that transaction rolled back,
  reporting the same counts. A crash leaves nothing behind: the schema was
  never committed.
- **Unknown tracks wait.** A listen or a session naming a track this node
  has never seen (a phantom listened to on the other machine) is neither
  inserted under a foreign FK nor invented structurally — the merge reports
  it as waiting, and the next merge of the same file lands it once the
  track has arrived (sync, or a share import). Keyed idempotence makes
  "merge again later" free.
- **Concurrency.** The backend keeps serving: the merge adds rows and
  recomputes stats from history, so a listen recorded during the merge is
  not lost and not double counted — both writers derive, neither
  increments. Since 2026-09-24 it also lets a native record replace the
  imported Last.fm record of the same listen and rebuilds the cards
  generated from imported listens (`rebuild_imported_sessions`); every
  writer that reconciles listens against each other — the Last.fm import,
  the scrobble canon, this merge — holds one transaction-scoped advisory
  lock (`play_stats.LISTENS_LOCK_KEY`). A backup written before that date
  has its naive listen starts repaired in the scratch copy before anything
  is matched (`repair_naive_listen_times`).

The Last.fm case has its own acceptance test (`tests/test_same_listen.py`,
2026-09-24): two nodes that imported one Last.fm history merge to one
listen per scrobble.

Acceptance run 2026-09-14 (`tests/test_life_merge.py`, two databases built
from the migrations on the container's cluster): clones with divergent
histories, sessions, friends, messages, chats, gear, settings and identity
rows merged to the union in either order; `local_play_stats` identical on
both for every shared track and equal to what one history gives; the open
session and the session naming an unknown track stayed out (reported as
waiting); the machine-specific settings stayed out; a second merge of the
same file added nothing; another identity's file was refused before a row
was read. A dry run of the master's own latest backup into the master
loaded 3,894 listens, 657 sessions, 5,729 session tracks and the rest in
~20 s and found nothing new.

## Phase 1 as built (2026-09-13)

The format and the drivers live in **`desktop/node_backup.py`** — shared by
the launcher (its own process restores) and the backend (which imports it
the way `db_migrate` imports `db_init`), not in `backend/backup.py` as
sketched; that module is the node binding (the job and the CLI; the Web
UI's "Back up now" is `backend/backup_job.py` + `routers/backup.py`, since
2026-11-19 — between 2026-09-14 and then it had no Web UI surface). Departures
from the sketch above, each for a reason found while building:

- **AEAD with associated data, not SecretBox.** The header must be
  authenticated as AAD, and `nacl.secret.SecretBox` has no AAD slot. The
  chunks use libsodium's XChaCha20-Poly1305 (`nacl.bindings.
  crypto_aead_xchacha20poly1305_ietf_*`, 24-byte nonce = 16-byte random
  prefix ‖ u64 counter) with the sha256 of the header bytes as AAD on
  **every** chunk, so an edited header fails the first chunk. The wrapped
  data key is the same AEAD under the KEK with the identity fields
  (username, pubkey) as AAD. (v1's KDF parameters were pinned, so a header
  could not ask for a 16 GiB derivation; v2 has no KDF to pin — its HKDF is
  microseconds.)
- **Framed members, not a tar.** A tar header carries the member size up
  front; pg_dump's size is unknown until it exits, and spooling it would be
  the plaintext temp file the design forbids. Each chunk's plaintext is one
  record — `MEMBER_START {name}`, `DATA`, `MEMBER_END {size, sha256}`,
  `END` — so the stream is written and read strictly sequentially, member
  digests are verified as they pass, and a file cut short fails as
  "truncated" because `END` is authenticated plaintext the reader insists
  on. Member order: `manifest.json`, `db.dump`, `identity/…`.
- **One snapshot for counts and dump.** The manifest's per-table row counts
  are taken in a `REPEATABLE READ` transaction that exports its snapshot
  (`pg_export_snapshot`), and `pg_dump --snapshot=<id>` dumps that same
  snapshot — so a restore is checked against the counts exactly, on a node
  that keeps writing (listens, sync imports) throughout. The count's read
  locks are given back before `pg_dump` starts, the snapshot kept (a
  savepoint rolled back, since 2026-12-25): the session waits for a process
  from there on, a wait PostgreSQL does not see, and a table it held closed a
  ring no deadlock check found (B-645) — it for `pg_dump`, `pg_dump` for a
  load's `DROP TABLE`, the load for it.
- **A backup and a change of a table's place never meet at a table** (since
  2026-12-25, BACKUP-LOAD-1, B-645). `pg_dump` holds a read lock on every
  table to its end, so a `DROP`, a `TRUNCATE` or an `ALTER` asked beside it
  waits as long, and everyone who comes to read that table waits behind it.
  A backup holds one advisory lock shared, from before its snapshot to its end
  (`node_backup.TABLES_LOCK_KEY`); who changes a table's place takes it alone,
  as the first statement of the transaction that does it, with no table asked
  for (`node_backup.take_tables`): a load of either dump, a table at a time
  (`dump_common.change_place`), and each file of the migration runner. A load
  waits with the old table whole and in use, its new one beside it, and its
  row says so; the node's stop ends the wait
  (`db_pool.WaitedPool.waits_in_server`), as it ends one for anybody else who
  reads the table (DUMP-ROOM-1). A Delete of a database does not wait for a
  backup: it is refused with the reason (`dump_common.empty_tables`). The
  tables a load fills beside its own (`node_backup.WORKING_TABLE_LIKES`) are
  in no backup: neither read, nor locked, nor carried.
- **`mb_*` and `lb_*` data are excluded** (`--exclude-table-data`, each
  table by name; `library_left_out`, which a scan makes again, with them since
  2026-12-23), the slice ledgers and caches included: MusicBrainz facts
  and ListenBrainz counts are network-replicated, the loaders / slice cycles
  refill them, and a ledger over tables that came back empty would keep
  every name closed against rows that are gone. Two tables of the prefix
  ride (`node_backup.RIDING_TABLES`): `mb_refuted_bindings`, the node's
  own verdict from MusicBrainz's answers, and `mb_link_attribute_type`, the
  vocal attribute tree only the migrations write (since 2026-12-10, VOICE-BUILD: no
  dump load nor slice brings it, and a restore runs no migration again). The manifest records which tables were
  excluded, the server version, the extensions and the database's locale
  settings. The restore makes the database with the locale this machine's
  own is made with, never the dump's (since 2026-12-22, KS-4:
  `db_init.node_locale` — the launcher's on its cluster, the server's own on
  Docker's; until then a launcher's backup brought LC_CTYPE C to a Docker
  node, where pg_trgm then saw no letter outside ASCII); its indexes are
  built by the restore anyway. The dump's locale is read for one thing: a
  database made under LC_CTYPE C and restored into one with letters has the
  canon's fuzzy decisions made again once (`letters_given`,
  `node_backup.fit_to_machine`).
- **Identity: the seed is never in the file, at any depth.**
  `node_ed25519.key` / `.pub` and the TLS pair are excluded from the live
  dir *and* from `previous/` archives. Since format v2 (2026-11-26) the
  seed is the file's key: the identity is brought first (its identity file,
  or the account made with the same pair), and a restore never derives or
  writes a key. A rotation archive's private keys stay where they are — a
  backup of a retired key opens only on a node that keeps that key in its
  archive. Neither `account.json` nor `.api_secret` is a member since v2.
  An identity member is one of the names the folder holds
  (`node_backup.identity_member`, 2026-11-03): its three files and those of
  each `previous/<rotated at>-<key prefix>/`, exact strings on every
  platform; a restore or a merge reads no other name (a member that is none
  is a damaged file).
- **Restore is staged and reversible.** The dump lands in
  `<db>__restore`; only a complete, migrated restore is swapped in.
  Before it is made, its room is asked (since 2026-12-23, OWNER-DATA-1 E8):
  what the backup's tables take on a disk (the manifest's `database.bytes`), a
  fifth more and 1 GB, against what is free where the server keeps its
  databases, a cut restore's leftover counted as free. A backup made before
  names no size: it is refused only where its own bytes would not fit, and
  about 3.4 times them, the master's own measure, is a warning in the log. The
  swap is the last act — the identity folder
  is filled in before it — and a cut between its renames is settled by the
  node's next start (`node_backup.settle_swap`, since the same day, E6): the
  restored database carries a mark from the moment it is whole, so a start that
  finds no database of the node's name puts a whole one in its place, else the
  one renamed away goes back, before a launcher makes an empty one or the
  Docker backend waits for one. Its answer says which it was: a set-up's
  backup is offered again after a swap undone or not begun, never after one
  that was finished (`restore_pending`). A restore run again by hand puts back the one
  renamed away first, so it is the one kept. Since 2026-12-25 (B-596) a Docker
  node says a settled restore on the page too, in the launcher's words
  (`restore.settled`, a report among the notices, kept in the database that was
  put in place and never brought by a backup), and the copy a restore cut
  before the swap left beside the node's database goes at the next start of
  either kind of node, no longer at the next restore: only one that says it is
  a restore's (it does from the moment it is made), while no restore is at work
  (each holds an advisory lock, shared, for as long as it runs) and nobody is
  connected to it. One left by 0.3.21 or older says nothing, and stays until
  the next restore, unless it was whole already: that one says so, and goes.
  Its index builds — the longest step — run in `pg_restore`'s own session
  at the memory and the parallel workers the machine carries
  (`machine_tier.restore_build`, since 2026-11-29: 2 GB and three workers
  from 12 GiB up) — never less than the server gives every session — where
  a build of that size starts on the server: a parallel HNSW build takes
  its whole graph of shared memory at its start (in a container, `/dev/shm`
  — `PG_SHM_SIZE`), so the restore first sets that session and builds an
  index under it on an empty table, in a transaction it rolls back, and at
  any refusal of the server's keeps the server's own settings. It says
  what it does as it does it (since 2026-11-30, CONSOLE-WORDS-1): before
  its first byte, up to how many minutes it may take on that machine
  (`machine_tier.restore_minutes`, by the memory row and the file's size)
  and not to stop it; the data's counter ends at its total; then every item
  `pg_restore --verbose` starts after the data — keys, indexes, triggers,
  references — by its kind, its number among the items of that kind in the
  dump's own table of contents (`pg_restore -l`, fed the stream's head
  beside the restore) and the time since the start, an event a line. The
  terminal and the launcher's row read the one driver. A
  database holding own data (a row of any table of
  `node_backup.OWN_DATA_TABLES`; every table of the schema is there or named
  in `tests/test_own_data_db.py` with why a node can lose it) is
  replaced only on an explicit confirm / `--replace` and is kept as
  `<db>__previous` (one copy; the next restore drops the older one); a
  fresh database (schema, seed, settings only) is dropped. Other sessions
  on the target are terminated at the swap; the backend must be stopped
  first (the CLI refuses when it sees them, `--yes` overrides). The
  restore runs as the app role with `--no-owner --no-privileges
  --no-comments --exit-on-error`, extensions pre-created by the admin role
  (the launcher's `sautium` is not a superuser; `COMMENT ON EXTENSION`
  would otherwise abort it). Newer migrations apply via `db_init.
  apply_migrations` before the swap; a dump from **newer** code (an
  unknown `NNN_*.sql`, or a higher `identity_rule_v*`) is refused with
  "update first".
- **One restore of a database at a time (since 2026-12-26, DATA-LOWS-2,
  B-634).** Two fill one copy, and a second's first act was to drop it, so
  the first one failed; begun amid the first one's swap it did all its work
  and failed on the name. A restore holds its place by the session it does
  its maintenance in (`node_backup.hold_restore`: an advisory lock named by
  the database, asked for and never waited for), so a second one, whichever
  way it began, is refused at once with nothing touched, and one that was
  killed leaves none. The launcher's window asks for the place before it
  stops P2P and the backend: a restore refused there, by another one's place,
  by a server that is away or by its password, leaves the node running. A
  set-up that failed takes the place before it stops the server
  (`desktop/restore.stop_server`), so it never stops one that another restore
  works on. What
  the server says at a restore's first sessions is said in the program's
  words since the same day (`PgTarget.reach`, B-596); its own go to the log.
- **No identity move (since 2026-11-26).** A restore never changes the
  node's identity: `write_identity` writes only from a backup of the
  node's live key, only what its folder lacks — this key's certificate and
  proof where it holds none of this key (a document of another key moved
  aside by `node_identity.write_identity_document`), and the retired
  identities the backup lists and the node does not
  (`node_backup.merge_archive`, the merge's union). The node's
  `node_info.json`, its documents of this key and its `.api_secret` stay. A
  backup of a retired key restores the database alone. (Until then a
  restore moved a different live identity to `replaced-<time>/` and
  re-derived the key from the pair that opened the file.)
- **What a restore leaves behind (since 2026-11-28, RESTORE-FIT-1).** One
  step of the restore (`node_backup.fit_to_machine`), on the staged
  database before the swap, makes it read as the machine it lands on, and
  its outcome says so (the CLI prints it, the launcher shows it):
  - **The dumps.** Each dump's completion marker (`musicbrainz.db_version`,
    `listenbrainz.db_version`) is removed, the record of a load that was
    under way (`node_backup.DUMP_LOADING`) — its tables never ride —, the
    version whose archive was no good on that machine
    (`node_backup.DUMP_REFUSED`) and the word that a person stopped a download
    there (`node_backup.DUMP_STOPPED`, since 2026-12-26), with
    "the MusicBrainz dump was not in the backup; load it again here"
    (ListenBrainz alike). A marker left over empty tables would read every
    canonized artist as covered the moment one slice landed. A node that
    took slices instead is told they are asked again of the network.
  - **The machine.** Its id is a file in the node's own folder
    (`machine.json`: the launcher's local data folder — never the roaming
    config folder a domain profile carries to another PC —, a Docker node's
    `/app/data`), so it outlives a dropped database and a recreated
    container and leaves with no identity file and no backup; the manifest
    records it. Onto
    the **same** machine the settings come back as backed up. Onto
    **another** — or from a backup that names none — every setting of
    `node_backup.MACHINE_SETTINGS` (the AI models and whether they stay in
    memory, analysis re-derived and
    instruments, the output and the HQPlayer pick, the dumps' auto-update,
    the birth preset and its trail, the load, the reachability, the agents'
    states) is the replaced database's own row, or none so that machine's
    defaults and profile answer; the birth preset's step follows the
    replaced database (a node with no database yet applies its own preset
    at the next start), and so do the host agent's answers (`host_requests`,
    the update offered). The person's choices (`PERSON_SETTINGS`: the
    library's taste, sharing, the switches) travel; a test holds every
    default in one class.
  - **The HQPlayers.** Onto another machine the registry rows at a name
    every machine gives itself (loopback, the Docker host) — the backup's
    machine's own HQPlayer, which on this machine would read as this one's —
    lose their address: kept with their library, measurements and
    comparisons, offered by no picker and dialled by nothing — but for one
    the replaced database met at that name with the same name, product and
    hardware: this machine's own HQPlayer (a backup that named no machine,
    restored on the machine that made it), which stays as it is. A row at a
    LAN address keeps it (it names the same box from every machine on the
    LAN). The outcome asks for a new pick when no pick of this machine's
    stayed; a pick of the old machine's HQPlayer at its LAN address is a new
    row, its measurements left on the old one.
- **Docker → launcher (and back) works on the same identity.** Since v2
  the file opens on any machine that holds the identity's key: bring the
  identity first (its identity file, or the account made with the same
  pair), then restore — the fresh cluster gets the dump under its own
  database name and owner and the identity folder what it lacks of it — the new node IS the old one
  (stop the old node first: two live nodes on one key confuse the DHT, the
  relays and the support desk). What travels: the whole catalog, the
  sealed enrichment, listens, friends, chat, the person's settings. What
  does not: the `mb_*` and `lb_*` layers (re-load the dumps or let slices
  fill them), the machine's settings (the new machine keeps its own: the
  output is picked again there), and file paths are the native ones the Docker node stored
  (`X:/Music/...`), so the same machine finds its files at once and another
  machine needs a rescan. The database is created with this machine's
  locale, whichever the dump's was.
- **Playback wins, across processes — over the weekly task.** pg_dump runs
  at below-normal priority and the writer loop of `backup create` pauses
  while HQPlayer plays on this machine (since 2026-11-28 the node's one
  switch, `load_meter.listening`; before, any output playing). Since
  2026-12-25 it waits out music that plays already before it takes a lock, a
  snapshot or a name for its file; music that begins later finds it holding
  its snapshot, and a load's next table waits with it. A backup a
  person starts runs at once, beside the music (the owner's decision of
  2026-12-01, B-214): `backup create --now` — the Web UI's "Back up now"
  and the launcher's "Create backup…" pass it, a hand-run CLI says it, and
  the line a paused run prints names it; with no flag, the weekly task's
  contract, it waits. A person's backup that comes while the weekly one
  waits takes its place (the design session's answer, 2026-12-01, B-244):
  it cancels that one's wait (`pg_cancel_backend` on the session that holds
  the making's lock and calls itself paused, which it does before it says so,
  since 2026-12-25) under a lock of its own held to its end
  (`SUPERSEDE_LOCK_KEY`), which the wait's own statement reads first, for the
  server drops a cancel that comes before the statement (B-650); the
  weekly maker — at its wait, or at its next read should the music have
  stopped meanwhile — removes its part, lets the making's lock go, waits for
  the person's backup to end and names its file as its own result, which
  stands for the week (the weekly script uploads the newest file); should
  that one end with no file, the weekly one is made after all. Both results
  say so. A second person's backup meanwhile, or one beside a maker that is
  not waiting, is refused as before. Since 2026-09-14 the job never runs
  inside the backend, so the signal crosses through PostgreSQL: the backend holds a
  session advisory lock (`load_meter.PLAYBACK_LOCK_KEY`, `PlaybackSignal`,
  moved at the switch's edge since 2026-11-28 — on every load meter sample
  before) while the switch is on, and the job's dedicated session waits on
  it, shared, between reads (`PlaybackHold`) — `pg_advisory_xact_lock_shared`,
  one statement a read (autocommit: the lock goes with it, since 2026-12-01),
  blocks in the server until the holder releases, an event rather than a
  poll, and a backend that dies takes the lock with it, so no stale flag
  can ever hang a backup. A Cancel ends that wait whenever it comes, before
  the wait too (next item). pg_dump keeps its snapshot across the pause.
- **A Cancel ends the backup whatever it waits for** (since 2026-12-25,
  B-645). `node_backup.CancelToken` holds the flag the writer reads between
  blocks and the calls that end the step under way: `pg_dump` is killed, and
  the job's sessions in the database — the snapshot's and `pg_dump`'s, which
  carry a name of that one job — are ended there, for a client killed while
  its session waits for a lock leaves the session waiting. The hold's waits
  (`PlaybackHold`: for the music, for the other maker) hear the Cancel
  themselves: `load_meter.LockSession` waits for the server's answer and for
  a word that stays said (`StopWord`), together, and ends its session in the
  server afterwards. Until then a Cancel said between "paused" and the wait
  found no statement to end, and the backup stood until the music ended
  (B-650). The playback signal and the launcher's follower of it wait the
  same way for their own stop. The node's stop is the same Cancel, and waits
  for the job's end (`backup_job`), as the launcher's does for the jobs it
  runs. A Ctrl-C in a backup made by hand ends its sessions the same way
  (DUMP-ROOM-1): one that came in the wait for the music left the making's
  lock held until the music ended, and every backup of the node refused.
- **Launcher and CLI only — no Web UI (2026-09-14; a Web UI "Back up now"
  again since 2026-11-19, below).** A browser cannot
  receive a 3 GB file and the password that then keyed it belonged where
  the file lands, so the Settings › Library card and `/api/settings/backup*`
  were removed. (Since 2026-11-19 the Web UI makes one again — "Back up now",
  `backend/backup_job.py`, the file kept on the node and no route serving
  it; since 2026-11-26 with no password and no step-up.) The launcher's Settings & Tools › Backup & Restore › "Create backup…" runs
  the very CLI a Docker node's weekly task runs (`desktop/backup_task.py`
  spawns `python -m backup create --now --progress-json --cancel-on-stdin` — no
  password since 2026-11-26 — on the backend interpreter with
  `service_manager.backend_env()`), shows its JSON events in the action's
  own row — the button that started the job turns into its red Cancel, a
  progress line and a thin bar appear beneath the section and the result
  line stays (the launcher's scan button is the pattern; the window stays
  open, the launcher's progress line mirrors it) and cancels through the
  child's stdin — a quit mid-backup cancels too, so no half file is left.
  Backup, export and import are independent jobs and may overlap (pg_dump
  reads a snapshot, the export reads, the import writes through the gate);
  only a restore needs the field clear, and its button waits for them. The child never spawns git: `updater.current_commit`
  reads `.git/HEAD` by hand, after a launcher-spawned CLI hung forever in
  `git rev-parse` on Windows (git's own child held the pipes past
  `run()`'s timeout). `python -m backup` itself runs on either
  interpreter: under the launcher it loads `<data_dir>/backend.env` into
  its environment before `config` builds Settings
  (`config_manager.bootstrap_launcher_env`, the command's own run alone:
  the backend imports the module with its parent's environment), so the
  DSN, identity dir, `BACKUP_DIR=<data_dir>/backup` and `PG_BIN=pgsql/bin`
  are the backend's own. Outside a container with no such file it refuses
  and names the file (since 2026-12-14, B-432): `config`'s default
  database is a Docker node's on a host that runs one beside the launcher,
  and the command used to act there without a word. In launcher mode `pg_target()`
  adds the cluster's `postgres` role as the admin a restore needs. The
  embedded Windows interpreter (`python312/`) ignores the current directory
  and PYTHONPATH (`python312._pth`), so the launcher provisions
  `Lib/site-packages/sautium-project.pth` with `backend/` and the project
  root (`python_env.ensure_project_pth`, every start; since 2026-12-26 on a
  Mac too, in its own `runtime`, where a command typed by hand had no
  PYTHONPATH and ended on "No module named 'desktop'") — which is also what
  makes the backend's own `desktop.*` imports explicit there instead of a
  side effect of `routers/sync.py`.
- **The weekly task's contract** (the maintainer's own scheduled script):
  `docker exec sautium-backend python -m backup create` — no password and
  no credential from the environment since 2026-11-26 (the file is keyed on
  the node's own seed; before, `--password-env P2P_PASSWORD`) —, the file
  under `/app/data/backup` (bind mount `./data/backup`) with the `.sbk`
  suffix, a non-zero exit on any failure, and a terminal counter whose
  `counting…` / `dumping…` / `identity…` lines the script's log filter
  strips. It waits while HQPlayer plays on this machine (no `--now`), and a
  person's backup that comes meanwhile takes its place: its result is then
  that backup's file (B-244).
  Changing any of it means changing that script.
- **Docker needs the PG 18 client.** jammy's `postgresql-client` is 14 and
  refuses an 18 server; both Dockerfiles install `postgresql-client-18`
  from PGDG and pin `PG_BIN=/usr/lib/postgresql/18/bin`. The launcher
  passes its `pgsql/bin` as `PG_BIN` in `backend.env`, and
  `BACKUP_DIR=<data_dir>/backup`; Docker mounts `./data/backup`.
- **Anonymous identities back up like any other** (since 2026-11-26,
  SEC-S5 §16; until then refused, the key being a password nobody had
  seen): the KEK is the seed's, and the identity file opens the backup on
  another machine. A node whose key is still being made, or that has no
  identity, refuses with words that say so (`node_backup.live_seed`).

Entry points: launcher Settings & Tools › Backup & Restore › "Create backup…" and
"Restore from backup…", the wizard's identity step ("Restore from a
backup…", the restore runs after `full_init`); `python -m backup
create|inspect|restore|selftest` in the container (`docker compose run
--rm --no-deps backend python -m backup restore /app/data/backup/<file>
[--db music_ai_test] [--replace]` — `--identity` went with v2: the identity
folder is completed always, from its own key's backup alone) or on the launcher's
interpreter (`python312\python.exe -m backup …` from `backend/`, a Mac's
`~/.local/share/Sautium/runtime/bin/python3 -m backup …` since 2026-12-26).
Tests: `tests/test_node_backup.py` (the seed's HKDF key, round trip,
manifest-first, another identity's backup refused before any unwrap, a
retired seed, a v1 file refused with its words, edited header, flipped
byte, truncation at four points, reorder / duplicate / drop, trailing
bytes, compatibility refusals, identity file selection — `account.json`
never a member —, the identity folder completed from its own key's backup
alone, the archive union) and `tests/test_backup_cli.py` (the JSON event lines,
the terminal counter's words, stdin cancel, the env-file bootstrap, the
launcher helpers); the database half is `python -m backup selftest`.

## Code layout

- `desktop/node_backup.py` — format v2: the seed's KEK and the seeds a node
  holds (`backup_kek`, `seeds_held`), envelope, chunked AEAD, member
  framing (writer / reader), `pg_dump` / `pg_restore` drivers,
  `restore_database`, `write_identity`, the rotation-archive union
  (`merge_archive`), `selftest` (a throwaway seed).
- `backend/backup.py` — the node binding and the ONE "make a backup": the
  `python -m backup` CLI (`create`, `inspect`, `restore`, `selftest`,
  `export`, `import`, `merge`) on
  either interpreter (backend.env bootstrap under the launcher), the node's
  seed from `p2p_identity.load_signing_key` (no password since 2026-11-26), the playback signal
  (`PlaybackSignal` held by the backend, `PlaybackHold` waited on by the
  job), `--progress-json` / `--cancel-on-stdin` for the launcher.
- `desktop/backup_task.py` — the launcher's "Create backup…", "Merge from
  backup…", "Export enrichment…", "Import enrichment…": runs that CLI on
  the backend interpreter with `service_manager.backend_env()`, streams its
  events into the action's row, cancels via stdin; `latest_backup()` for
  the status line.
- `desktop/restore.py` — launcher restore flow (`restore_launcher_node`:
  database, migrations, identity) and the `RestoreDialog` used by
  Settings & Tools › Backup & Restore and the wizard; `desktop/launcher.py` stops and
  restarts the services around it.
- `desktop/settings.py` — the Settings & Tools dialog: General (ports) and
  Backup & Restore (node backup status line, "Create backup…" / "Cancel
  backup", "Restore from backup…"; "Merge from backup…"; the share export /
  import; "Export identity…" / "Import identity…", the identity file of
  `desktop/identity_file.py` since 2026-11-26), `ExportDialog`, `IdentityExportDialog`, `IdentityImportDialog`.
- `backend/main.py` — wires `PlaybackSignal` to the load meter's samples.
- `backend/backup_job.py` + `backend/routers/backup.py` — the Web UI's "Back
  up now" (since 2026-11-19): `POST /api/backup` starts the CLI as the
  backend's child, `GET` its state and the folder's files, `/cancel`,
  `/keep-newest`; no route serves a backup file (corrected 2026-12-05: this
  list said "no router, no Web UI").
- `backend/share.py` — Product B: the JSON-lines file (writer, reader,
  signed trailer), scope selection, `export_file`, `plan_import`,
  `apply_import` (default / `existing_only`); `python -m backup
  export|import [--existing-only]` in backend/backup.py.
- `backend/seed_export.py` / `seed_import.py` — the shared section and
  envelope generators and the structural importer; the seed bundle is one
  caller of them.
- `backend/life_merge.py` — Product C: the same-account rule, the
  pg_restore script → scratch schema loader, the keyed union
  (`merge_life`), `merge_backup` (opened by the seeds the node holds; the
  rotation-archive union is `node_backup.merge_archive`); `python -m
  backup merge [--dry-run]` in backend/backup.py.
- `backend/play_stats.py` — `local_play_stats` as a function of
  `listening_history`: the one statement the tracker and the merge share.
- Docker image: `postgresql-client-18` from PGDG, `PG_BIN` pinned; launcher:
  `pgsql/bin` on `PG_BIN`, `BACKUP_DIR=<data_dir>/backup` in `backend.env`.

## Phases and acceptance

1. **Backup + restore.** Done when a backup of the master restores into a
   fresh `music_ai_test` with identical row counts for every non-`mb_*`
   table, the node starts on it, the identity matches, newer migrations
   apply, and the format tests fail closed on tamper / wrong password.
   **Built and verified 2026-09-13** — `python -m backup selftest` on the
   master: dump 3.30 GB (11 GB live, 78 own tables) in ~5 min, restore into
   `music_ai_test` in 418 s (the HNSW index build is most of it), 78/78 row
   counts identical, `db_migrate.apply_pending()` on the restored database a
   no-op, 313 indexes like the live one. Re-run after the 2026-09-14
   refactor (launcher + CLI only): dump 3,300 MB in 293 s, restore 413 s,
   78/78 again; the same CLI on the launcher's python312 with
   `pgsql\bin\pg_dump.exe` wrote the 3.3 GB file against the Docker
   database in ~7 min, and the weekly `backup.sh` ran end to end. Tk flows
   (launcher Settings & Tools › Backup & Restore, wizard) are written, not yet run on
   the stand.
2. **Share export + import.** Done when an export from the Docker node
   imports on the launcher stand through the gate with the expected
   counts, a re-import changes nothing, and a tampered record is refused.
   **Built and verified 2026-09-14** — see § "Phase 2 as built".
3. **Own life-data merge.** Done when two clones with divergent listening
   histories merge to the union in either order, and `local_play_stats`
   recomputes to the same numbers as a single history would give.
   **Built and verified 2026-09-14** — see § "Phase 3 as built".

## Open questions

- Scheduling: manual button first. A "backup is older than N days" reminder
  in the launcher's Backup & Restore tab is cheap; automatic backups to a
  folder are a later switch.
- Recovery key: a second wrapped copy of the data key under a printed
  random key, for users who would rather not tie backups to the identity's
  key alone. The format leaves room (a list of wrapped keys); UI later.
- `covers` (471 MB of art in the database) stays in the dump for now;
  moving art to files is a separate question.
- Restore into a node that already has data replaces it, and only on an
  explicit confirm / `--replace` (the old database is kept as
  `<db>__previous`); adding to it instead is Product C (built). A merge
  from a *different* account's backup (the same person under two names
  without a rotation record) is refused today; a "listens and preferences
  only" mode for that case is a possible follow-up.

## Key modules

- `backend/backup_job.py` + `backend/routers/backup.py` — "Back up now" in the Web UI: the backup CLI as a child of the backend, no password and no step-up (the file is keyed on the node's own seed, since 2026-11-26), the file kept on the node — no route serves it
- `desktop/node_backup.py` — Node backup format v2 (`.sbk`: KEK = HKDF-SHA256 of the identity's seed, bound to its public key — whoever holds the seed opens its backups, since 2026-11-26; v1 refused with its words; per-file data key, chunked XChaCha20-Poly1305 with the header as AAD, framed members) + `pg_dump`/`pg_restore` drivers, staged restore opened by the seeds the node holds, the identity folder completed from its own key's backup, selftest on a throwaway seed — shared by launcher and backend (`docs/design/BACKUP.md`)
- `backend/backup.py` — The node binding and the ONE "make a backup": `python -m backup create\|inspect\|restore\|selftest\|export\|import\|merge` on either interpreter (loads `<data_dir>/backend.env` under the launcher), the node's seed from `p2p_identity.load_signing_key` (restore/inspect/merge open with the seeds the node holds, current and retired), the playback signal as a PostgreSQL session advisory lock (`PlaybackSignal` held by the backend, `PlaybackHold` waited on by the job). The weekly task calls `create` (no password, no flag: it waits while HQPlayer plays here) — a contract; a person's roads pass `--now` and run beside the music. The Web UI makes one and downloads none (`backend/backup_job.py`, since 2026-11-19)
- `backend/share.py` — Share export/import (BACKUP.md Product B): gzip'd JSON lines with a signed trailer, streamed both ways; every sealed record the node holds under its author's seal, structural rows from the seed builders; import through `SyncClient._import_items` (the gate) after a verify pass, default (add phantoms) or `--existing-only` (create no artist/album/track)
- `backend/life_merge.py` — Own life-data merge (BACKUP.md Product C): `python -m backup merge <own .sbk>` — same-account rule, the dump streamed once through `pg_restore --data-only -t …` into a scratch schema in the live database, keyed union (listens, sessions, friends, messages, chats, gear, comparisons by ear, allowlisted settings, rotation records) in one transaction, unknown tracks wait; `--dry-run` = rollback
