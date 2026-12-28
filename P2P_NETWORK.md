# P2P Network — Sautium

Design notes for the P2P layer. Describes **why** things are the way they are —
implementation details live in the code (`desktop/p2p/` — the DHT, the walk, the slice
cycles and the chat client run on both runtimes from there).

---

## Vision

Turn Sautium from a local player into a **serverless P2P network** where people
with large offline FLAC libraries can share metadata, audio embeddings and
features, find kindred listeners and talk to each other — with no central
server (public bootstrap resources only).

**Shared** (the pull categories — `sync_queries.PULL_HANDLERS`): sealed CLAP
segment bundles with their provenance, audio features, instruments (a record
of their own since 2026-11-10), track↔recording bindings, lyric vectors without
their text (since 2026-12-12, LYRICS-VEC-1 — § "Lyric vectors"), with the birth certificates of their authors (the `authors` map,
§ "Segment bundle"), chat (P4). Carry — the push channel — is narrower on
purpose: audio analysis only (§ "Only audio analysis travels").

**Never shared**: audio files; lyrics' text (the one category that is verbatim
copyrighted text — every node fetches its own from the public sources; its
vectors travel, § "Lyric vectors");
anything Last.fm answered — artist bios/tags/similars, track stats, genre
descriptions (§ "Last.fm data is node-local"); local paths; player state;
private notes; listening history.

---

## Architecture

```
Sautium Node
├── Local layer: PostgreSQL+pgvector, FastAPI, CLAP/text embeddings, HQPlayer, Web UI
├── P2P layer:    Account identity (Argon2id+Ed25519) → aiohttp sync server
│                 libtorrent DHT (node + per-user keys; per-artist past ~1000 nodes)
│                 E2E chat (NaCl Box) → NAT traversal (UPnP)
│                 Sync client (HTTP pull, layered LAN→DHT)
└── UI layer:     Connect/Disconnect, peers list, Friends/Chat
```

Node A (Kyiv) ↔ Node B (Berlin) ↔ Node C (Tokyo) — direct connections
through a port the router maps (UPnP, PCP) or, where none can be mapped, a
relay's wake stream — bootstrapped off the public BitTorrent DHT.

---

## Technology Choices

| Component | Library | Why |
|-----------|---------|-----|
| DHT | **libtorrent** (C++ with Python bindings) | Access to the public BT DHT, pip-installable |
| NAT traversal | **miniupnpc** (UPnP); PCP by hand (`desktop/portmap.py`) | The router maps the peer port and names the external address; reachability is measured by the master's `probe-connect`; an unreachable node is reached through relays. STUN and hole punching were in the first sketch and were never built |
| Transport | **HTTP + JSON + gzip** | The same protocol sync already speaks; no custom binary format |
| Identity | **cryptography** (Ed25519) + **argon2-cffi** | Standard, compact 32-byte keys; Argon2id for deterministic identity |
| Chat encryption | **PyNaCl** (NaCl Box) | Curve25519 + XSalsa20-Poly1305, simple API |
| TLS | Self-signed ECDSA P-256, **pinned to the node key** | Cert carries the node's Ed25519 signature over its own TLS key (`peer_auth` binding extension); clients verify per-handshake instead of `CERT_NONE` — the channel authenticates the server |
| Async networking | **asyncio** + **aiohttp** | Already used across the project |

### Why libtorrent and NOT `kademlia` (pure Python) — a **critical decision**

> The `kademlia` library (bmuller) is **incompatible** with the BitTorrent DHT:
> - MsgPack serialization (BT DHT uses Bencode)
> - Different RPC operations (STORE/FIND_VALUE vs get_peers/announce_peer)
> - Cannot connect to `router.bittorrent.com`
> - Effectively creates a **separate private network** that has to be grown
>   from zero

libtorrent gives access to millions of existing nodes and is pip-installable
on Windows/Linux/Mac.

### "Serverless"

Free public resources (no server to rent):
- **DHT bootstrap**: `router.bittorrent.com:6881`,
  `dht.transmissionbt.com:6881`, `router.utorrent.com:6881`, and libtorrent's
  own `dht.libtorrent.org:25401` (since 2026-12-25)
- **Relays**: any reachable node (peer-relays, 2026-08-06), the master as
  relay #0

---

## Content-Addressable IDs (Deterministic UUID v5)

For P2P exchange the same data must carry the same ID on every node. Namespace
`adc1ec0b-2c81-5e26-9938-a369c6f7a5e1` (in `backend/uuid_utils.py`).

| Entity | Formula |
|--------|---------|
| Artist | `uuid5(NS, "artist:{normalize(name)}")` |
| Album | `uuid5(NS, "album:{normalize(artist)}:{normalize(title)}")` |
| Track | `uuid5(NS, "song:{normalize(artist)}:{normalize(title)}")`; the k-th place (k ≥ 2) of one title in one tracklist appends `#k` (since 2026-11-26, `uuid_utils.track_uuid`) |
| Genre | `uuid5(NS, "genre:{normalize(name)}")` |
| Tag | `uuid5(NS, "tag:{normalize(name)}")` |
| EmbeddingModel | `uuid5(NS, "embedding_model:{normalize(name)}")` |

Embeddings are identified by `(track_uuid, model_uuid)` — both deterministic.
The embedding PK itself can stay SERIAL (it is not shared; what travels is the
vector, bound to `track_uuid`).

---

## DHT Discovery Strategy

### Two keys, and when the second one earns its traversal (2026-09-07)

Every node announces ONE discovery key, `SHA1("Sautium-node")` — its
presence, not an offer: announced whatever its sharing switches say (a node
that passes nothing on answers 403 on its sync routes), and what the
network-size estimate counts; what a node offers strangers rides the
capability keys (§ Master node + relay protocol). A peer finds
nodes with a single lookup and asks each for an inventory / holdings filter,
which answers "what do you have of mine?" for a whole library in one call.
Per-artist keys, `SHA1("Sautium-artist:" + uuid)`, exist for a node's RAREST
held artists (the tail: `ANNOUNCE_TAIL_SQL`, the first artists of its analysed
tracks — a guest is found by his track's first — ranked by Last.fm listeners,
capped by `sync.announce_limit`) — and a per-artist key can only ever name a
node the discovery key already carries, so it pays for itself only once the
discovery key stops being a list. libtorrent stores 500 peers per key and
answers a `get_peers` with 100 of them at random; the directory hands out 20
random volunteers. Under that, a sync run enumerates the network completely
and a per-artist key is a traversal spent on a question the inventory already
answered. Over it, the discovery key is a rotating sample — a holder of one
rare artist turns up in a run with probability ~100/N — and at a thousand
nodes an exact key starts saving real time.

So the tail is gated on the SIZE of the network, both directions at once
(`desktop/p2p/network_size.py`): below `RARE_ON` = 1000 nodes no per-artist
announces and no per-artist lookups, above it both, off again under
`RARE_OFF` = 500 (hysteresis). Every node measures the same network, so they
flip in the same era without coordinating. The estimate: `p2p_nodes_seen`
records every reachable peer met (by the TLS-verified `/health` node key), and
each run's discovery-key reply is a capture-recapture sample against it
(Chapman); a reply under the 100-peer cap was exhaustive and IS the live
population; the directory's `total` on `/node-hints` — its fresh
volunteers counted once per network (IPv4 /24, IPv6 /48), since 2026-11-02
— is a floor. Verdict and estimate live in `user_settings`
(`p2p.rare_mode`, `p2p.network_estimate`); a restart starts from the last
verdict. Both runtimes measure the same way: the walk is one module
(`desktop/p2p/sync_walk.py`, shared since 2026-09-08 — before that the Docker
node ran no walk and gated its tail on the directory count alone).

Announces and lookups of the tail draw on ONE budget — the traversal lane in
`dht_service` (`_TraversalLane`): one initiation at a time, ≥3 s apart × the
load-meter pace, strictly alternating when both sides wait. The lane holds 300
initiations per 15-minute entry lifetime; `sync.announce_limit` defaults to
150 so a tail pass fits in one lifetime with the search taking the other half.
Since 2026-12-01 the node's own keys (node, user, capability, relayed) take
the lane too, as its third side (RELAY-ADMIT-1), so every announce the node
makes keeps to the floor.

### Layered sync flow (P3; reworked 2026-09-05 — the sync runs itself)

```
Trigger — the first SOURCE after start (a LAN beacon or the DHT bootstrap,
60 s cap), NOTIFY sautium_sync_request when the gap set grew (a scan that
added files, new phantom albums, imported scrobbles placed on tracks — since
2026-09-24; new similars no longer since 2026-11-29: a stub has no track), a
LAN peer appearing, the interval timer (sync.auto_interval_min). No buttons.
The gap set is read once a peer that may hold something new is reached, once
a run, and again only after a peer imported (since 2026-11-29,
BACKGROUND-COST-1); since 2026-12-11 (WALK-GAPS-1) as one statement that
partitions core and bulk in SQL (no artist set sent back as a literal),
which the server holds for the run (a cursor WITH HOLD) and each peer reads
a batch at a time (`sync_queries.gap_tracks_sql`, `sync_walk.open_gaps`).
     │
     ├── the node-key DHT lookup and the Worker directory fetch start NOW,
     │   in the background — their windows overlap the LAN work
     ▼
LAN Discovery (UDP broadcast on 19002 + localhost Docker probe)
     │  peers found → direct HTTPS, richest first
     ▼
Internet tiers, only for what the LAN left behind:
   A. discovery-key nodes + directory volunteers → health-probed 8 at a
      time, drained ONE at a time (each inventory answers for the whole
      library) about every gap of any kind — since 2026-11-10 a features-
      or instruments-only gap too, which before reached only manual and
      LAN peers; the master hint when no other node answered (seen
      addresses that never answer do not count). Each peer reached is
      offered this node's own analysis (carry), internet peers included —
      one with nothing new to pull too (since 2026-11-29)
   B. only past the network-size threshold: ENGAGED artists (an owned file
      or a completed listen) with a track holding neither segments nor
      features — a partial gap costs no DHT traffic — rarest first → their
      exact keys, a ROTATING slice of 50 through the traversal lane (cursor
      in user_settings, so the same unfindable names are not asked for
      every run while the rest never is)
     │
     ▼
Batch pull (gzip JSON) → import → NOTIFY sautium_sync_done → the backend's
background enrichment runs a pass for what no peer had
```

Peer-search memory is address-keyed and process-local — never per-peer sync
state: a dead address backs off (30 min, doubling to a day — a DHT entry
outlives its node by up to 30 min, so every lookup keeps returning it; one
record since 2026-10-07, `sync_walk.DeadAddresses`, fed by the walk's connect
and skipped by the walk and both slice finders — a node that refused, a 429
or a 503, is busy, not dead), and a reachable peer that answered with nothing
for us keeps a note of the version of its holdings filter the ask was tested
against: while the peer answers `/api/sync/holdings?have=<that version>` with
"unchanged" it is asked only about the tracks written here since (minted, or
re-keyed by the canon), and not at all when there are none, until 6 h pass
(`EMPTY_PEER_TTL`) — what bounds a gap that is not a changed track: an
analysis dropped here, a methodology moved (since 2026-11-29; before, a
request or a grown gap set wiped every note, and the master asked its two
peers about 3.4 M tracks on every enrichment pass). A peer that publishes no
filter, or was asked without one, is noted by the lapse alone; one that gives no
word on its holdings is asked next run. A peer
whose channel-proved key is refused here (a ban row, or a proof that failed
here) is probed like any other — only the channel names the key, and its
`/health` counts towards the network's size — but nothing is pulled from it
or carried to it (since 2026-11-09, TRUST-2). The DHT routing table itself is persisted
(`p2p_dht_state`, saved at every key re-announce and on stop, and never with
fewer than 20 nodes in it, since 2026-12-25), so a restart rejoins from live
neighbours in seconds, and the bootstrap never blocks the rest of P2P:
announces and lookups await readiness, chat and friends do not.

**The network that comes back (since 2026-12-25, DHT-RETURN-1, B-627).**
libtorrent asks its way into the DHT once: the routers' names as the session
starts (a name that failed is not asked again for 150 s, and nothing asks it
then), the saved table's nodes as the DHT begins, and neither for the DHT node
of an address it opens later. So a node started with no network, and a running
one whose address went and came back, stood with an empty table for good
(measured on a closed network of 120 sessions, watched for 20 minutes), told
its keys to nobody and, every 15 minutes, saved the empty table over the good
one. What says the network is there fills the table now
(`DHTService.network_answers`): the machine's address held anew
(`lan_address.AddressWatch`), the master's stream connected (on the master,
its mailbox's wake socket), a verdict that says reachable. The service looks
the routers' names up itself, one after another on a thread of its own, and
begins the DHT again inside the same session, with their addresses and up to
64 nodes of the last usable table, which wait for no name longer than a
second. Then:
- the keys announced over the empty table are announced again, on the lane's
  pace; the rare-artist tail is held while the table is empty;
- where the start's half minute had passed without a table, the start's other
  steps follow, once: the sync walk's first source and a walk, the
  reachability question, and the word that the internet answers (the
  certificate, the curated albums).

A table of 20 nodes or more takes nothing from any of these words, and one
that is filling is left to it, so a node that was never offline does nothing
twice. No timer was added for it. The last resort of a node that no word
reaches (a container on a bridge of its own with no account, the master away)
is the keys' cycle it has always run: every 15 minutes, after the keys, a
table without its 20 nodes is taken for a word too.

**No peer exchange (checked 2026-12-13, PEX-CHECK-1).** A node learns another
node's address only where that node published it itself, or first-hand: the
DHT (the node, capability, user and relayed keys and the rare-artist tail), the
Worker's directory (`/node-hints`) and master hint (`/master-hint`), the LAN
beacon (the sender's own address, with the ports of the sibling nodes on its
host) and manual peers. No peer route answers with another node's address, and
an address a node met is never passed on (`p2p_nodes_seen` only counts the
network). libtorrent's own peer exchange (`ut_pex`) works only between the peers
of a torrent swarm, and Sautium adds no torrent.

**Smart seed reuse**: 1 DHT lookup + 1 inventory call instead of N lookups for
N artists.

**A node with no identity dials no peer (2026-11-24).** While a node has no
key — a Docker node before its first-run form — its walk and both slice
cycles make no request, not for a `/health` either: what they ask says what
the owner has and listens to (the tracks with gaps, the names and MBIDs of the
owned and engaged artists), and nobody has agreed to that yet. One answer,
`SyncWalk.has_identity`, read at the start of every run of the three on both
runtimes; the runs start by themselves when the identity appears (the
backend's follower of that event, `main._requesters_follow_identity`, asks on
`sautium_sync_request`; the walk's end asks the cycles). Before that day the
same dials were made and died at the peer's certificate — the client carried
no pin without an identity — which kept this true by accident. What such a
node ANSWERS on its peer surface is not touched, and the anonymous lane below
is the serving side's: who may ask a node unsigned, not who asks.

**One walk, two runtimes (2026-09-08).** The walk above is
`desktop/p2p/sync_walk.SyncWalk`, imported by the launcher's P2PManager and by
the Docker backend's lifespan alike — never copied. Until then a Docker node
only served pulls and accepted carry, so the master's phantom layer received a
peer's first-hand analysis only when that peer chose to carry it. Runtime
differences are injected: the DHT
service, LAN discovery (none in a bridge-networked container — it cannot
hear the beacon; a host-networked one, `docker-compose.pi.yml`, runs it as
a launcher does since 2026-11-17),
manual peers, the address skip list (the launcher subtracts itself by its
UPnP external IP; every runtime also recognises its own address by the key
`/health` returns), the sharing switch (off, since 2026-11-14, the walk asks
no peer and no DHT key and carries nothing — turned off during a peer's
session, the pull asks nothing more and no carry follows; so do both slice
cycles, and the DHT holds the rare-artist tail — a node that does not give
does not take; since 2026-11-19 a second switch, `sync.pass_on` ("Pass on what
this node holds"), splits the two sides, the owner's choice on any node: off, the node
still asks and takes, and every peer sync route answers 403, `/health` says
`sharing: false` and nothing of what the node holds (no dump, no slice count,
no holdings summary), the LAN beacon and the DHT's rare-artist tail are held
and the walk offers no carrier anything — it tells the network less, never
more. Since 2026-11-22 a node born Nano passes on by default, like every
node (a pull served cost under 5 % of a core on a 2 GB board, and a sync pull
has no stranger's proof to check); one born between 2026-11-19 and that day
keeps the off its birth wrote until its owner turns it on. Its relay stays
off (`p2p.relay_enabled` off in its preset, the owner's switch like the rest:
a relay's traffic does not stop).
What a node took without evaluating its author's proof is never passed on,
whatever either switch says), the
diag sink, the post-run hook (both runtimes request the MB and LB slice cycles; before
2026-09-24 only the launcher fetched MB slices). Triggers are the same on both:
`NOTIFY sautium_sync_request`, the `sync.auto_interval_min` timer, the first
source after start, and the sharing switch turned back on — asked for after the
read that saw it (a Docker node's since 2026-12-05, PEER-SURFACE-LOWS-1). The master's first run (2026-09-08, 297k artists with a
gap → 479k core + 2.65M bulk tracks) took 6 min 50 s against one peer and
exposed two costs fixed the same day: the core was asked in full (48 exact
inventory requests — now priced through the holdings filter like the bulk)
and the launcher's sync server opened a PostgreSQL connection per request
(2 s each on Windows — now a pool, `SyncServer._db`). The phantom-layer ask
budget stays the open question it was.

### Holdings filter — the compressed inventory (2026-09-06)

The gap set of a node with the phantom layer is millions of tracks, and asking
a peer about all of them is ~306 inventory requests (10k uuids each, ~110 MB
up) per peer per run — for answers that are "not here" almost every time. The
sync now splits its gaps:

- **Core** — tracks of ENGAGED artists (an owned file or a completed listen).
  Asked of every peer in full through the exact `/api/sync/inventory` until
  2026-09-08; since then priced exactly like the bulk below — a master's core
  is 479k tracks (whole discographies of 3.8k engaged artists), 48 exact
  requests per peer per run for what the filter answers in a second.
- **Bulk** — everything else (phantom-only artists): asked through the peer's
  **holdings filter**, `GET /api/sync/holdings` — a Bloom filter
  (`desktop/p2p/bloom.py`, 1% false positives, 9.6 bits per element, seven
  positions from the uuid's own SHA-1 bits, no hash functions) over the track
  uuids the peer HOLDS segments or sealed features for, and since 2026-11-10
  a second one, `instruments`, over those it holds sealed instruments for —
  what its inventory serves. The asker tests its bulk locally — a miss is
  final, a hit is a reason to ask — and sends the exact inventory only the
  hits; a track whose one want is its instruments (its segments held, a
  features record no pull would replace) is tested against the instruments
  filter alone, so a gap no peer can fill costs a test, not a request every
  run. (A filter over artists with sealed bios/tags/similars,
  and the `artist_uuids` axis of the inventory that went with it, left with
  the Last.fm layer on 2026-09-19.)

Sized by holdings, never by gaps: 40k held tracks ≈ 50 KB, 3M ≈ 3.6 MB. Both
directions stay available and the asker picks the cheaper one per peer from
the counts `/health` advertises (~40 bytes per uuid to send vs ~1.2 bytes per
held element to fetch): a small node keeps sending its gaps, a big node fetches
the small node's filter. Filters are cached per peer key for the process
lifetime and refreshed by version (`?have=<version>` answers with a stub when
nothing moved); the peer rebuilds its filters in memory when its holdings
version — row counts + latest `updated_at` of the contributing tables,
checked at most every 5 min — moves. Adds only, so a delta update (uuids
since version N) is a plain append when it is needed. The carry publishes
filters of its own, shaped by its answer (§ "Carry", the carry filters).

### Account Identity + Chat Discovery

Phase P4 added **per-user announces** on top of the per-artist ones:
```python
user_infohash = SHA1("Sautium-user:" + invite_code)
session.dht_announce(user_infohash, port=sync_port, flags=0)
```

A friend holding the `invite_code` does a DHT lookup → gets IP:port →
establishes an HTTPS connection for handshake/chat. Offline queue: undelivered
messages are kept and retried every minute through a fresh DHT lookup.

---

## Account System (Phase P4)

Deterministic identity: the same username+password on any device yields the
same identity (same keys, same invite code). A launcher start that finds no
key makes none over what says the node had one (since 2026-11-11,
`node_identity.ensure_identity`: its signing key of record, a seal of its own
in the database, or the key its last P2P run held): P2P stays off, and its
window offers the ways back — the folder from a copy, its identity file, the
same pair at the web interface's account setup — and a new identity only on the
owner's choice, which leaves those records another author's. The web
interface's account setup on such a node takes back only its signing key of
record (`identity.signing_key`, the key it signed with: recorded at each start
with a key, at the setup, at a rotation and at the launcher's new identity,
each once the key is in place) and makes another only on the owner's word
(`new_identity`). A node that lost its folder before its first start on this
release has none on record: the setup then takes the key its launcher's last
P2P run held (`p2p.bound_identity`), else a key that sealed its records.

```
username + NFKC(password) → Argon2id (t=8000, 128 MiB, p=2) → 32-byte seed → Ed25519 keypair
```

**The key costs minutes, and the account does not wait for it** (since
2026-11-26, SEC-S5): a thousand times the first release's cost, 5–11 min on
a desktop (11 measured on a loaded one, 2026-11-26), 12 on a 16 GB Pi 5 and 26
on a 1 GB one. The account exists from
its first second as `account.json` beside the identity — its nickname, a
sign-in hash (Argon2id t=8 over 128 MiB, a salt of its own: what a sign-in
checks, never the key again) and a random id the device token is derived from
— and its key is derived once in the background (`desktop/identity_birth`),
its estimate said at the start and its end an event (the landing's own since
2026-12-27: said by the identity worker alone, it was never heard with P2P off
or no certificate service in reach); P2P, the notary's seals
and the email's code wait for it, nothing else does. **While that key has
never existed the account may be begun anew** (since 2026-12-27, B-702: a
password lost in those minutes used to cost the node its library): nothing
was signed by it and nobody in the network knows it, so another account takes
its place at the setup code, or at the launcher's own window on the node the
launcher makes the key of. `node_identity.key_never_existed` is the one
definition, read from the folder at each ask: `account.json` with a null
`pubkey` and no key file. `pubkey` is therefore written before the key is
laid; a stop between the two leaves an account whose key was made, which its
password makes again and nothing else replaces. The key is laid only beside
the very account it was derived for; an account is replaced, or taken back,
only while the definition holds, and only the one the request names; all
under one lock. `desktop/node_identity.
derive_seed` is the one derivation every road calls. An account made with no
password (an empty field at any door — the Web UI's setup, the wizard, a
change of identity — and the master's) has a random key, made at once: nothing would derive it again, and
it comes back only from its identity file. An identity is the identity
folder's alone: made by the account's creation, brought by an identity file,
or random — no environment variable names one (since 2026-11-26, SEC-S5 §18;
the master is such an anonymous node). A key with no `account.json` beside it
was made before SEC-S5: nothing checks its password any more, and the node's
account is made anew.

**Invite Code**: `username#XXXX-XXXX-XXXX` where XXXX is `SHA-256(public_key)[:6]`
in hex. Human-readable, and the hash part defends against forgery (a different
"bob42" gets a different hash). It is what every node keys a contact by and
what the Worker's wire carries. **The long code** (since 2026-11-07), what a
person copies — "My invite code", an invite link's share string, an invite
mail —, is `username#` and `SHA-256(public_key)[:16]` in eight groups of four,
starting with the short code: a contact made from it waits for the key those
128 bits name (`friends.key_fingerprint`), not for whoever grinds a key for 48.
A short code typed in still works, and existing contacts keep theirs. What Add
takes, one parse on every node (`chat_wire.parse_share`, whitespace dropped):
a code, short or long, `#<uuid>` (an invite link) or `#i-<token>` (a mailed
invite).

**The nickname Sautium is kept for Support** (since 2026-11-24, B-132): no new
account takes it, nor a name that reads as it once case, `-`/`_` and the ASCII
look-alikes (`0 1 l 5`) are folded (`node_identity.username_skeleton`; the
shape rule admits no other script). The boundaries: the Web UI's setup (refused
before any derivation, unless the key may decide — a node meant to be the
master, or one whose records already name an identity: then the account made
is taken back when its key turns out another), a rotation into the name
(checked before its key is made), the launcher's account step, and the
Worker's first binding of a key to a name (`admit`, 403 `this name is
reserved`). An account that holds it keeps it: signing in, restoring, a
rotation that keeps the name, a key the Worker already holds under it — the Worker binds a name to a key and knows no rotation, so a
holder's new key is refused there (an accepted gap). Support is told by its
pinned key, never by this name; what the name alone carries is the Worker's
mails ("`<name>` invites you to Sautium").

**Key rotation** (name or password change — SHIPPED 2026-09-10). Both are
KDF inputs, so either change is a new key; the old one is kept:
1. `node_identity.rotate_identity(dir, name, key, anonymous, signin)` takes
   the new key (derived in the background since SEC-S5 — the old identity
   stands and signs in with the old password until it lands — or random for an
   empty password), signs a canonical `key_rotation` notice with **both**
   keys (old = continuity, new = possession), puts the old key, node_info,
   certificate and proof into `node_identity/previous/<when>-<pubkey>/`
   next to `rotation.json`, and the new identity in their place with
   `email_verified: false` and a `previous` list; `account.json` takes the
   new name, key and sign-in hash and keeps its id. All of it is written
   whole into `rotating.new/` first and the folder renamed to `rotating/`,
   the one point of no return (since 2026-12-23, OWNER-DATA-1: a full disk
   or a power cut between the old files' moves and the new ones' writes
   could leave a node with no key). A failure or a cut before it leaves the
   old identity as it was; one after it is finished by the next start
   (`node_identity.finish_rotation`, renames alone, safe to run again), which
   moves the token epoch and clears the email's verification as well. Empty password = a random
   key (`anonymous: true`, the host's code stays the only door), as in the
   wizard.
2. `POST /api/auth/change-identity` (signed; an account with a password has
   it typed again in the box, checked before anything is derived — since
   2026-11-03) runs it under the account lock. A new password's key is made
   in the background (since 2026-11-26): the request answers at once, the old
   identity stands until the key lands, and then the rotation bumps the token
   epoch first (a token names the account's id, which a rotation keeps: the
   epoch is what signs every browser out), drops the process caches and
   `NOTIFY sautium_identity_rotated`; every browser signs in again with the
   new password. A change to no password is a random key at once, and its
   reply hands the caller a fresh token.
   The launcher restarts its P2P manager on the notify; a Docker node's peer
   surface's certificate and request check follow the new key at once (since
   2026-11-23, `p2p_identity.changed`), its admission gate keeps the key the
   start built it on until the backend restarts (`restart_required`).
3. `friends.bound_identity` (delta 014) records which of OUR keys each
   friend binds our invite code to — set by `add_friend` on both surfaces,
   advanced when a notice is accepted. `_deliver_rotation_notices` runs on
   the friend-resolver cadence (15 s fallback, nudged by a LAN arrival):
   every resolved friend not bound to the current key is offered the notice
   that retires the key they know, over the direct path
   (`/api/chat/key-rotation`, launcher and Docker receivers,
   `parse_rotation_notice` takes every field from the signed bytes, never the
   body). Accepted → the row advances one link; unreachable → next pass; a
   NULL row (pre-column) is offered the chain oldest first, and 404s all the
   way mean the friendship was made under the current key. The receiver
   MERGES a duplicate row already holding the new key into the original
   (messages re-pointed, duplicate deleted) — the shape a re-introduction by
   token leaves behind, since a rotated invite code reads as a new person.
   A rotation therefore never unbinds a friend to `pending:`; only a
   REPLACEMENT (no bound-identity record, or a notice this node no longer
   holds) does, and everyone re-introduces.
4. Retired seeds stay loaded in both chat services: a friend who has not
   applied the notice still encrypts to the old key, and that message opens.
5. The Worker mapped the OLD invite code to the mailbox — the owner verifies
   the email again from the new key, and that is what makes the notary name
   the old key as `predecessor` (succession, cert v4). Nothing is queued
   through the relay or the mailbox: the notice is retried from the row until
   the friend is reachable directly.

### Email verification (optional)

Cloudflare Worker (`sautium-verify.sautium.workers.dev`) + Resend:
- Signed requests (Ed25519) — a modified client cannot forge one; the invite
  texts carry their time (±300 s), and every invite route answers only the
  key born first under its code's 48-bit digest (the Worker code of
  2026-11-07, in force from its deploy)
- KV store maps `invite_code → verified_email`
- Invite emails go out only from a key with a certificate and a verified
  email, and name that address (since 2026-11-02); every mail is capped per
  key, per mailbox and per route, the email code is spent by five wrong tries
- No code and no invite goes to a domain the DNS says for certain takes no
  mail (no mail server and no address, or a null MX: `verify.js takesMail`,
  Cloudflare's resolver asked about the domain alone; the Worker code of
  2026-12-23, in force from its deploy): the person is told at once, and no
  counter is spent. Any doubt is a mail sent. A mailbox that does not exist
  at a domain that takes mail still bounces
- What bounces stops going out (`verify.js admitLetter`, the Worker code of
  2026-12-24, in force once its webhook secret is set): the mail provider
  pauses an account over 4 % of bounces, for everybody. It tells the Worker of
  a letter refused for good or marked as spam (`/mail-event`, its signature
  checked before the body is read), and the Worker keeps each letter's row for
  seven days, codes alone: the key, the network, the address, the time and
  whether it came back. An address that came back gets no other letter, as it
  was written (a server may refuse `name+tag@` and take `name@`);
  letters to two different addresses back stop their key and their network for
  a day, to a third for a week; the news that somebody added or accepted is
  laid to nobody, its address being the other side's. Four back that are more
  than 3 % of all shut the **mail guard**: no such news goes out then, a code
  or an invite only to an address verified once, and a code to a new one an
  hour, one address a network, none for two days once such a one comes back.
  It opens at 2.5 %, or as the bounces grow old. A refusal that tells something
  of an address spends the asker's day as a letter does. The Worker says
  "guard" down the master's wake socket, and the master shows a report on its
  pages (`routers/support.mail_guard_notice`); `/issuance-stats` says `open` or
  `shut`. Shutting it on purpose is cheap and not prevented: such an attack
  then costs the newcomers' emails, where a paused account would stop
  everyone's; one from many networks can still pass the provider's line
- A Worker's refusal reaches the person with its reason
  (`routers/p2p._refused`, since 2026-12-23): a wrong code, an address that
  takes no mail, a clock that is off
- Each invite email carries a single-use token, which the Worker keeps only
  as its hash (the same Worker code): `/accept-invite` spends it once, and the
  inviter's node reads its accepted invites, each with its acceptor's signed
  statement, with a signed `/pending-accepts`. An add by plain code is kept
  there for 30 days under the digest of the code added, with the adder's
  signed statement, and the same read brings it to the code's owner; the
  owner is also mailed the adder's username (the Worker code of 2026-11-07,
  B-58, in force from its deploy)

### Mutual invite exchange (anti-impersonation)

A leaked invite code does not create a friendship on its own — **both** sides
must add each other's invite code. The handshake only completes on
seen_by_both. Without it, one leaked code would produce a fake friendship.
An add by plain code tells the code's owner through the Worker: its mail (the
adder's username and code, nothing else), and the add itself, which the
owner's pickup keeps as a request (`friend_requests`, apart from `friends`:
no right reads it) under the adder's own signed statement. Friends shows it
as "<name> added your code" with **Add back** — one click makes the contact,
bound to the key the statement verified under, with no Worker call; the
adder's own contact completes the handshake. A request the owner dismisses
stays hidden; one a contact of the owner's answers already (an add of that
code, waiting, made or blocked) is never kept. Who may become a friend does
not change: a code add makes no contact until its owner adds back.

**A mailed invite** is the one way one side's add makes the contact on the
other (the nodes and the Worker of 2026-11-07, in force from the Worker's
deploy): its single-use token, spent on the Worker when the
recipient adds the invite string, ties the acceptance to the mailbox the
inviter chose. The inviter's node keeps the invite's id (`sent_invites`) and
picks its acceptances up, with the adds of its code — at the launcher's start,
when Friends opens (once a minute and forty times a day at most for each run
of the backend, an invite open or not: each pickup is a Worker request on the
key's day of a hundred), or on a peer's nudge, one function
(`email_verify.pick_up`) — adding one only for an invite it sent
and has not taken, under the acceptor's own signed statement, as a contact
bound to the acceptor's key. The acceptor's contact is bound to the inviter's
key the Worker answered with. The nudge (`/api/chat/invite-accepted`, signed
as the classic handshake) only makes the inviter's pickup run sooner, and only
when it names one of the inviter's open invites by its id — three pickups an
invite for each run of the launcher, nudges at once included; it adds nobody,
answers every signed nudge alike, its pickup's failure included, and names no
identity. An acceptor sends it at a refusal of its handshake, to every address
the inviter's own key holds in one pass, in at most one pass in ten minutes for
each run of its launcher, until an answer other than a busy one spends it (a
Docker inviter has no nudge route: it picks up when its Friends screen
opens).

Adding a code stores a `pending:<invite>` stub — the operator's half of the
consent. The stub resolves on the peer's classic handshake and, since
2026-09-04, on ANY request that peer makes to us (wake-stream, probe,
history, message, forward, diag — `friend_for_key` in both chat services):
the fingerprint the contact was made with — 128 bits of the key from a long
code, an accepted invite or an Add back, the 48 of a short code — names the key that may
claim the stub, so a request from that key carries what the handshake would. That is
what repairs a friendship deleted and re-added on one side only — the other
side still holds us resolved and never handshakes again, and a node that
never initiates (the master) would otherwise keep the stub forever, both
sides reading "offline". A stub carrying a join token stays pending: it
resolves through our own token handshake, which burns the use and mints the
rights.

### Invite tokens (auto-confirm) — SHIPPED 2026-07-31

The share string gains a third segment: `username#<long code>#<token-uuid>`
(the short code there still parses).
Any node mints tokens (`invite_tokens`) with its own parameters: rights
(`p2p_right`: `can_message`, `can_search`), use limit, expiry, revocation,
welcome message, `require_birth_cert`. Presenting a live token in the handshake
**bypasses mutual-add**: the token AUTHORIZES the friendship, while
`verify_invite_code` (code↔key) still IDENTIFIES the guest — so a stolen share
string impersonates nobody. Because this path bypasses consent, the guest must
sign `token_handshake:{ts}:{token}:{issuer_invite}` (±60 s window).

Every accept mints a **grant** signed by the issuer's key:
`sautium-grant:v1:{token}:{rights}:{guest_pubkey}:{issued_at}:{expires}`.
The guest stores it (`friend_grants`) and presents it when the issuer has moved
to a new device: the friends table there is empty, but the deterministic
identity still verifies its own old signature — the grant stands in for the
lost DB row. Rights are snapshotted at accept time (`friend_rights`): editing
or revoking a token only affects later admissions.

### Master node + relay protocol — SHIPPED 2026-07-31

The master node (the maintainer's Docker instance) is pinned by constants in
`master_node.py` (mirrored `desktop/p2p/` ↔ `backend/`): invite code, FULL
pubkey (the 48-bit fingerprint in the code is guessable on its own) and the
UUID of a public support token with `require_birth_cert=TRUE` — an attacker
must pass the Worker's birth-certificate rate limit to mass-produce
identities (since certificate v2, 2026-08-17, the certificate also pins the
identity proof-of-work policy — `method`, `difficulty`, `params_version` —
and the token gate demands the mined proof for `method: pow`, verified once
per identity by `desktop/p2p/identity_registry.py` BEFORE the token use is
burned; see P2P-SYNC-INTEGRITY.md § "Proof-of-work certificates"). The chat client
(`desktop/p2p/chat_client.py`, the launcher's and — since 2026-11-17 — the Docker
node's) seeds it as a pending friend when it starts; its resolver (LAN → cache → DHT `lookup_user`) performs the
token handshake, stores the grant and pulls the welcome message through the
ordinary history sync. Deleting the contact sets `p2p.master_removed` — the
auto-add never resurrects it (re-adding the code by hand clears the flag).
**Support is written to from a node's first minute** (since 2026-11-24,
SUPPORT-FIRST: B-116): the seeded contact stays `pending:` until the
master's first handshake, but it is already bound to the pin's fingerprint,
so its thread opens by that key (the friends list's `chat_key`) and what is
written there waits on the node, said as waiting for Support. Nothing goes
to the master's Worker mailbox before that handshake — the outbox never
pushes to a `pending:` row — and none while the master's row names another
key of the node's than the one it signs with now (a rotation while it was
away; a row that names none is read as before; `_mailbox_deposit`, the one
place that decides a drop). The handshake is the
event that sends what waits, at the address that answered, and the master's
wake stream follows it at once. The delivery path's state per friend is
logged at info once per change; while a message waits kept for Support the
master's stream is dialled again at most a minute after a failure (else
five), since the master's drain pings a stream that is not back yet.

**A master fails closed** (since 2026-11-22, B-113 — a master that came up
under another key had run as an ordinary node: it seeded itself as its own
Support contact, stored a certificate of the new key over its own and sealed
rows under the wrong key, and every node saw Support offline). Each process
decides its role at its start (`desktop/p2p/master_node.decide`; again where
its key itself changes — an account made later, a rotation): the master
exactly when its key is the pin. A backend is *meant* to be the
master when its database records the pin as its signing key of record
(`identity.signing_key`, written by every start with a key — a restored
backup carries it) or its configuration says `SAUTIUM_MASTER=1` (for a
master on a database that never held it); such a backend whose key is not
the pin refuses to start, in the lifespan right after the database answers
and before anything is written (the API secret, the migrations, the
record's own write), so every restart refuses again. It logs one `error`
line naming the pinned invite code and the one the node holds instead and
exits with uvicorn's startup failure (3); Docker's
restart policy keeps trying, and each try says why. The trusted front and
the username are no signal: a person may run a front or take the name
`Sautium`, and is never refused a start for it. The certificate and the
proof are never written over with another key's
(`node_identity.write_identity_document`, the files' one writer): a
document of another key is moved whole to `replaced-<when>/`.

`/api/relay/*` is a deliberately **proxy-agnostic** contract (both surfaces):
- `GET /api/relay/wake-stream?pubkey&ts&sig&instance` — the "you have mail"
  SSE channel. A CGNAT node holds ONE outbound connection (outbound works from
  behind any NAT) and pulls history on every ping: the maintainer's reply
  lands in ~0.2 s instead of "at the next restart". The subscription registry
  doubles as live presence. It keeps one stream per NODE, not per key
  (`desktop/p2p/wake_registry.py`, both surfaces, since 2026-09-24):
  `instance` is a token the node draws per process, a subscription supersedes
  only its own node's previous stream, and whatever the relay has for a key —
  wakes, forwarded envelopes, support warrants — goes to every stream of it.
  Before, a second machine signed into the same account closed the first
  one's stream, which came back 5 s later and closed it in turn: ~220
  reconnects an hour on each, each with a history pull.
- `POST /api/relay/probe-connect` — the relay knocks BACK on the request's
  source address (never on an IP from the body — that would be a
  reflector/port scanner) and checks `node_id` in `/health`. This is how
  torrent trackers derive the connectable flag. A verdict exists only from
  an internet vantage: a source that is not globally routable (loopback,
  LAN, the Docker bridge, carrier NAT) gets `reachable: null` and spends no
  cooldown — a Docker master dialling its own container loopback for a
  launcher on the same host answered `false` for weeks (found 2026-09-08)
  — and the prober asks only through the master's public addresses (the
  Worker's address hint stands in when it knows the master by LAN alone).
  The same rule, `addrs.is_internet_vantage`, gates the passive inbound
  proof. Since 2026-11-22 a vantage behind the prober's own router is no
  vantage either: the call-back to their shared public address lands on the
  router's forward of the port — the vantage's own surface — and `false`
  from it silenced a node whose mapping worked. The prober leaves out a
  vantage at the address its own router names; a vantage that is asked from
  an address it knows as its own (`chat_client.public_addresses`), or whose
  call-back meets its own key (`peer_auth.seen_pubkey`), answers `reachable: null` with
  `same_router: true` and spends no cooldown. The verdict is then
  `unknown` — announces stay on, no relay is recruited — until a vantage
  outside the router exists.
  The master answers one key once in 60 s (`relay_admit.PROBE_COOLDOWN`),
  and since 2026-12-25 (DHT-SEEN-1) the prober asks no oftener
  (`ChatClient._rest`): a recheck wanted within the minute is the probe at
  its end, one for all that asked meanwhile, whatever the last answer was. A
  value that flaps, an address or a mapping, costs the master one question a
  minute; each cost it one before, refused with a 429.

The mapper never takes a port that is not its own (since 2026-11-22,
`upnp_service.add_mapping`): it reads the router's mapping of the external
port first and asks only where there is none or the mapping is this node's;
a new mapping is checked once from inside — one pinned TLS handshake to the
router's public address on that port (`upnp_service.leads_here`) — and one
another node answers on (a static forward the router's table does not list,
which its yes did not mention) is removed for the next port; a renewal the
router refuses, or a port that now leads elsewhere, is a lost mapping, and
the node announces what is left. A second node behind one router therefore
announces the port it got (8802 beside a neighbour's 8801): the DHT
announce and the probe have always carried the external port.

Two rules stand beside that walk (since 2026-11-29). A host-networked
Docker node with no identity maps no port at all: its check from inside is
pinned to no key and learns nothing, so it kept whatever the router gave it
— a lab node with no account held the 8801 a static forward gave the
master; the mapping is made at the account's event (`UPnPService.recheck`).
(A launcher maps its own random port as before.) And the master asks for
the port it declares alone (`main._peer_port`, the one its mailbox signs
for every node's `/master-hint`) and never the next: where the router holds
it for another device, refuses it, or another node answers there, there is
no mapping and an `error` line — once, and again when what is wrong changes
— since a master at 8802 would be unreachable at the 8801 it states. Where
the check from inside shows the port leads here all the same (a forward of
the router's own to the master) it is no error.

**The mapping follows the LAN address** (since 2026-12-16, NET-ADDR-1,
B-473). A mapping names the address this node speaks to the router from —
the routing table's answer toward the IGD's control-URL host, read at each
request (`upnp_service.lan_address`) — not miniupnpc's `lanaddr`, the
address of the moment of discovery, which stands in only where the router's
control URL names it by a host name that does not resolve (since 2026-12-21,
NET-ADDR-2, B-476, a name is resolved once at discovery, as miniupnpc
resolves it for every request it sends; before, a name was never resolved,
and a move the system did not say was renewed at the address of before on a
router that maps any client). Where the default route leads to the
router, as on every home network, that is the default route's interface
address. Where the default route leads elsewhere, such as a VPN's, only the
address toward the router can be mapped: a router in secure mode
(miniupnpd's default) maps a port only to the address that asks, and
miniupnpc cannot choose the address it asks from. The master on the Pi held
a cable and Wi-Fi on one network. After the cable was pulled, its renewal
asked from the Wi-Fi's address for the cable's and was refused, and the
router's own lease kept 8801 from it for 45 minutes more. A node now hears
the address its default route leaves from move as an event of the system's
(`desktop/p2p/lan_address.AddressWatch`):
- the Docker node on the host's network hears netlink;
- the macOS launcher hears a routing socket;
- the Windows launcher hears `NotifyAddrChange`/`NotifyRouteChange`;
- a bridge-networked container maps nothing itself and runs none. Its peer
  port is mapped from the host by `python -m desktop.portmap map 8801
  --keep`, which runs the same keeper and the same watch in the foreground
  (since 2026-12-21, NET-ADDR-2, B-475): the node's lease, never a mapping
  for good, renewed, and followed as the host's address moves. The mapping
  lives only while that command runs, and lapses within 10 minutes of its
  end. Before, the command asked for a permanent mapping first, which kept
  leading to the address the host had left.

The node reads the routing table only once every message queued has been
read: a burst is one reading, and news that comes later asks again. Then:
- the beacon goes out at once, and an empty DHT table is filled (since
  2026-12-25, "The network that comes back" above);
- the router is found again. A mapping of the node's own to the address it
  left is removed where the router lets the new address remove it, on that
  router and within a lease of the move (after that, a mapping to that
  address may be another device's). Each port is mapped to the new address
  as at the start, the declared port alone;
- the DHT's keys are announced again and the verdict is asked at the port
  named then.

One move is told once (since 2026-12-21, NET-ADDR-2, B-474). The keeper
tells a round, with its re-announce and its probe, only where the node stands
somewhere other than its runtime was last told (`UPnPService._position`):
the default route's source, the address its mappings name, and the router
(its external address and control URL).
- The runtime was last told after its open, after a recheck that changed a
  mapping, or by the keeper's last telling.
- Each part is as the round read it. The source is read with the address the
  round maps, never after its calls to the router: a move during them is the
  next round's. So a move a renewal found and the system's word for it a
  moment later are told once.
- A VPN made the default route moves no mapping and is still told: the DHT and
  the master's probe see the tunnel's address from then on.
- A runtime that keeps the mapping says so as it opens it
  (`UPnPService.will_keep`), and the Docker node only once its peer surface
  listens. A move heard before its keeper runs (while the first mapping is
  made) is then that keeper's first round's to follow and tell, never the
  runtime's as well. The open tells the mapping it made, and the first round
  tells the move: the DHT's keys once, and the verdict asked again within a
  second, which the probe loop's wake or the master's cooldown absorbs.
  Before, the runtime told it too, while the router still led to the address
  of before, and that probe could turn the verdict unreachable.
- A route back after none is told once (`UPnPService.route_lost`), even at the
  address of before: the DHT's keys may have lapsed meanwhile. A round with no
  route tells no move (a mapping it lost is said as a port), and a round under
  way as the route went leaves the telling to the round of the route back.

A renewal also reads the router's external address again (since 2026-12-21,
NET-ADDR-2, B-476). An ISP that hands the router another address moves no
LAN address, and only a discovery read it before. The old address then
stayed the one this node took for its own (`chat_client.public_addresses`).
A change is told as a move. A router that does not say, or says no address
(its WAN down), changes nothing.

**What the DHT's peers see** (DHT-SEEN-1, B-630, 2026-12-25). NET-ADDR-2 also
had the address the DHT's peers see this node at: compared with the router's
in the verdict's local tell, a mismatch being "cgnat", and asked about at a
change. Neither ran outside the tests: libtorrent posts that address in an
alert category the service had not asked for. Before it was switched on, the
three uses were measured on a closed network of 6,000 voters, on libtorrent
2.1.3 and 2.0.11, and the comparison was taken out. It could not tell a
carrier's NAT from a second WAN, a VPN on the router, a first voter that lies
or forged votes, and a reachable node taken for "cgnat" holds its announces
and hides behind relays. What it would have added is little: a carrier whose
routers get public-looking addresses, while the master's probe has no answer
(where it answers "no", the same follows without it). A router whose own
address is private or 100.64/10 says "cgnat" as before (`upnp_heuristic`).
- **Whose word counts** is one rule (`chat_client.public_addresses`): the
  router's, where it names an internet address, and the DHT's only where it
  names none. The DHT's peers are strangers, and 60 packets nobody asked for,
  from 60 made-up addresses, moved the outcome of their vote within a second.
  Where the DHT's word does count, a forger can have this node give one
  chosen peer no verdict, or keep one as a relay client without the knock (a
  client that wants the slot can as well leave the knock unanswered).
- **A node choosing whom to ask for its verdict** gives the DHT's word no
  weight at all: a forged address of the master's would leave the master out.
  It asks, and the master says itself that it stands behind the same router.
- **The alert is heard since 2026-12-25** (`DHTService._peers_see`), and its
  word is checked. It names the last voter's address, not the outcome of the
  vote: with voters that say nonsense, 1% of them named 6 moves of 400 wrong,
  5% 25, 20% 96. The outcome is in the session's own node ids, each drawn from
  it (BEP 42), so an address no id was drawn from is not taken, and one held
  from before goes. The address is then unknown until the next change. The
  ids are read at each keys' cycle too (15 min): the address of a tunnel that
  was put down goes there, which no alert tells.
- **A change asks the verdict again** (`DHTService.set_seen_elsewhere_listener`),
  never the first sighting at an address this node listens on. libtorrent
  holds a vote for each, so a tunnel beside the router is a second address,
  not a move. It asks the probe alone (`ChatClient.probe_again`), at most
  once a minute: the word is strangers', and must not have the node recruit
  relays or tell its directory entry at their pace.
- **The vote is slow on a quiet node.** An outcome turns at 50 votes, or at
  two or more once five minutes have passed since the last, and only while
  the runner-up has less than two thirds of the winner's. In a closed network
  a busy node heard its move after 6 to 20 s, a quiet one after two and a
  half to four minutes.

What the follow does not see:
- a VPN carrying the default route (only the address toward the router can
  be mapped, and inbound through the router does not reach a full tunnel);
- a sleep past the lease with the route kept (on Linux and macOS the
  monotonic clock stops in suspend, so the first renewal after it is late by
  the sleep);
- the media and GENA addresses a queue or a renderer's subscription was
  given before a move;
- `portmap map --pcp`'s mapping, asked once for PCP's 2 hours and never
  renewed or followed (`--keep` holds a UPnP mapping only).

A renewal that finds the router spoken to from another address than its
mappings name follows in the same way: this covers a move the system did
not say. Where the router keeps the old mapping, a node that declares its
port asks for it again at the one instant the router names for that
lease's end (`GetSpecificPortMappingEntry`'s lease), once, and takes no
other; a router that names no end, or holds it still then, is asked at each
renewal. The lease is 10 minutes, renewed at 7.5, so that wait is 10 minutes
at most; it was an hour until 2026-12-16. Past a lease of the move, a
mapping the router still holds at the address left is never removed or
waited for. A router that ignores the lease asked (some IGDv1) may keep it
until the router lets it go, so since 2026-12-21 the declared port's error
names that address as the one this node left, not as a stranger's. A
router that maps only for good (UPnP error 725) gets no mapping, said once
at `warning`. A permanent mapping would outlive the node, and after a move would lead to whoever next holds the
address it left. With no mapping the node announces its own port, and the
probe's verdict at that port stands. The DHT's announces let out again
by a verdict (the gate opening) go at once, not at the keys cycle's next
turn.

**The verdict keeps its port** (since 2026-12-14, P2P-OFFER-1, B-441). The
probe's verdict is the verdict at the port it asked the master to dial back;
the passive proof's, at the port its request's Host names
(`addrs.host_port`), and that proof counts only at the port the node names
now: a request naming another port, or none, moves nothing and never takes
a verdict away. A Host is its sender's to write: a stranger who reaches the
node at any port can name the announced one. So since 2026-12-20
(RELAY-VOUCHER-1, B-459) the proof never overturns the probe's "no" at that
port: there it wakes the probe loop instead, once until a verdict is said,
and the probe's answer is the verdict. A probe that finds no vantage there
afterwards (the master away) leaves that "no" standing: the last probe that
could see the port decides. A relay's knock on a port the probe last found
closed settles through that probe, a minute late at most (the master's
cooldown per key). Narrowed, not closed: at a port no probe has said "no"
about (none could see it yet), the proof is the only evidence there is and
still counts, so a forged Host turns the verdict there until the next probe.
Every consumer asks
"reachable at the port I name" (`ChatClient.reachable_at`): the DHT's own
announces, the relay role (`_relays`), the directory's listing and the
client's own relay need. A mapping lost or moved (a renewal refused, a port
that now leads elsewhere) asks again (`recheck_reachability`): the consumers
hear the verdict at once at the port named now — made at another port, it
is no verdict there: announces held, no relay role, no listing, peer relays
recruited as for an unreachable node — and the probe at that port follows
(one that finds no vantage gives `unknown` there, the best guess, as at any
start). A peer relay's knock on the port its voucher names settles it where
that port answers: the knock is the passive proof there, and the relay lets
the node go (§ D: Peer-relays). The subscriptions this opens are bounded as
an unreachable node's are: at most `PEER_RELAY_K` at once; a recruiting pass
at a port's move, a verdict's change or every `RELAY_SCAN_INTERVAL` (10
min), never at a relay's word (its "reachable" asks the probe again, nothing
more); a relay that let the node go not asked again for the `retry_after` it
names (an hour from `relay_admit`; the client keeps any between 60 s and
24 h); the master's voucher once per stream connect; its call-back once a
minute per key (its cooldown); a port's move only at a mapping's renewal,
the identity's event or a move of the node's LAN address (since 2026-12-16). Before, the verdict was a bare status: after a lost
mapping, until the next probe, the node announced, listed and relayed at its
fallback port, where a client's pinned handshake fails.

An unreachable node, or one reachable only at another port, **suppresses its
own DHT announces** (`DHTService.set_verdict`; a move of the announce port
asks the gate again): a dead address in the DHT pollutes everyone's lookups.
Lookups and the LAN beacon keep working.

Only a reachable node **lists itself in the Worker's capability directory**
(`/node-hints`, where a client whose DHT is dead asks for 20 random
volunteers per capability) — on both runtimes since 2026-12-14
(DOCKER-HINTS-1, B-430). Before, a Docker node read the directory and never
listed itself: the volunteer side shipped on 2026-08-22, when a Docker node
had no verdict of its own. One rule, `node_hints.Volunteer`: not the master
(it publishes `/master-hint`, the clients' last tier, and the Worker refuses
it), an identity, the verdict `reachable` at the port peers dial, something
to offer, and the peer surface answering there — a launcher's listener
held; a Docker node's `answers_as_peer_surface` on the port its host answers
peers on, the check its router's mapping asks too (on a bridge, the
container's own surface, the forward beyond it the verdict's to test). A
bridge node behind a trusted front is never listed: the front's port is the
host's and the peer port the front's plain-HTTP upstream, so nothing in the
container's sight answers as the peer surface, and its reach through the
front is the deployment's word, which the node cannot check from inside.
What it is listed for is one function too (`node_hints.capabilities`):
while it passes on what it holds (the sharing switch and `sync.pass_on` —
every sync, slice and dump route answers 403 otherwise), sync, and per dump
family its dump, else its slices where it serves them; relay with its own
switch, whatever sharing says. With both off nothing is registered. The
DHT's capability keys (`Sautium-cap:mbdump`, `lbdump`, `relay`) read the same
function, each runtime's `_offer` (since 2026-12-14, P2P-OFFER-1, B-440;
before, the DHT held a dump whatever the switches said): a node that passes
nothing on holds no dump key, and the relay key is held while the relay
switch is on, the node may relay (reachable at the port it names, or the
master) and has room (§ D: Peer-relays, adaptive cap). `DHTService.hold_offer` holds each
key the offer names and withdraws the rest, at the same events, and again at
every relay cap step (15 min, both runtimes), the events' safety net: a
switch's read the database did not answer is held there at the latest. A
withdrawn key is not re-announced and lapses at the DHT's own expiry — 45
min after its last announce on libtorrent's storage, another
implementation's on its own: BEP 5 has no withdrawal and libtorrent offers
none (a key whose first announce was waiting its turn on the lane at the
switch's move still goes out, once) — and an entry the directory holds
lapses at its 2 h. The discovery key `Sautium-node` is no
offer: it is the node's presence, announced whatever the switches say
(§ DHT Discovery Strategy).

It is asked at the verdict, which a mapping made or moved asks again, at the
identity's event and at every move of the sharing or relay switch (a Docker
node's `sharing_hooks` and `routers/settings.relay_hooks`, through one hook,
`main._offer_follows`, that has the DHT read the offer too; a launcher's
`NOTIFY sautium_sharing`, `sautium_relay_on` and `sautium_relay_off`), and
renewed hourly. The Worker keeps an entry 2 h (past them the row, address
included, is deleted at whatever is asked of the directory next, a client's
question too: the Worker code of 2026-12-24) and has no withdrawal: a node
gone, no longer reachable or with nothing left to offer drops out at its
entry's end — up to 2 h after its last renewal — and one whose offer shrank
is registered again at once with what is left. A registration the Worker
did not take (or did not receive) is asked again after 15 min, or after
its `Retry-After` where that is later, never sooner, so one renewal that
failed does not drop the entry; a refusal is said once. The address is the
one the Worker's edge sees, never the node's word, and the registration
goes over IPv4 alone: the Worker records the family it sees, and both peer
surfaces listen on IPv4 alone, so a dual-stack host's IPv6 would list an
address nothing answers at. Nodes of one account hold one key (§ Account
System) and so one entry: the last of them to register is the one listed,
and their registrations share the key's daily cap at the Worker.

---

## Data Format for P2P Exchange

The first sketch (2026-03) exchanged a catalog entry per track — album,
genres, the formats a node held — after an artist-UUID overlap report. None
of that travels: the synced unit is the sealed segment bundle, the
inventory is asked by track UUID (the artist axis left on 2026-09-19), and
nothing on the wire describes the author's copy.

### Segment bundle (per track — `POST /api/sync/pull/segments`)
```json
{
  "track_uuid": "...",
  "model_uuid": "...",
  "model_name": "laion/clap-htsat-unfused",
  "analysis_version": 2,
  "provenance": {"chromaprint": "...", "duration_seconds": 382,
                 "grid_version": 1, "is_lossless": true},
  "segments": [{"i": 0, "v": "<base64 float32-LE>", "author_pubkey": "...",
                "signature": "...", "batch_root": "...", "proof": ["..."]}]
}
```

The response's `batches` map carries each root's Worker timestamp, so the
whole chain travels with the records and survives a relay. The provenance
is the material declaration the signature commits to — no format, sample
rate, bit depth or provider. The importer derives the track-level mean
itself. A bundle is of the release's one CLAP model
(`record_sig.SEGMENT_MODEL_UUID`): a holder serves that grid of a track
alone, one bundle a track, and holds no other (it is not in its holdings or
its announce); since 2026-12-21 the gate refuses a bundle of any other
(SYNC-SEAL-2, B-467; P2P-SYNC-INTEGRITY.md § Signed record format). Beside the seals and the grid, since 2026-11-10 the import gate
refuses a bundle holding a segment that is not a unit vector (norm outside
0.99..1.01 — the band of the scores a node derives from its segments) and a
bundle whose `model_uuid` is not the uuid of its `model_name`
(`desktop/sync_client.py`: `UNIT_NORM`, `model_uuid`).

Beside `batches`, every sealed payload (the three pulls and every carry
push) carries an `authors` map, since 2026-11-09 (BIRTH-SYNC slice 2):
`{"<author pubkey>": {"author_cert": {...}, "author_proof": {...}|null}}`
for each author its seals name, the pair a catalogue slice's entry carries.
A server puts in its own certificate for the records it authored (a push
or a share file names none); an author it verified, with the proof its
registry keeps for it (without `mined_at`), as a slice relay forwards one,
while that certificate is in the current format; any other author whose certificate it
witnessed, the newest in the current format, alone. It names no author it
banned or whose proof failed there. The receiver reads only the certificate,
for its witness record (below); older peers ignore the field.

The features and the instruments travel as per-track records
(`POST /api/sync/pull/audio-features`, `/pull/instruments`), each item its
record's fields, `analysis_version`, its seal and the same `provenance`.
Whether a node makes instruments is its owner's switch, "Recognise
instruments" (`enrichment.instruments`, since 2026-11-11: on by default for
the full and standard profiles, off for lite); off, it computes none (it
keeps, and seals after a shed, those it made before), and still pulls,
serves and carries every author's like any category — a lite node takes its
instruments from the network.
Since 2026-11-10 every record kind has a format version of its own
(`record_sig.py`): segments v3, features v4 (the nine fields of
`FEATURE_ORDER` — the zero-shot values are derived by each node from its
segments, and no record carries them), instruments v1 (the tagger's label →
score map; the gate takes only a map a reader can threshold — at most 128
labels, each a short text with a score in 0..1). An older format of a kind
is refused at the gate: a v3 features record's rebuilt v4 payload does not
verify. An imported record of a newer methodology (`analysis_version`)
replaces an imported one of an older — never a first-hand one — and the
planner asks for nothing the importer would drop (`sync_queries.KEPT_RECORD`);
the newest a record may carry is the methodology this release computes
(`record_sig.FEATURES_ANALYSIS_VERSION`, `INSTRUMENTS_ANALYSIS_VERSION`), and
the gate refuses a newer one — a seal over a version no release makes would
replace every imported record of its kind and keep the honest ones out. A
newer release's records reach a node when the node updates. Until then a pull
asks for none of them (`_compute_needed` counts a newer one in an inventory
as none, so it is not asked again), and since 2026-12-23 (KEY-TEMPO-2) neither
does the carry send them: `/health` names the newest features method a node
takes (`features-<N>` among its capabilities; none named is 2), and the pusher
reads it in one function (`sync_queries.features_taken`) — for what counts as
given in the offer and for what it sends. Before, the features a carrier a
release behind refuses would have counted as lacking at every walk, and the
same 500 rarest recordings filled every offer to it. The method of the
features has been 3 since 2026-12-23 (key over the whole track, a finer tempo:
DATABASE_ARCHITECTURE § A record version per kind): a node of an earlier
release takes such a track's segments, instruments and binding and keeps the
features it holds; updated, it takes the new ones when a walk asks about the
track — while the artist has a track that lacks something (`gap_tracks_sql`: a
record of an older method is held, so an artist whose every track is complete
is asked about no more). A carrier takes no 3 over a 2 it holds, by the same
rule. A 2 is still taken, served and carried by every release.
The Docker peer surface serves the inventory and every pull category from
the same shared handlers as the launcher's sync server.

### Lyric vectors (per track — `POST /api/sync/pull/lyrics-vectors`, since 2026-12-12)

LYRICS-VEC-1 (B-401; the owner's D1–D3 of 2026-12-11, LYRICS-1 Option 1):
a lyric's BGE-M3 vectors travel as one sealed set per track, never its text.
Each chunk (at most 3) is a record of its own, `lyrics_vector` v1
(`record_sig.lyrics_vector_payload`): author, track, the sha256 of the
prepared text, the text rule, the model's id and hub revision, the precision
it was computed at (`-` when not recorded), `i/n`, the hash of the vector's
half-precision bytes, and the terms version its author accepted. The item
carries the vectors as base64 of those bytes; no text, no chunk of it, no
LRCLIB id. A release seals and serves only a vector of an LRCLIB text with
its hash; the seal does not name the source, so an imported set is kept as
LRCLIB's on the word of the release that sealed it — a modified node could
misstate it as it could any field; no length threshold (D2); no carry, seed or share file (D3) — the
walk alone moves them.

The terms (LEGAL-TERMS-1): a node seals, serves and pulls lyric vectors only
once its owner accepted the network's data terms (`terms_accepted`). Since
2026-12-13 (TERMS-1) the release carries their text:
`desktop/p2p/TERMS.md`, the newest version (version 2 since 2026-12-23,
TERMS-2: only its clauses on what a signature names and on what waits for an
acceptance changed), in English (alone since 2026-12-14, the owner's
word), its sha256 in `desktop/p2p/terms.TEXTS` beside every older version's,
kept unconverted by git (`-text`) so every checkout hashes the same; the
site's `/terms` is a copy its build checks against it. The owner accepts each
version once in the Web UI — a sheet at the first start that finds the newest
unanswered, Network's Terms row later; Not now leaves the node as before,
under the version it accepted or without lyric vectors, and only
a newer version asks again — and the vectors computed before the first
acceptance are sealed at the notary's next wake, each naming the newest
version accepted when it is sealed. A pull carries the asker's
statements in `X-Sautium-Terms` — per accepted
version `sautium-terms:v1:<version>:<sha256 of the text>:<time>` signed by
its node key, beside the wire v1 signature; the holder checks the newest it
holds the text of against the request's key, does not store the statement
(the request goes to its contact log as any peer request does), answers 403
without one, and serves only sets sealed under a version no newer. The
inventory and holdings say only that a set exists (author, newest stamp,
terms version, and since 2026-12-15 the digest of its seals, which an asker
older than it does not read).

A vector travels as the bytes its holder stores, read off pgvector's text by
one rule (`record_sig.vector_text_values`) that the signer reads by too.
Until 2026-12-15 (LYRIC-SEALS-1, B-463) the serve path read that text as
JSON, which takes pgvector's `-0` for the integer 0: a set holding a
component that half precision rounds to a negative zero (about one chunk in
2,600) was served as `+0` under seals over `-0`, and every importer dropped
it as "seal invalid" at every sync. The seals were right and stay; a holder
serves such a set whole once it runs the fix, and until then an asker that
runs it still refuses the set. A record the import gate drops is said with
the node that served it, by its node id (`served by node <16 hex>…`), never
its address; a share file's or the seed's names none.

**Withheld records** (since 2026-12-13, TERMS-1; the terms' clause 8): a
node serves none of a kind its owner withheld for a track
(`withheld_records`: lyric vectors, segments, audio features, instruments),
on every path of that kind — the pulls (so the carry's push, the seed and
the share file, which read them), the inventory, the holdings filter and
the carry's offer; nothing is deleted, and taking it back serves it again.
The seed's coverage report is read off the same envelopes since 2026-12-23
(WRONG-REC-1), so it names what the bundle leaves out for that reason.
Withheld means not served, not unsaid: the carry's filter still names the
track as held, so no carrier pushes it back, and a peer's cached holdings may
name it for up to five minutes. A withheld track is never an orphan
(`ORPHAN_TRACK_SQL`), so no sweep or removal ends the stop with its row;
a merge takes it to the survivor, and since 2026-12-25 (CANON-LOWS-1) a file
that moves alone off a withheld track takes a copy of it to the other
(`canon.identity.carry_stops`): which file the letter meant is written
nowhere, so both stay stopped, and `withhold list` names both.
Written by hand, `python -m withhold` (`docker exec sautium-backend python
-m withhold …`, or the launcher's backend interpreter in its backend
folder); no page shows it. It stops this node alone.

Who pulls: only a node whose profile runs the text model (Nano never; the
backend says it to a launcher's walk in `user_settings`
`lyrics.searches`). The gate takes a set whole (every chunk, each 1024-d on
the unit sphere, each seal end to end, terms no newer than its owner
accepted). Precedence: a first-hand set is never replaced; an imported one
by the master's (another author's), or by its own author's newer; else the
first kept stays. A first-hand vector made where a peer's of the same text
differs past the precision's threshold (cosine 0.9999 when both are fp32,
else 0.998) logs it, with the author, for its author to recompute; the
node's own replaces it either way. A whole-library LRCLIB drain skips a
track a peer's sealed vectors cover (a set whose seal was shed covers
nothing); its text is asked when it plays or is opened, and the node's own
vector then replaces the peer's. A version of the terms accepted keeps every
older one (LEGAL-TERMS-1): an asker of version n is served sets sealed under
any version up to n.

The unsealed mean-vector pull (`embeddings`, for peers without `segments`)
was removed 2026-11-03: its rows carried no seal, so the peer chose a
track's vectors and nothing named who. A peer without `segments` is asked
for no audio analysis, and a local mean without segments — what that pull
left behind — counts as a gap that sealed segments replace.

### Exchange
```
GET  /api/sync/holdings          Bloom filters: the tracks a peer holds segments or sealed features for, sealed instruments for, and sealed lyric vectors for
POST /api/sync/inventory         track uuids → the sealed analysis (and lyric vector sets) the peer serves for them
POST /api/sync/pull/{category}   segments | audio-features | instruments | track-mbids | lyrics-vectors (with X-Sautium-Terms)
POST /api/sync/offer, /push/{…}  carry: segments, audio_features, instruments, track_mbids
GET  /api/sync/carry-filters     carry: Bloom filters of what the answer to an offer would name (known (track, recording) pairs, held per category)
```

The serve side answers only what an asker uses (2026-11-14): an inventory
names a track only for the sealed analysis a pull would hand over — a row
here without it (a phantom the history or a click minted, an owned file not
analysed yet) is not named, nor a grid without a sealed segment — and the
track-metadata pull (`/pull/tracks`), which no asker ever called, is gone.
An embeddings row of the inventory ends with the digest of its bundle's seals
(since 2026-12-01: md5 over each segment's signature and batch root, in
segment order — `sync_queries.seals_digest`), and a bundle this node's import
gate refused on what its seals cover alone (off the grid, a segment's
dimensions, the unit band, since 2026-12-21 a model other than the pinned
one), every seal of it checking out, is remembered by
it (`sync_refusals`: the track, the digest, the gate's revision
`sync_client.GATE_REV`, the reason): no walk asks any peer for it again until
its seals or the gate change. Such a bundle is its author's own, which any
peer serving those seals serves unchanged; one whose seals do not check out,
or refused on a field no seal covers (its model's name), may have been
altered on the way and is asked for again of whoever offers it. A lyric
vector set likewise since 2026-12-15 (LYRIC-SEALS-1): its inventory row ends
with the same digest over its chunks, and a set refused on its text rule, a
vector's dimensions or the unit sphere, every chunk's seal checking out, is
remembered by it; a set whose seals do not check out never is — B-463's ten
were sets served wrong under seals that never changed. State about records,
never about peers; a peer older than the digest is asked as before.
`/offer` still answers by existence: its taste filter is the carrier's own
catalogue, so closing it is a carry-design change. Since 2026-12-08
`/carry-filters` publishes the same answer as a Bloom filter over the
catalogue (§ "Carry", the carry filters).

---

## Security Considerations

### Phase 1–3 (MVP + sync)
- Ed25519 identity (portable, deterministic)
- Connect/Disconnect kill switch (the user stays in full control)
- Metadata only (never file paths)
- Rate limiting on inbound peer requests
- Self-signed ECDSA P-256 TLS for all P2P traffic, pinned to the node key
  (2026-08-24): the cert's binding extension is the node's Ed25519 signature
  over the TLS key, verified on every client handshake — an impostor cannot
  answer for another node's pubkey, so quotes/health/vouchers are only ever
  trusted from the key that owns the channel

### What a node takes of a peer's word (2026-12-23, PEER-INPUT-1)

One rule each, on both runtimes, read before anything is kept
(`desktop/p2p/wire.py`; `tests/test_peer_input.py` refuses a reader beside
them):

- **A time a peer names** (`wire.peer_time`): text with an offset, from 1970
  to tomorrow — a computer's clock starts in 1970, and a board with no battery
  says so until it hears the time. A chat message's future is cut to now, as
  before. A row an earlier release stored outside it reads as the nearest end
  of what a date holds (`wire.readable_sql`) and closes no list it stands in;
  a binding of such a time is not served.
- **Text and JSON** (`wire.storable`): no NUL, no lone surrogate, no number
  that is not one. A request's body is an object of such values
  (`wire.json_object`), whole within 30 s and a second per 32 KiB of its length
  on both surfaces, else 400 or 408; one that declares more than its route takes
  is a 413, unread. What it asks about by uuid is uuids (`wire.uuids`), else 400.
  A carry push alone is taken apart by its importer, which leaves out the item
  the database would not keep.
- **A key and a signature** of a sealed record, and of the timestamp it names,
  are their 64 and 128 lower-case hex characters
  (`sync_client._signed_as_written`).
- **A Merkle proof** is spelled as `merkle_tree` spells one, of at most 64
  steps (`record_sig.PROOF_MAX_STEPS`): asked of its text, before a hash. The
  longest an honest node makes has 18 (`sign_audio.MAX_RECORDS_PER_BATCH`,
  1,350 bytes). The pulls leave out a stored record past it, its bundle or
  lyric set with it.
- **A bad item is refused alone**, with a warning that names the key it came
  from and never what it said: a line of a history page, an event of a report,
  a record of a page, an artist of a slice answer, a message in the master's
  mailbox — which is acknowledged; one the database was away for is not, and
  comes again. One friend, frame or notice that fails ends no other's turn: a
  frame that raises counts among its relay's refusals (`_over_budget`).
- **No request to a peer follows a redirect**: the peer protocol has none.
- **How much** (`desktop/p2p/intake.py`): a walk run takes 1 GiB of pull
  answers from one peer (its key) and 2 GiB from all, counted unpacked. It
  ends at a page: what came stays, the next run asks for the rest, and a peer
  that spent its share is not pulled from again in that run. With under 5 GiB
  free on the database's disk nothing is pulled and no carry push is taken
  until 6 GiB are — read before every page; the owner's scan, analysis
  and imports go on. The process that asks peers keeps the condition in one row
  (`user_settings` `intake.no_room`, with its start), from which the notice
  `network.no_room` is drawn while the node shares. On Docker
  Desktop the free space read is its virtual machine's disk. The slice cycles
  have their own bounds and stand outside this one.
- **How much of one answer**: a pull names 500 tracks at most in every
  category; a segments answer holds whole bundles within 48 MiB (one that is
  more by itself is left out, not in the way of the rest), a bindings
  answer 5,000 rows. The filters a walk keeps of its peers hold 48 MiB in all,
  the last met first (`sync_walk.KeptFilters`).

**The launcher's ports.** A peer port the machine refuses at the start
(another program holds it, Windows keeps its range back) has a spare: drawn
once, kept beside it in the config (`p2p.spare_port`,
`p2p_manager.settled_port`) and chosen before the mapping, the DHT, the beacon
and the chat name a port; Windows' firewall lets the program in, whatever its
port (`desktop/windows_firewall.py`). The first stays the node's: the
next start that finds it free is back on it, so a forward made by hand holds.
What names the other one lapses by itself, and a peer is known by its key, not
its port. The LAN
beacon's UDP 19002 refused leaves the node without LAN discovery until the
next start, the rest of P2P as it was.

### Phase P4 (Chat)
- E2E encryption with NaCl Box — passwords/keys never cross the network
- Mutual invite exchange — a leaked invite code grants no friendship
- Email verification is optional — the Worker acts as a CA, not as a relay
- Friend blocklist — blocked friends cannot send messages

### Identity scarcity + identity-bound requests — SHIPPED 2026-08-17 (phases 1–6)
- Identity certificate v2 from the Worker (`method: pow|email`, pinned
  difficulty), a background-mined ~2 GiB Argon2id proof for pow
  identities, a per-node identity registry (`p2p_identities`) with lazy
  one-time proof verification, the invite-token gate demanding the proof.
- Sync, MB and LB endpoints (`/api/sync/*`, `/api/mb/*`, and `/api/lb/*`
  since 2026-09-20) accept **wire format
  v1** signatures (`X-Sautium-Peer-Pubkey/-Ts/-Sig`, ±60 s, bound to the
  recipient's pubkey) and the `X-Sautium-Peer-Cert` introduction; unsigned
  requests remain the anonymous lane. Both surfaces answer
  `X-Sautium-Peer-Identity` / `X-Sautium-Peer-Lane`. In the golden age the
  lanes share one set of limits; the admission gate and pricing shipped
  2026-08-18 and run in shadow (`p2p.gate_mode`) — the would-be price is
  computed and logged, nothing is charged. Format + vectors:
  P2P-SYNC-INTEGRITY.md § "Wire format v1", `tests/p2p/vectors/`.
- Since 2026-12-10 (LASTFM-WORKER-1) the network's Last.fm proxy
  (`worker/lastfm.js`) reads the birth certificate as the notary does
  (`worker/birth.js`): a node reaches Last.fm only by its certificate and
  its key's signature on each request, so a node with no account has no
  Last.fm; each key has a share of the network's calls, the keys born in
  the last seven days sharing half of the lookups; a session the person
  connects is bound to the key that earned it (its ticket), so a node asks
  only for its own account. DATABASE_ARCHITECTURE § External services.
- A node whose certificate the authority did not give (not reached, or not
  answering) asks again at the failure's own deadline, 5 minutes on and
  twice as far each time up to an hour (`birth_cert.RETRY_FIRST_S`), never
  before the wait a 429 named, on both runtimes; a certificate a route
  stored meanwhile is taken at once. Since 2026-12-11 (CERT-ON-REACH-1) the
  launcher, whose start until then was its only ask in a session, also asks
  at an event that says the internet answers again — the DHT filled from
  nodes that answered, the master's wake stream connected, the verdict
  turned reachable — when its last ask did not reach the authority, never
  sooner than a minute after it (an ask the authority refused waits out its
  deadline); at the certificate's arrival its identity worker starts and
  the start's pickup runs (the setup wizard's Last.fm request opened its
  page then too, until the step left the wizard, 2026-12-22).

### Witness records — SHIPPED 2026-11-02 (BIRTH-SYNC slice 1)
- Every node keeps a local record of the identities it meets: for each
  foreign identity with a valid certificate, the first sighting of each of
  its certificates on each channel (`p2p_witness`, `desktop/p2p/witness.py`)
  — introduced to this node by a signed request, met in an accepted token or
  grant handshake, or dialed by it (a probe). Each row keeps the certificate
  exactly as the authority signed it, the node's own clock, the node's
  signature over the statement and a self-contained copy of the Worker stamp
  of the batch it rode: evidence of when the node first saw whom, for the
  witnessed age the trust design rests on. The database refuses to change or
  delete a row. The record is never shared — not in the sync protocol, a
  share export, the seed or a support bundle; life data in a backup — but a
  certificate it holds, alone, travels in the `authors` map of the sealed
  payloads its author's records ride (since slice 2, below): the newest one
  of an author whose records the node serves, never its channel, time or
  deliverer.
- `/health` carries `birth_cert`, the node's own certificate (never its
  proof; the Worker publishes certificates by key anyway), so the node that
  dials it can witness it. Older peers ignore the field.
- Since 2026-11-09 (BIRTH-SYNC slice 2) a fourth channel, `carried`, lets
  two nodes that never meet witness each other. A peer's sealed payload
  carries an author's certificate in its `authors` map (above), and the
  receiver records it after the import, only for an author with a record
  whose seal verified there (a segment bundle credits its author only when
  one key sealed all its segments, as an honest one always is — since
  2026-11-09, TRUST-2). `via` is the peer that delivered it: the pulled
  peer's TLS-bound key, or the key that signed the push; a sighting a key
  banned here delivered is refused (a ban row, or a proof that failed here).
  The receiver takes the certificate alone, checked as on every channel. It writes no
  identity-registry row, and evaluates no proof. A share file, or an
  unsigned push, is no sighting. The deliverer is never carried by its own
  payload — a pusher is witnessed through its push's introduction, a pulled
  peer through the probe — while another author's record riding in it
  carries that author's certificate.
- Design: P2P-SYNC-INTEGRITY.md § "Witness records".

### Future
- Bandwidth limiting

---

## P2P-facing settings

The record behind the settings a node's owner sets for its part in the
network — moved here from CLAUDE.md on 2026-12-05.

### The settings, their defaults and what each one gates

**P2P-facing settings** (all in `user_settings`, defaults in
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

## Design Decisions (lessons learned)

| Decision | Rationale |
|----------|-----------|
| **libtorrent over pure-python kademlia** | kademlia is incompatible with the BT DHT; it would mean growing a private network from zero |
| **HTTP+JSON+gzip over custom binary** | Same protocol as sync; debuggable with curl |
| **Per-artist DHT announces** | Precise lookup without broadcast, natural scaling |
| **Deterministic identity (Argon2id)** | Same username+password = the same node on any device |
| **Mutual invite exchange** | A leaked invite code grants no friendship — both sides must confirm |
| **Email as convenience, not trust root** | The Worker delivers and flags a verified badge, but the mutual exchange stays P2P |
| **Smart seed reuse** | 1 DHT lookup + 1 inventory call instead of N lookups for N artists |
| **Random P2P port 20000–29999** | Avoids collisions between instances on one machine; persisted in config, a spare beside it for a start the machine refuses it (2026-12-23) |
| **Event-driven chat delivery (SSE + direct HTTP)** | Polling cost ~8s of latency; SSE + direct push is instant |
| **Persistent DB connections in long-lived services** | ChatService with a per-call connection cost 2s per message |
| **alert_mask += dht_operation_notification** | Without it `dht_get_peers_alert` is silently never emitted (libtorrent gotcha) |
| **libtorrent 2.1+ `peers()` compat** | Returns `(ip, port)` tuples instead of objects — handle both |
| **Idempotent enrichment** | Every enrichment task must be safe to re-run — a correctness property, not an optimization |

---

## Open Questions

1. **Embedding quantization**: is quantizing the 512 floats for transfer
   (float16, int8) worth it? Bandwidth saved vs precision lost.
2. ~~**Conflict resolution**: when two peers hold different Last.fm tags for
   the same artist — who is "right"?~~ — MOOT (2026-09-19): Last.fm data no
   longer travels (§ "Last.fm data is node-local"); a node holds only what
   Last.fm told it.
3. ~~**PyInstaller + libtorrent**: does bundling the C++ extension (.pyd)
   into the .exe work well?~~ — MOOT (2026-09-14): freezing was rejected
   outright. Both packages carry a private CPython and pip-install
   libtorrent into it like a checkout does (PROGRESS.md § "Desktop
   packaging"), so no extension is ever bundled into an executable.
4. ~~**DHT announce rate limits**~~ — ANSWERED (announce storm, 2026-07):
   25 announces/s produced timeout bursts near the END of the paced window and
   for ~a minute past it. Since 2026-08-24 the tail drips one key at a time,
   ≥3 s apart (`dht_service.MIN_ANNOUNCE_SPACING`): 300 initiations per
   15-minute entry lifetime, half of them the tail's. Announce-on-behalf
   (phase D) adds at most the client cap — tens of keys — which fits that
   budget. Since 2026-09-07 the rate is a property of the traversal lane,
   shared by tail announces and rare-artist lookups (the lookups used to run
   20 traversals at once, outside every brake), and the tail itself is gated
   on the size of the network — "Two keys" above.
5. **MB slice replication and freshness** — answered 2026-12-25
   (SLICE-FRESH-1, "Closed for its dump" under E below): two generations of
   one name's blob coexist in the network, a name's FIRST answer is whoever's
   comes first (replicas are asked first), and a held one is renewed by a
   versioned request once an event of the node's own has outrun it.

---

## Deferred — deliberate pauses, not a roadmap

Out of the shipped phases: uptime-ratio and passive uplink measurement as
relay-selection criteria (no data source); the taste profile for finding nodes with similar taste (carry
turned out not to need it — the phantom catalogue materializes it); the
phase-A wake channel that grows linearly with the network ("alive only while a
support thread is"); the mbid bridge for the "recording matches, uuid does not"
class (price: a new seal format — segment v3 is the chromaprint-only payload
of 2026-09-18 — and re-signing the corpus).

---
## Shipped network phases (2026-08)

Chronology and reasoning below. Every phase extends THE SAME `/api/relay/*`
and sync contracts — no new transport was introduced.

### Relay forwarding — SHIPPED 2026-08-02

A pair where BOTH sides sit behind CGNAT had no channel at all: the message
existed only at the sender, there is no reachable stand-in (in torrents that
case is masked by replication — here there is nothing to mask it with), so the
retry looped forever and neither side could see it.

Closed by **forwarding**, not storage. The relay is a pure forwarder:

```
A --POST /api/relay/forward--> R
                               R --SSE {type:"deliver", envelope}--> B
                               R <--POST /api/relay/ack------------- B
A <--{delivered, ack}--------- R      A verifies B's signature
```

Both actions are outbound, so they work from behind any NAT; the relay is
needed only by the side that RECEIVES — the sender needs nobody. The envelope
is byte-for-byte the body of `/api/chat/message`, so at the recipient it is a
literal replay through `handle_incoming` (same decryption, same `message_uuid`
dedup).

**The receipt is end-to-end.** The ack is the recipient's signature over
`sautium-delivery:v1:{message_uuid}:{sha256(ciphertext)}`. The relay can
neither lie about delivery (it has no private key) nor slip in its own
envelope (a forgery will not decrypt, so no signature appears). `delivered`
flips only on a verified signature. Since 2026-11-03 a message's uuid and
time travel inside its box with the text (`desktop/p2p/chat_wire.envelope`):
an earlier ciphertext replayed under a new uuid does not open as one, and a
uuid repeats only for the same message in the same thread — anything else
under it is refused, and gets no receipt. Since 2026-11-07 its sender's
signature travels there too, over who wrote it to whom, its uuid, time and
text (`chat_wire.message_statement`), and a message without one is refused;
the receiver keeps it with the row, so a history export gives each message
back under its own author's signature, and an import takes a line as the
importer's own only under the importer's own signature — a friend can write
nothing into the thread as written by us. A history export is read in pages
(`chat_wire.export_page`: at most 2 000 messages or 4 MiB of ciphertext, each
page after the cursor the one before ended on — the requester keeps one per
answering node —, the exporter's undelivered outgoing messages whatever the
cursor), and an exporter marks delivered exactly the outgoing messages a page
carried.

**The relay stores nothing** — not a row, not a table. Its only state: an
in-memory future while it waits for the receipt (`FORWARD_ACK_TIMEOUT = 10 s`)
and a queue of envelopes per stream (`wake_registry.QUEUE_MAX = 100`). No TTL,
no prune, no disk quotas, no reconciliation. Recipient not connected → 409
immediately rather than a timeout: the sender should know at once that waiting
is pointless. An envelope goes to every stream of the recipient's key; the
first receipt answers the sender, and a later one finds no forward waiting (a
404 the node ignores).

Mirrors: `backend/routers/peer_chat.py` and `desktop/p2p/sync_server.py` — any
reachable node becomes a relay with no protocol change; the stream
registry both use is one module, `desktop/p2p/wake_registry.py`, and what both
spell alike (the receipt and voucher statements, `FORWARD_ACK_TIMEOUT`) is in
`chat_wire`. The CLIENT side — forward, receipt check, the wake streams a node
holds, the relays it recruits while unreachable — is one module on both
runtimes, `desktop/p2p/chat_client.py` (the Docker node's since 2026-11-17: until
then it held no stream and delivered nothing, and its relay role assumed it was
reachable; now the role follows its verdict, as a launcher's).

**Deposit/collect (a mailbox) — CANCELLED** as the network's delivery path
(2026-12-05: still so; one mailbox exists for the master alone — a message to
Support that no direct path delivered is parked, still E2E-encrypted, in the
master's Worker mailbox and is "kept", never "delivered", until a proof,
`chat_client._mailbox_deposit`; and the master is a host-networked Linux node
since 2026-11-30, no longer a laptop). The reasons, recorded 2026-08-02:
(1) the master is the maintainer's laptop, not infrastructure, and a network
whose guaranteed delivery rests on one machine is client-server with a P2P
façade; (2) to DELIVER a message you do not need to store it — the mailbox
solved two different problems (transport and persistence) and dragged in all
its machinery for the second; (3) in a multi-relay world it creates rendezvous
("where is my mail"), the "relay B offline while B is online" case, and false
expectations of delivery.

If store-and-forward is ever needed, build it **not** as the recipient's
mailbox but as the sender's **outbound proxy** ("my relay keeps pushing my
outbox for me"): a node always knows its own relay, whereas someone else's
would have to be found — so rendezvous disappears. Even that is unnecessary
today: the sender's queue IS an offline buffer (`delivered=FALSE` + endless
retry), and `import_history` fills in what was missed on both sides at first
contact. The only real hole is "A and B are never online at the same time".

### Carry — push-seeding audio analysis — SHIPPED 2026-08-02, v4 2026-08-07

Sync is **pull-only**. So a node that accepts no inbound connections takes from
the network and gives it nothing: there is nobody to connect to it. Its own
analysis of the rare tail — precisely what nobody else holds — dies with it.

What is fixed is the direction, not the trust. A signed record is
self-authenticating, so anyone may serve it; the carrier still runs it through
the **ordinary import gate** (`sync_client.import_pushed`), where unsigned
material is dropped — there is no "friends only" condition and none is needed.

**Only audio analysis travels.** v1 carried the artist layer and was replaced
within a day: every bio/tag/similar is a Last.fm fetch by name, reproducible on
any node for two API calls, and importing similars minted stub artists straight
into the carrier's phantom-canon feed (unsolicited canonization plus slice
fetches). Audio analysis is the opposite: GPU work with no external source.
`genre_descriptions` is Last.fm too → it does not travel. Since 2026-09-19
none of it travels over the pull protocol either (§ "Last.fm data is
node-local"). Listening statistics are the exception by licence: since
2026-09-20 they come from ListenBrainz (CC0) and travel as signed
per-artist slices (§ "LB slices — a second dump family").

**What is offered — an analysis by its track's own id.** `get_pushable_tracks`:
sealed segments **AND** a first-hand source (`analysis_sources NOT imported`)
**AND** a recording to name the track by — the canon matcher's sealed
`track_mbids` binding (owned files) OR a MusicBrainz tracklist row's own
`recording_mbid` (a phantom minted from the MB tracklist: its slot IS the
binding, the matcher never saw it) **AND** a trustworthy identity — a canon
primary artist (an MB anchor neither `phantom` nor the AI canon's `ai`, a
judgment: since 2026-12-14, B-433; the canon raises either to
`overlap_verified` when content verifies the same pair, and a `phantom` one
its own files' recordings credit — since 2026-12-19, B-487: an owned artist
anchored only by the phantom canon, before his files came, was never
offered) OR an MB-native recording (the slot's
recording under an RG-anchored album whose group no AI gave, nor minted off
the AI's link of its artist: MB's own recording needs no artist guess
to vouch for it, and the stream enricher already refused audio whose length
disagreed with MB's). Until 2026-08-25 the gate read `track_mbids` and the
owned-file seal only, so first-hand lossless-stream analysis of 1659 phantoms —
the discovery tail carry exists for — never entered an offer.

**No album condition (since 2026-12-08, CARRY-BY-ID-1, the owner's argument
of 2026-12-07).** Until then the offer also asked a sealed tracklist row under
a sealed RG-anchored album — "the full canonized snapshot". A track's id holds
no album (`uuid_utils.track_uuid`), no record names one, and the receiver
never read those seals: the condition was the pusher's filter alone, and it
held back what an edition gives that MusicBrainz's numbering lacks. On the
master's data (2026-11-30) it held back 5 530 first-hand sealed tracks, 1 671
of which pass both track-level conditions above (the rest an artist anchored
by a guess with no MusicBrainz slot). To push an owned track's analysis it had
the signing pass write a copy's tags into `album_tracks` (the materialiser,
2026-09-03) and seal them; COPY-SLOTS-1 spent six review rounds placing those
rows. Both went with the condition (delta 093): `album_tracks` is MusicBrainz's
tracklists only, and an owned album's tracks are its files'. A damaged id
needs no gate either: the carrier answers with ids it holds, so an id only the
pusher holds (a raw tag's, a wrong one) is never asked for, and a push of it
is not taken (`wanted_for_push`). v2 carried only track + analysis and the
carried rows were orphans; that holds still — the carrier takes only what
lands on a track it already has.

The seal that supports the gate: `track_mbid` (recording:confidence:
matcher_version — the matcher's methodology that made the binding, since
2026-11-19). The `album` and `album_track` kinds (the album and its slot,
sealed by the materialising node) were retired with the condition, their one
reader: their columns, guards and indexes went in delta 093, and a seed v4
bundle, which carried them, still imports (its seal columns are not read).

A trap caught by the re-serve check: `created_at` IS the seal's fetched_at
slot, so importers PRESERVE the author's `created_at`; a local `DEFAULT now()`
would break verification for every subsequent recipient.

**v4 (2026-08-07): the offer speaks recording MBIDs, the transfer speaks track
UUIDs, and the carrier answers ONLY with uuids it already has.** The carrier's
phantom catalogue (~20× owned, grown from its own discovery graph) IS the taste
profile — no separate mechanism needed: a recording it has no row for is a
recording it never cared about, and nothing is minted to hold it. A recording
names a track there by a MusicBrainz tracklist slot or by the track's own
binding (`track_mbids`, since 2026-12-08: an owned track whose album holds no
slot of it is found so; `wanted_tracks`, `wanted_for_push`). The double
key buys both guarantees at once: an MBID exists only for canonized material
(canonicity), and a uuid match means the author's seal (which binds track_uuid)
survives re-serve (integrity). Both mismatch classes die quietly on the right
side: "same name, different recording" is cut by the MBID join;
"same recording, different name" never leaves the pusher, which holds no such
uuid.

The v3 structural transport (albums/tracks/album_tracks/artist_mbids
categories, the identity-recompute functions, their importers) was DELETED —
git history holds it; the carrier's skeleton already has structure, covers and
canonized artists from the MB mint, and they are more canonical than the
pusher's. The artist_mbids seal layer (a v2 legacy: columns, trigger, kind,
2596 signatures) went with its transport — the canon gate reads confidence, not
a signature — and the album/album_track seals on 2026-12-08 (above). Analysis lands in a ready socket — the same "best case" measured
earlier (15/15 radio-eligible with zero canon work). The pusher serves the
wanted uuids through the ordinary pull handlers, which naturally return only
what it holds. An empty carrier (a fresh node before discovery) takes nothing —
honestly so; its profile will grow. A node whose owner switched the phantom
layer off (`discovery.phantom_layer`) or removed it is not a carrier. The
master with its dump (2.9M phantoms) is a de-facto broad carrier, the
network's safety anchor.

**The "don't send what they already have" filter** is two steps: the
carrier's carry filters, then the offer/answer round (16 bytes per recording
to ask against ~46 KB to send blind).

**The carry filters (since 2026-12-08, CARRY-OFFER-1, B-311).** Until then
the pusher cut its rarest 500 first, with no offset and no memory: a carrier
that held those 500, or did not know them, answered nothing every round, and
on the master 35 458 of the 35 958 tracks that pass the gate were never
offered to anyone. Now a carrier that speaks `carry-filters` publishes what
its answer would name, `GET /api/sync/carry-filters`
(`sync_queries.build_carry_filters`, `carry_filters_answer`), as Bloom
filters (1 %), in two parts with a version each:

- **`known`** — the (track, recording) pairs an offer can reach (a tracklist
  slot's or the track's own binding's recording, `_recorded_tracks`, the very
  fragment `wanted_tracks` matches by) whose track an answer would name, less
  the pairs it holds whole (its records, and a binding of the track or of
  that recording — nothing of them is ever asked for): every pair
  while the phantom layer is on and the carry room not spent; else those of
  the owned tracks and of those already carried or holding its own analysis
  (`_TAKEN`); none at a carry limit of 0. Keyed by the pair
  (`carry_pair`: the md5 of both ids as a uuid), because an offer reaches a
  track only through a recording it is known by here, and a binding lands
  only under one no track binds here (`wanted_for_push`,
  `_BINDING_LACKED`: the importer keeps a recording's binding where it is;
  until 2026-12-19 the answer read the track alone, and a slot whose
  recording the owner's file binds under the file's title was asked, pushed
  and kept out every walk — the same 86 and 40 bindings both ways, B-487): a track known only under another
  recording, or only by a binding the carrier would refuse, never moves, and
  keyed by the track it held an offer place for good. A room with something
  left counts as open, though one answer takes only that much of it.
- **`held`** — per carry category (segments, features, instruments, binding),
  the tracks that do not lack it (`_LACKS`, the answer's own test for a
  record). The answer asks a binding through a recording (`_lacks_through`),
  so the binding's part holds the tracks that lack none through any of
  their places and, since 2026-12-19, the pairs no binding lands through —
  a place whose recording another track binds here (`_held_sql`): a track
  with one such place and another bound nowhere is offered a binding
  through the latter alone. A pusher of an earlier release reads its
  tracks as before.

The pusher (`sync_walk._push_to_carrier`) reads them only when it may have
more recordings to offer than one offer takes (`offer_is_cut`). Going down
its candidates rarest first, it keeps of each the recordings whose pair the
`known` part names, and the track only while it lacks something the pusher
can give (segments always; features, instruments when it holds them sealed;
its binding only under a recording the carrier knows it by and holds no
binding through) by the `held` parts (`_carrier_takes`). The offer is cut at 500 **recordings** — what the
carrier reads (`wanted_tracks`), sent in the candidates' order (until
2026-12-08 the cut counted tracks and the recordings went sorted, so a
track with two recordings pushed a rarer one's past the carrier's cut). A
test holds the filters to the answer, state by state
(`test_the_filters_say_what_the_answer_names`).

- **Sizes, on the master's data** (the 11-30 clone, 2026-12-08). Measured
  keyed by track: 3 346 025 tracks, 5.1 MB of JSON, 3.9 MB gzipped, built in
  24 s on an x86 laptop (a Pi takes a few times that); the held parts 42k
  tracks each (33 847 bindings), 189 KB gzipped together. Keyed by pair the
  known part holds at most 3.79M (3.76M slots and the bindings), so about
  4.5 MB of bits, 6.1 MB of JSON and 4.4 MB gzipped (scaled, not measured).
  A reply is bounded at 16 MiB (`api_client._PEER_BOUNDS`). A known part
  past 9 MiB of bits (`_KNOWN_MAX_BYTES`, ~7.8M pairs) is published as
  unbounded (`"pairs": null`, a warning in the carrier's log; its scan is
  skipped), and a pusher then reads the held part alone: offered the rarest
  the carrier lacks, though one it does not know spends a place as in the
  base offer, so the Bounds below do not hold for it. The held parts fit
  the rest of a reply up to ~650k tracks a category (the master: 42k).
- **Versions and rebuilds.** A part's version is the digest of its bits,
  so a rebuild that changed nothing keeps every pusher's copy, and a
  version tells nothing of the counts behind it. No request builds: the
  first is answered 503 with Retry-After while the filters are built; later
  ones are answered from the last build, each answer's bytes rendered once
  per versions and form (`carry_filters_answer`). A request starts the next
  pass of the upkeep when the last began 5 min ago. A carry import that
  landed starts one at once, its held part rebuilt whatever the trigger
  shows (`carry_filters_moved`), while a pusher read the filters within the
  hour, so a pusher's next round reads what its last push gave even of a
  carrier nobody else asks. One pass at a time, on its own thread and
  connection (`_carry_filters_upkeep`), one more after it when asked for
  meanwhile. A pass rebuilds a part
  when what it is drawn from moved, by its switches (carrying, phantom
  layer, room open) or its tables' row counts and writes
  (`pg_stat_user_tables`: a re-keyed slot changes no count). The known part
  is rebuilt at most hourly (`_KNOWN_REBUILD_MIN_S`) unless a switch moved.
  No timer: a carrier nobody asked within the hour builds nothing, so what a
  request reads is as old as the pass the last request or landed push
  started. A stale part
  costs wasted places or a phantom taken late, never a wrong push.
- **The pusher keeps** the filters of the carriers it met last, while their
  bits fit in 48 MiB (`CARRY_FILTERS_KEPT_BYTES`). It uses them while fresh
  (`HOLDINGS_MAX_AGE_S`, 15 min), then asks again naming both versions (an
  unchanged part is a stub), and asks for the held part again after a push
  the carrier imported from. Nothing else is kept: no offset, no table, no
  memory of a round.
- **Bounds.** A false positive in `known` spends offer places on a track
  the carrier will not name. A pusher with N candidates the carrier does
  not know loses about N/100 places a round, so the window still moves
  while N stays under ~50 000. A false positive in `held` leaves a track
  out while that filter stands; its positions are the id's own bits.
  What still holds a place for good is a record the carrier names and its
  import gate refuses every time, for example an older record format after
  a bump. The carrier keeps no memory of those, and such a pusher's whole
  offer is refused anyway. A binding whose recording another track binds
  on the carrier was one until 2026-12-19 (B-487); a carrier of an earlier
  release still names it, and a pusher of one, reading the binding's held
  part by its tracks alone, still offers a track that lacks a binding only
  through another of its places and a record it cannot give.
- **Older carriers are unchanged.** A carrier that does not speak
  `carry-filters` is offered the rarest as they stand, cut at 500
  recordings. One that does and gives no readable answer (a 503 while its
  first build runs included) is offered nothing that round. Neither is sent
  features of a method it does not name (§ the record versions above).
- **Exposure (2026-12-08).** The `known` part tells which recordings a
  carrier would take, and through `held` what it holds of them. A carrier
  that carries nothing publishes empty filters. This is no new class of
  exposure: anyone could already learn the same by offering recordings to
  its `wanted_tracks`, and the holdings filter has always published what it
  holds. The filter only makes the reading cheaper, and it is
  probabilistic. It is served under the same switches as the offer.

**Budget** is
`sync.carry_limit` (2000 tracks ≈ 92 MB by default), counted honestly — only
tracks with imported analysis, of any kind, and no file, leaving out a track
that holds analysis of this node's own (what joins a phantom it streamed
itself spends no room, and is taken whatever the room; since 2026-11-11). It
is now the second belt; the first
is the phantom intersection itself. **Provenance is never erased**:
`_drop_protected` keeps segments off tracks that already hold a grid — a
first-hand source, a sealed grid, or an unlinked one on an owned track
(`sync_queries.HELD_EMBEDDING`, since 2026-11-10; an imported grid a shed
unsealed is replaced by its author's sealed version; since 2026-12-21 a grid
is held only of the served model, and one of another model — a peer's, taken
before the gate refused them, or this node's own — is a gap, an imported one
replaced by the served grid when it lands, a first-hand one never touched)
— verified by pushing a
node's own rows back to it, 0 imported. **The announce tail means "I hold
analysis"** (`ANNOUNCE_TAIL_SQL`, by the same held rule):
the announce mirrors what a node can actually serve rather than file ownership
— it covers carried rows (the author suppresses its own announces, so the
carrier is its only DHT address), stream-derived analysis, and first-hand
analysis orphaned by a prune; a file with no analysis advertises nothing a peer
could take. **Carried rows cannot be deleted by accident**: both phantom-track
deleters (`_reconcile_phantoms`, `prune_missing_files`) unconditionally spare a
track that carries embeddings.

A side effect accepted deliberately: the carrier's background Last.fm
enrichment will fetch bios/tags for carried artists on its own (since
2026-08-25 the bio step gates on engagement, an MB anchor or a similar
edge, so a carried artist qualifies only through one of those; similars
are engagement-gated, so there is no blowup). This is "a relay accumulates data it can use itself": a carried artist
becomes visible in the carrier's search, and carried phantom tracks with
segments are material for its discovery.

Mirrors: `desktop/p2p/sync_server.py` and `backend/routers/sync.py`. Docker
mounts `./desktop:/app/desktop:ro` and uses **the same**
`sync_client.import_pushed` rather than a copy of its own — a second copy of a
signature-verification gate is the copy that eventually drifts open.

### D: Peer-relays — SHIPPED 2026-08-06

The master stopped being special: any reachable node is a relay now, and
delivery no longer rests on one laptop. The forwarding protocol did not change
— the roles around it did.

**Trust is voucher-only** (no new tables, no new rights). A CGNAT client
subscribing to a stranger's wake stream presents a **voucher** — its own
signature over `sautium-relay-voucher:v1:{client}:{relay}:{until}`. One
signature does two jobs: it authorizes the subscription (in place of the
friendship that does not exist with a stranger) and it is the proof the relay
hands to senders at `GET /api/relay/voucher` — a black-hole impostor announcing
someone else's invite has nothing to answer with. The relay_pubkey inside the
payload means a voucher issued to one relay cannot be presented by another;
`verify_invite_code` binds the invite's hash to the client's key (the name
before `#` is the client's own); `until` bounds the authority's lifetime
(24 h, re-issued on every reconnect until 2026-12-20; since, a peer relay's
is handed out by the client's voucher book: 2 h at first, the same `until`
on a reconnect, 24 h at a renewal — "The voucher book" below). The voucher
registry is in-memory: a relay restart simply has clients re-issue. Since
2026-11-03 a voucher is not all a stranger needs: its slot is taken only
while the relay switch (`p2p.relay_enabled`) is on and for an identity the
gate has verified (its certificate and proof ride the subscription), and with
the switch off a friend's stream is its chat stream, announced for nobody and
said so (`X-Sautium-Relay: off`: a client that came for a peer relay lets it
go); switching off ends the slots held (on a launcher through
`NOTIFY sautium_relay_off`; each move of the switch is said, on
`sautium_relay_on` or `sautium_relay_off`, for the directory's listing).

**Announce-on-behalf.** The BT DHT does not verify infohash ownership — that is
the feature: the relay announces `Sautium-user:{invite}` for every registered
client (`_client_invites` in both DHT services, on the same paced cycle) and
withdraws the announce the moment the SSE closes — presence in the DHT becomes
real rather than a 15–30-minute ghost. The sender finds the client through the
UNCHANGED `lookup_user`: `_lookup` has always merged every announcer of one
key, so K relays come back as N candidates for free.

**The sender** widens exactly the seam the design reserved:
`_resolve_relay_for` now returns ALL of a friend's relays — lookup_user
candidates whose `/health` node_id is not the friend go through full voucher
verification (invite↔key binding, the friend's signature, `until`,
relay_pubkey == node_id) before a single byte is forwarded; the master closes
the list as relay #0. A 409 from one relay is a reason to move to the next, not
to give up (the friend holds live streams to K relays in parallel).

**The client** holds K=2 peer relays on top of the master — hot standby: one
relay's death leaves senders a live candidate instead of a decaying announce.
`_master_wake_loop` shrank to a descriptor over the shared
`_relay_subscription_loop` (master = friend path + history catch-up; peer =
voucher in the query, no history, unknown frame = no-op). The relays holding
a live voucher of the node's (its voucher book, below; `p2p.relay_pubkeys`
until 2026-12-20) are tried first, so announces stay stable across restarts.
Once the node becomes reachable it closes the subscriptions: being
found directly beats being found through anyone.

**The role turns itself on**: reachable at the port the node names +
`p2p.relay_enabled` (default on — a relay layer nobody opts into never
cold-starts) → announce `Sautium-cap:relay`; losing reachability there — or
the switch going off — withdraws the announce and closes foreign
subscriptions (clients re-register elsewhere — graceful degradation instead
of global reputation). Since 2026-12-14 (P2P-OFFER-1) a verdict made at
another port (a mapping lost or moved) is no reachability here, and the
switch turned on holds the key at once where it had waited for the next
verdict. There is no hardware gate: relaying is bytes, not ML.

**The master carries under the same cap** (fixed 2026-08-06 after the
load-distribution objection): an unreachable node sends its voucher on the
master path too, so the master registers it, announces its invite and COUNTS IT
AGAINST ITS OWN CAP like any relay — surplus clientele spreads across peer
relays instead of pooling on one laptop. A 429 from a full master does not kill
the wake channel: the client falls back to the bare friend subscription for an
hour (support chat stays alive; peer relays do the relaying). A friend's
subscription WITHOUT a voucher is not a "friendly relay" but the phase-A wake
channel (pings to "pull the history" from a passive Docker master): it takes no
cap slot and produces no announce. Recruit candidates are shuffled — otherwise
every client piles onto the first relay in the DHT list and the cap distributes
them the expensive way (through 429s). A known phase-A scaling debt, left alone
deliberately: the permanent wake SSE from every node to the master for support
chat — one day it becomes "alive only while a thread is".

**Adaptive cap**: a base of 20 foreign clients; a full relay withdraws its cap
announce (newcomers stop knocking in vain) and listens for others — if no other
relay is visible in the DHT it raises the cap by 20 (up to 100) instead of
letting the network starve; with room again in a relay-rich network the cap
decays back to base. The signal is binary and the reaction one-sided on the
re-announce cadence — no oscillation. Existing clients are never shed by a cap
change.

**A slot only for a node that needs one, one key on four relays at most**
(since 2026-12-01, RELAY-ADMIT-1, `desktop/p2p/relay_admit.py`, both relay
surfaces). Before it nothing checked that a client was unreachable, and a
modified client was not held to K. A voucher's slot still opens as before; two
checks run beside it, and either keeps it or ends the stream with a last frame,
`relay_refused`, after which the key's every dial meets a **409** with the same
body and `Retry-After` for an hour — read after the subscription's signature
(nobody without the key learns of a refusal or causes one) and before room and
the gate, which it spends nothing of. A friend's voucher refused there is not
honoured instead: the friend gets its chat stream, `X-Sautium-Relay: off`, as
with the relay switch off — every node is the master's friend, and an older
client has no bare dial to fall back on:

- **The knock.** The client names the port it announces (`port=` on the wake
  stream, validated as `probe-connect` validates its own: anything else is no
  port, no knock). The relay dials the stream's own source there, pinned to
  the client's key — the probe's call-back, one function both probe routes
  call too. The pin is checked inside the TLS handshake, so a source address
  shared by many (a carrier's NAT) can make the relay complete a handshake
  with someone else's port, never send them a request. A client that answers
  as its own peer surface needs no relay (`reason: "reachable"`). The vantage
  rule holds: no knock from a relay that is no internet vantage, none at the
  relay's own address. The knock's request is itself an inbound request from
  an internet vantage, so the client's passive tell turns its verdict; the
  refusal only says where it was reached (a client whose verdict the knock did
  not turn probes again — it never takes the relay's word). The knock corrects
  an honest node with a stale verdict: a modified one can always not answer.
- **The count.** Every relay with a voucher slot announces the client's KEY
  beside its invite — `Sautium-relayed:{pubkey}` (the name before an invite's
  `#` is the client's to choose; the key is not) — and its own announce of it,
  and each re-announce, hand back the other announcers (libtorrent answers an
  announce as it answers a lookup — measured 2026-12-01 on 2.1.3 and 2.1.1, so
  no traversal of its own); `GET /api/relay/voucher?pubkey=` answers by key. Only a relay that PROVES the client's voucher — the
  senders' own test — counts: a dead relay's entry outlives it, and anyone can
  announce anyone's invite from many ports but cannot sign its voucher, so a
  flood hides relays (the count fails open); one
  endpoint per address is tried before a second, eight at most. Past **K+1 = 3
  other** relays the slot ends (`reason: "too_many_relays"`): the master and K
  peer relays are the honest set, and the one place more is a relay whose
  stream to the client died unnoticed, or the spare place of the client's
  voucher book (below; a second machine of the same account, one key with its
  own K and book, can exceed it). A key
  is counted again whenever a new announcer appears, so a client that dialled
  many relays at once is let go by them at the next re-announce. A relay older
  than this answers no question by key and is not counted (the count fails
  open). A key has one spelling at a relay (64 lowercase hex, else 400), and
  one invite while its slot is held (another is refused, 403).

**The voucher book** (since 2026-12-20, RELAY-VOUCHER-1, B-460;
`ChatClient._vouch`, the table `relay_vouchers`). The count takes a proven
voucher for carriage, and a relay keeps proving a voucher it was given until
`until`, carrying the client or not. Before the book, a stranger's relay keys
in the capability set each took the voucher of the dial the client made and
answered it with a refusal; after four of them every honest relay carrying
the client, the master included, counted more than three others and let it
go. Now the client signs a peer relay's voucher only with a place in its
book: at most `MAX_OTHERS` (3) peer relays hold a live voucher of its key at
once, the master's place apart, so no relay's count can find more than three
others, whatever any relay does with the voucher it holds. A relay new to
the book takes a free place at recruitment with a voucher of 2 h
(`FIRST_VOUCHER_S`). A re-dial is handed the `until` its relay already holds
and writes nothing. Only a renewal moves a place: a stream that has been
open an hour at least (`MIN_CARRY_S`) is dialled again an hour before its
voucher lapses (`RENEW_BEFORE_S`) with a full 24 h one, on the same instance
and before the old stream closes, so the relay's new stream supersedes it
and the slot and its announce never end in between. A stream that cannot
renew by then ends as its voucher lapses, and a task whose relay holds no
place ends. A place is kept an hour past its voucher's `until`: a relay that
took the subscription keeps a clock within 60 s of the client's. The book
keeps where each relay was last dialled, and the recruiter asks those
addresses first, so a restart finds the relays whose places it holds
whether or not the DHT's sample names them. The book is in the database: a
restart keeps it, a backup carries it, the life-data merge and the share
export leave it out; each key the node signs with has its own (a rotation
starts empty, an account switched back finds its places). No wire change:
a relay took any `until` ahead of its clock already, and none of its code
changed. What it costs: a relay that refuses the client holds a place for
its first voucher and an hour (3 h), however often it is dialled, or for
its last renewal's day and an hour (25 h) if it carried the client before;
while strangers hold all three places, the client is relayed by the master
alone. Where the master's probe and the relays' knocks disagree (a node
reachable over one address family and not the other, B-226), each relay
whose knock reaches the node lets it go and keeps a place for 3 h. The
renewal also ends an older fault: a stream that lived past its voucher's
24 h proved nothing to the senders any more, though its relay still carried
the client. Narrowed, not closed: a relay that keeps a stream open to the
client an hour a day keeps its place, as a black-hole relay holding one of
the K slots always could; the book forgets the vouchers signed outside it —
an older client's in the day after the update, those signed after the
backup a restore went back to — for up to a day; and an account on two
machines keeps a book on each for its one key, and a client older than the
book keeps none, so either can still be let go by honest relays.

**Every key announce is on the traversal lane** (since 2026-12-01): the node's
own keys (the node, the user, the capabilities) and its clients' invites and
keys take the lane's third side, one per 3 s like the tail and the search —
never a burst at a cycle's start or a restart's reconnects — with half the lane
whenever another side waits, all of it otherwise, the node's own keys before
its clients', never held while HQPlayer plays and never slowed by the load
pace (which spaces the tail's and the search's turns from each other only). A full relay (100 slots) keeps
2 + 2×100 + its capabilities ≈ 206 keys: alone a cycle takes ~10 min of its
15; beside the tail or the search ~21 min, inside an entry's life — and all
the node's announces together stay at the measured-safe 0.33/s. Lookups are
not announces and stay off the lane where they are on a message's path (a
friend's invite); the relay-cap lookup is one per 15 min, the node key's one
per sync walk (30 min by default).

A pass is remembered 24 h (the voucher's life; the next dials knock no more),
a refusal 1 h, in the process: a restart forgets both. A friend's bare stream
— every node's stream to the master — is never checked; a refusal of the
key's voucher slot ends every stream of the key at that relay, and a friend's
comes back bare. The client lets a
refusing peer relay go for its `retry_after`; the master's refusal keeps its
stream as the bare wake channel. Left open: a released relay keeps its
voucher until `until` and can still prove it, within its place in the
client's voucher book (a voucher the client can revoke is BACKLOG B-225);
the knock dials the family the client came in on (a
dual-stack verdict is B-226). A relay is no anonymity layer: it hides a node's
address from the senders of chat alone.

Live test on 8801: no voucher → 403; voucher registration → 200 plus the
invite announced in the DHT; GET /voucher verifies against the client's key; a
stranger's forward → deliver frame → ack → delivered:true with a verified
receipt; a forward to an UNregistered stranger → 403. (The test caught a gate
left over from phase A: ack demanded friendship — delivered:true was
unreachable for exactly the clients the phase exists for.)

Deferred out of D: uptime-ratio and passive uplink measurement as
relay-selection criteria (no data source; a refinement of selection, not of the
mechanism).

### E: MB slices — replication instead of a proxy — SHIPPED 2026-08-07

**The old E (a relay proxy) was cancelled.** It treated a disease that does not
exist: slices are pulled by the requester over an OUTBOUND request, and
outbound works from behind any NAT — a proxy would only help a dump node behind
CGNAT (a rarity, not worth a second echelon) and would add a hop to the most
expensive path in the system. The real problem is different: **dump nodes are
few, and they pay the entry bill of every new node**. Measured on a live dump
node: rare artists ~30 ms / 14 KB, mid-tier ~80 ms / 34 KB, and prolific ones
(Bach, Dylan, Miles) **~8 s and ~9 MB each**. The tail is free, the stars are
brutal, and every new node asks for the stars.

**Signatures became per-artist** — the change that unlocked everything else.
v1 signed the batch response, welding the signature to one transport exchange:
a replica could not re-serve a single name without replaying the whole original
batch byte-for-byte. The signing grain now matches the data grain
(`pending_slice_names`, `mb_slice_fetches` and the closed-world rule are all
per name already), so **the original dump node's signature travels with each
name through any number of hops**, verified independently by each. `name_key`
and `dump_version` live inside the signed bytes: one name's blob cannot be
passed off as another's, nor an old dump version as a fresh one. Rows inside a
blob are sorted by their JSON form — Postgres row order must not leak into a
signature.

**Blobs are stored verbatim (gzip)** — which removes the most brittle part of
the job: re-serving hands back THE SAME bytes, so no re-serialization contract
with the database exists at all (a dump node's spelling of a match set it
already holds is the one exception: cut from the stored blob, and signed
anew, since 2026-11-03). The single `mb_slice_blobs` table plays three
roles: a dump node's hot cache (Bach is computed once per dump version —
**26.6 s → 103 ms, 257×**), a replica's re-serve inventory, and the wire
payload itself. Replicas do not keep blobs over 2 MB: the expensive names are
already served from dump-node caches for pennies, while the body of the
distribution (tens of KB) spreads — and the most popular names replicate
fastest.

**What a dump node builds for strangers (since 2026-11-03).** A request names
the spelling; the storage follows what the slice covers. A dump node builds
one subtree per *match set* (the matched artist ids, `match_key`), keeps at
most four spellings of it — since 2026-11-14 only spellings MusicBrainz itself
has, an artist's name or an alias, each build dated to the day, so the cache
is no record of who asked what — and cuts any other spelling from the stored
blob, served unkept (asked first, its build is kept under the name
MusicBrainz gives the same artists, so no spelling of the set is built
twice); a zero-match is served signed and never kept; a name over 255
characters, with a control character, or one of MB's special-purpose artists
is `missing`. Builds have a node-wide budget (two at once, 120 a minute; LB:
300), a quarter of it for any one requester, and only a build that found
something counts; both slice routes have a node-wide window of 300 requests
a minute on top of the per-address one; an answer carries one blob per
name_key and 16 MiB of blobs at most — a miss past any of these is
`missing`, and the requester asks elsewhere or later. A finished dump load drops the blobs cut from the
dump before it, and every blob the node did not build (one signed by a key it shares, a same-account sibling's,
would pass for its own).

**Who answers.** `/health` reports `mb_slices` (and since 2026-12-25
`mb_slices_version`, the newest dump among them) — since 2026-11-07 the blobs
the node may pass on: its own builds, and, on a node that asks MusicBrainz
(slice-fed: catalogue slices in its ledger and no completed full dump), other authors' that it
has checked against MusicBrainz or will check when first asked; every other
node — a dump node included — counts its own builds only (§ "Slices from any
author");
`MbSliceCycle.find_sources` puts **replicas BEFORE dump nodes**, and misses (`missing`
in the response) carry over to the next candidate. A dump node no longer 404s:
partially useful is useful. A name closes only on an author's **signed**
answer, never on transport silence: a zero-match, since 2026-11-07, for 30
days, after which it is asked again, of another author's source first; a match
for the dump it was cut from.

**Closed for its dump (since 2026-12-25, SLICE-FRESH-1).** Until then a match
closed a name for good, and what MusicBrainz learnt of an artist after his
slice was cut never reached a node without the dump. What opens a name now is
an event of the node's own that the held answer predates, read off its rows and
kept nowhere (`mb_slice_queries.outdated_names`), for an artist with an owned
file or a listen completed here (never an imported history's alone):
MusicBrainz's own list of his groups, read again when a month old, names one no
tracklist here holds (of the shelf's kinds; of any where he has a copy whose
album has no group) — a group's bare row is no album, whoever sent it —; such a
copy came and no list was read since; he has no MBID, so no list, such a copy,
and an answer a month old.
A dump cut after the day of the event answers it. The request is the LB
family's: `POST /api/mb/slice` `{"names": […], "min_version": V}`, where an
older blob is `missing` and a dump node whose own dump is older builds nothing;
V is the first dump at or past the need that a reachable source says it holds,
and names of two needs share no request. Whom to ask is read off `/health`:
`mb_dump`, or a replica's `mb_slices_version` — the newest dump among the blobs
it may pass on —, and a source that says neither is not asked for these. An answer closes the
name until the next event, whether or not it brought the group, so a name is
asked once a list (30 days), however many dumps come between; opening every
name at every dump, measured on a node of 34,000 known artists, was 23 hours of
asking twice a week. An answer that leaves out what MusicBrainz lists goes on
to the next source of the same run, and so does every name a source did not
answer, whatever the reason.

What such a request tells its source, beside the name: a V marks it off from the
stream of first asks, so that this node has the artist's records, or heard him
here, and that something of his is newer than its answer; and about when, to
the dump — to the day, for a source that says it holds dumps nobody published
(only the newest one is known here, `published.newest`).

When a later answer takes the held one's place (`mb_slice_client._held_stays`).
A later dump holds what an earlier one did, but for what MusicBrainz merged,
removed or renamed; so the held answer — what this node reads, keeps and passes
on — is not given up for less, whoever signed it, and is not kept against
MusicBrainz's word either:

- an older answer never takes the place;
- one that matches nobody, that lacks the artist the node binds the name to or
  a group it has an album of, or more than one in twenty of the held groups
  (one, of a few), does when MusicBrainz says of what it lacks that it is gone:
  an artist's or a group's MBID leads elsewhere or is unknown; the artist bears
  the name no more (never the one the node binds the name to: he stands under
  any name); the list of a credited artist, read since the held dump, is
  without the group. A list is not read twice in a month: what one read before
  the held dump names stands until the next list, and what it does not is asked
  about itself. A group counts with its tracks, where the held blob is kept to
  say it had any;
- one that lacks more than half of the held recordings of the groups that stay
  does when MusicBrainz's tracklists of three of the releases they were on are
  without them too, or the release is in another group and by none of the
  artists this answer names (one of theirs moved there, or its group was
  merged): that it knows a recording says nothing of where it is;
- one whose rows clash with rows here does when it is right in each clash
  judged and its author has a win left that day (three, a rebuild each). Then
  what carries the false rows loses whole, and the rebuild lands it; so past
  the first three clashes one is not judged where every kept blob that carries
  the held row has lost, or none carries it (it goes with the rebuild) — but
  always where an answer in force that is too large to be kept (over 2 MB) may
  have brought it: of a name's artists and groups in the subject index, all
  that a slice carries with them (`slice_checks.of_unkept`; checked on 317 kept
  answers, 604,240 MBIDs, none missed). The order they are judged in is the
  node's own.

Each is a question MusicBrainz can answer, and it is asked then — ten at most
at a time (for the clashes past the first three, once those are won, 500 rows'),
and about three answers of one author to one name a month. Every source of the
run is heard first. A name one of whose answers waits for MusicBrainz stays
open for the next run, and so does one that a source has not answered for: it
was limited, its build budget was spent, it failed and no search has been
without it since, or it is a dump node that has no dump so late yet. That
source is asked again; one whose answer was refused is not, until the next event
or the process's next start. Refused by all, the name is closed for that dump.
What this node passes on stays the held answer.

What is left: a source can keep one new group of an artist from a node for a
month, by an answer that leaves it out while no other source that holds the
dump is reachable; two rows of one id that MusicBrainz knows both as MBIDs of
its own cannot be told apart, and the held one stays; an answer too large to be
kept takes no place while its rows clash; an artist MusicBrainz renamed with no
alias left keeps his held answer, as he did before; and what a false first
answer put into a table nothing can be asked about (a credit) goes only with the
next rebuild.

A listed group that an answer leaves out or names without tracks is asked of the
next source too, and again after the next list, whoever said so before: a few
artists have such entries for good (27 of the 2,373 on a node measured, nine of
whom nothing else would have opened).

A release before this one ignores `min_version` and serves what it keeps: its
older blob is no answer here, and as a replica it says no version, so it is not
asked. Its own requests carry none and are answered as they were.

**A "Music catalogue" wizard step** with the box pre-ticked when the disk has
room for the load (~42 GB: the 8.4 GB archive and ~26 GB of tables with half a
year's growth, the link members' ~2.6 GB spool while it streams, a margin —
`desktop/dump_sizes.py`, measured 2026-12-25;
the ListenBrainz statistics are a second box, ~5 GB while they install):
the case stated plainly (discographies beyond the
shelf → streaming and recommendations; exact identity → search, radio,
duplicates; canonization → what peers can exchange analysis about at all), the
cost shown explicitly, and **More → Offline databases → Delete** (since
2026-09-21; Settings before that) as the reverse
action — that is what makes a bold default fair. The download starts once after
the first launch (the flag clears immediately, so a restart never repeats a
multi-GB transfer).

**v3 (2026-09-17): the url subtree rides in the slice.** The phantom album's
Buy link resolves from MB's release-URL relationships (Bandcamp only — see
`docs/design/PHANTOM-DISCOVERY.md` D5), so `SLICE_TABLES` gained `mb_url`,
`mb_l_release_url` and `mb_l_artist_url` and the receipt context moved to
`sautium-mb-slice-v3:`. The bump is deliberate: a v2 blob is a signed
statement *without* those tables, and a signed hole closes a name for good on
the requester, so a v3 requester must not verify one. The migration is one
delta (`016_mb_bandcamp_urls.sql`): it empties `mb_slice_blobs` and
`mb_slice_fetches` on every node — a dump node's cache is rebuilt on demand, a
replica's inventory refills from its own re-fetch, and the ordinary
200-per-cycle queue re-asks the names: the canon tiers list what canon still
waits on, and a last tier lists every canonized artist without a provenance
row (the queue's first version had no such tier, so a node's already-shelved
artists stayed on v2 facts for good — measured on the macOS node: 299 of 547
canonized names, 6 695 of 7 280 phantom albums stuck on `unknown`). The rows
already imported stay (`ON CONFLICT DO NOTHING`), only the url rows are new.
Serving is gated on the whole wire table set (`local_dump_available`): a
dump node whose dump predates the tables advertises no dump and answers
`missing` until `download_and_load` adds them (the same version's archive when
the mirror or MetaBrainz's server still has it, else the next full update), so a requester that
updates first simply keeps its names pending. A load's end and a dump's
deletion serve or withdraw the dump on both runtimes at once (`NOTIFY
sautium_mb_dump`, since 2026-12-01; the ListenBrainz family's
`sautium_lb_sources` alike): `/health`, the slice and search routes and the
DHT's `mbdump` key read the markers again, and so does every LISTEN
reconnect. Until then a launcher read the MB capability at its start alone,
and a dump loaded under a running launcher stayed unannounced until a
restart.

**The catalogue's search gives the likeliest ten** (2026-12-26, NET-SEARCH-1;
`mb_slice_queries.search_artists`): of the 2,000 names and 2,000 aliases that
begin as typed, nearest first in the index's order, those with the most
listeners in the node's ListenBrainz dump — with no such dump, the most record
groups — after the name itself, which takes half of the ten at most while
others wait. Any hundred names were taken before. One character of Han, kana or
Hangul is answered (`searchable`); a node up to 0.3.22 refuses it, and the
asker goes to the next one.

**v4 (2026-12-10, VOICE-BUILD): a matched group's voice subtree rides in the
slice.** A Group's or a Choir's gender is its own singers' voice
(DATABASE_ARCHITECTURE, `mb_artist_voice`), which a dump-less node derives
from the same rows a dump node holds: `SLICE_TABLES` gained `mb_link`,
`mb_link_attribute`, `mb_l_artist_artist` (the group's members) and
`mb_l_artist_recording` (its own singers' vocal credits on the recordings the
blob already carries, a guest's never), with the members' bare `mb_artist`
rows; the vocal attribute tree travels in no blob — 001 ships it. The
receipt context moved to `sautium-mb-slice-v4:` and the protocol version to
5, so a node not yet updated is set aside whole, not refused name by name.
The bump is v3's reason: a v3 blob is a signed statement that a group has no
singers. MusicBrainz shares one `link` row among every relation of its type,
dates and attributes and never changes its attributes: a link held here keeps
the attributes it came with, whatever a later blob carries for it (an extra
"background" on the common plain-vocal link would otherwise turn every credit
on it background, node-wide). A link's attribute rows are not held to its
`attribute_count`: MusicBrainz's own rows disagree on ten vocal and member
links (the 2026-12 dump). Delta 105 is
016's pattern — `mb_slice_blobs` and `mb_slice_fetches` emptied on every
node, with the checks' plans and clashes; the subject index stays — so the
pool re-asks every name at its pace; a dump node whose dump predates the
tables serves nothing until its Update adds them (the night window's with
automatic update on, never at once), and is a dump node meanwhile: its role
— asking for no slice, importing none, a rebuild never emptying its
catalogue, its own local search — reads the loader's marker alone
(`mb_slice_queries.dump_held`), serving reads every wire table populated
(`local_dump_available`). The url tables' v3 gap was the same until then:
such a node took slices as a requester. The import cuts the voice rows to what
the loader keeps (`_as_the_loader_keeps`), the subtree walk
(`slice_trust.subtree_ok`) reaches them from the matched groups alone, and a
group's word changes once the blob's ledger and index rows are in
(`_import_one`). The re-ask is paced by what was there: a requester asks ~25
names a minute, a dump node builds at most 120 a minute and serves a stored
blob whatever the budget, and a name past it is `missing` for that answer and
asked again at the next cycle.

**One requester for both runtimes (2026-09-24).** The cycle left the
launcher's P2PManager for `desktop/p2p/mb_slice_cycle.py`, which the Docker
backend runs too — before, a dump-less Docker node had no MB data but
click-to-mint's and never wrote `mb.search_sources`. The queue gained a tier
right after the owner's files: the names imported Last.fm scrobbles wait on
(`pending_scrobble_artists`, most scrobbled first), asked by their lowercased
credit head; a run that fills its cap with those first two tiers and serves
something asks for the next at once, the discovery-stub tiers keep the timed
pace.

**One stream, one form, one pace (2026-11-14).** The tiers left the wire: a
request no longer tells why a name is in it. Every reason canon waits on a
name — the owner's files, the imported scrobbles, the canonized artists never
shelved, the similar-artist stubs, the names the ledger does not vouch for —
is one pool, drawn at random, every name sent as `lower(btrim(name))` (the
matcher folds case on both of its arms). While an import session runs — it
reads pages newest first — its names stay out of the pool and the scrobble
canon places none of them (a pass under way ends before the session reads,
and none starts until it stops; a walk a restart interrupted resumes before
the canon starts), so neither a draw nor what follows a placed listen (the
engaged set, the similar artists, both slice streams) comes from the newest
scrobbles alone; when the session stops, the canon decides and mints in
random order, never most-scrobbled first, and the similar artists of the
engaged are fetched in random order too (what it can place at once, on
tracks already here, its first pass still places in the history's order,
newest first). The import wakes no network lane of
its own (nor does the canon after it: the walk and both slice cycles take
what it brought at their own pace). A run that fills its cap and is served
asks for the next at once, whatever waits, and a source is asked at most once
every `PACKET_GAP` (60 s, `PACKET_NAMES` 25 names — under the quarter of a
dump node's build budget one requester has, 30 builds in any minute): an
import or a scan makes the stream longer, never faster. The LB cycle draws
its owned and engaged artists the same way, shuffles each request and asks a
source at most once every 60 s too, 50 MBIDs at a time (two thirds of the 75
a minute a dump node builds for one requester); an opened artist page's
MBIDs go first and at once, the first time, of the dump nodes before the
replicas, mixed into a request of 25 where never-fetched MBIDs wait, and a
page opened while a run waits out the pace ends that run for the next. Every
run of either cycle is its dispatcher's, one at a time — the timer's
included —, so a trigger during a run is never dropped for it. The walk
sends its core and bulk tracks as one shuffled list. The cost, in time only:
the owner's files wait behind the stubs in a large pool, the stubs resolve
with the rest instead of at the timed pace, and an imported history fills
Home only once its session stops, in no particular order rather than its
most-scrobbled first. A history past the waiting room's budget (250 000
scrobbles) is read in sessions with the canon placing between them, so the
order of those sessions — newest first — still shows at that grain.

**Sources found once, kept while they answer (2026-09-24).** Both families'
cycles find their sources through `desktop/p2p/slice_sources.py`: manual peers
→ LAN → every holder of the DHT capability key (the lookup gathers all
replies — the first is one DHT node's view and can name only a stale port) →
and, when those tiers give no *usable* source, the Worker directory's
volunteers with the master hint last. A stale port, a node with neither dump
nor inventory, and this node's own twin under the same account (one account
is one node key, so each skips the other as itself) all count as none —
before, any candidate at all skipped the fallback, and a node whose account
runs a second node sat "with no source" beside a reachable master. A
candidate is probed once, the walk's connect being the `/health`, and the
verified set serves the next runs until a request to it fails or 15 min pass;
a batch is at most the protocol's 50 (the MB stream's, `PACKET_NAMES`, 25). Every run used to probe every candidate twice,
and a history import triggers runs every few seconds: the probes of the nodes
behind one router spent the master's per-IP window, and a 429 on a probe read
as "no source". The Docker peer surface counts `/health` in a window of its
own. A search that finds no source is kept five minutes (2026-10-07: a
history import woke the cycles every few seconds, and each wake searched the
network again, a 5 s `/health` per dead address included); a LAN peer that
turns up, or the DHT attached after the cycle started, ends it at once. A
discovered address that did not answer is skipped through the walk's
dead-address record; manual and LAN peers are asked every time. The 6 h timer
is only the latest retry.

E2E: dump → client (2 matched, 12277 rows, zero-match closed) → a dump-less
replica re-serves a verified blob → a second hop verifies it **against the dump
node's key**; a flipped byte and a blob served under another name are both
rejected.

### Slices from any author — 2026-11-07

Any node holding a dump may author slices of either family, and any node may
pass them on; no key's signature is trusted for what it says.

- **The slice nominates, MusicBrainz decides.** On a node without the
  MusicBrainz database every irreversible canon decision a slice drives — a
  merge, a rename, a mint, an imported scrobble placed, the stream a phantom
  slot accepts — is re-made on MusicBrainz's own answers for the MBIDs
  involved (`backend/canon/confirm.py`), asked of its web service by MBID
  only, one request a second at most, in the background
  (`backend/mb_answers.py`, `backend/musicbrainz.py`); the values written are
  MusicBrainz's. While it cannot be reached the decisions wait and the rest
  goes on. A node holding the dump asks nothing.
- **The author's certificate** (a birth certificate of any method and date,
  with its proof for `pow`) rides every entry: MB protocol v4, LB v2.
- **Check before passing on** (`desktop/p2p/slice_checks.py`): only a node
  that asks MusicBrainz (slice-fed: catalogue slices in its ledger and no
  completed full dump) re-serves another author's blob, and only after its own check
  against MusicBrainz in the last 30 days found no suspected fabrication;
  every other node — a dump node included — passes on its own builds only
  and queues no check. The voice rows no receiver re-makes are checked too
  (since 2026-12-10): a drawn subject group's members against its
  MusicBrainz artist lookup, and one recording a matched group is credited
  on — whether or not the blob gives it a singer, so an omission shows —
  drawn among the random facts, against MusicBrainz's `recording_vocals`
  answer (its artist-credits and artist-rels in one call, which settles the
  `recording` question too); an MBID answered under a merged one is not
  compared. A difference holds the blob back, with no event against anyone.
  The check guards what a node passes on (D1); the node that imported the
  blob holds its voice rows as it holds every other kind's. **No re-serve by origin** (2026-11-14): a blob
  fetched for the owner's imported history (a name its waiting room holds,
  an artist a placed scrobble or an imported listen engages, a spelling no
  artist here bears whose slice covers only artists the history alone placed
  — the history's own, once placed under MusicBrainz's —, or none bound here) or
  for his own lookup (Discovery's mint, the assistant's resolve, an opened
  artist page's ListenBrainz statistics) is kept for this node alone
  (`local_only`, read at the fetch by `LOCAL_ONLY_SQL` in each family's
  queries) — unless something another node may already know names it too: a
  file owned here or at the HQPlayer, a listen played to the end here. It is
  never served, advertised nor checked, so nobody learns by asking that this
  node fetched it. The blobs kept before were marked once by the same rules
  (`db_migrate` `slice_origins_v1`).
- **Proven falsifications** — a dump version later than MetaBrainz has
  published, rows outside the slice's own subtree — convict the author and
  quarantine the node that passed the slice on (for a version, only one
  already past MetaBrainz's newest when that node passed it: its own check
  could see it); **suspected** ones (an artist, or a group credited to it,
  MusicBrainz does not know with its first release unknown too, where an
  honest older dump cannot explain it) count by rate
  (`desktop/p2p/slice_trust.py`). The penalties bind keys and only the slice
  lanes; a penalized key's signed slice requests are refused with the
  evidence. What a penalized key brought is dropped in the verdict's own
  transaction, and the catalogue rows are rebuilt from the slices kept by a
  backend worker of its own, on request, in one transaction
  (`desktop/p2p/slice_rebuild.py`). A version later than MetaBrainz's newest
  is neither imported nor passed on.
- **Provenance**: every imported blob is indexed with its author, the node
  that passed it (by the key its TLS channel proved) and the MBIDs it is
  about (`slice_index`); an artist, release group, release or recording row
  clashing with one held under another MBID — or an artist or group row
  carrying, under another id, an MBID held here (one MBID has one row) —
  lands none of its blob's rows until MusicBrainz settles it, and its name
  stays open meanwhile, asked again of another author first. A clash
  decides only which rows land — the held row stays unless MusicBrainz knows
  the incoming MBID and not the held one, or, for one MBID under two ids,
  unless MusicBrainz's answer carries the incoming row's name and not the
  held one's — and counts against no one: its web service shows no row ids,
  and it removes releases and recordings as a matter of course. Clashes are
  asked about at the check's priority, one at a time, the first loss ending
  them; a blob with more than three loses without a question (an honest
  dump never clashes), and one author's wins over held blobs are bounded at
  three a day (since 2026-11-08). A blob that loses stays out of every
  rebuild and is not passed on, and its name is asked again, of another
  author first (`mb_slice_fetches.void`); a name whose matched artists did
  not land under their own id and MBID closes only like a zero-match.

### LB slices — a second dump family — 2026-09-20

Track listening statistics left Last.fm (whose terms keep its answers on
the node that asked) for the ListenBrainz statistics dump (CC0), and the
layer is built like the MB family: a dump node (`backend/lb_dump_load.py`)
serves, everyone else pulls per-artist slices. PROGRESS.md § "ListenBrainz
replaces Last.fm track stats" has the loader; this is the protocol. A dump
node's rows are the project's ready tables since 2026-12-27 (LB-READY-1), and
its version is still the ListenBrainz dump's they were made from: equal rows
whether a node summed them itself before or not. That version is never taken
for a later one than MetaBrainz's newest (`published.newest`): a dump may leave
the listing while an older one stays, and a node that comes after that would
convict every node that holds the tables.

- **Keyed by artist MBID, not name.** ListenBrainz speaks MBIDs, the
  requester already holds its artists' MBIDs (canon, carry, seed), and
  namesakes cannot collide. A slice is `{artist totals, every recording
  credited to it}`: `desktop/p2p/lb_slice_queries.slice_blob` → canonical
  JSON (positional rows sorted by recording MBID) → gzip → Ed25519 over
  `sautium-lb-slice-v1:` + sha256. `POST /api/lb/slice` `{"artist_mbids":
  [≤50], "min_version": …}` → `{"v": 2, "slices": {mbid: {dump_version,
  author_pubkey, sig, blob_gz, author_cert, author_proof}}, "missing": […]}`
  (v2 since 2026-11-07: the author's birth certificate rides each entry) on both peer surfaces
  (`desktop/p2p/sync_server.py`, `backend/routers/sync.py`), identity-bound
  like `/api/mb/` (`peer_auth.IDENTITY_BOUND_PREFIXES`), priced as the
  `lb.slice` family. Replicas re-serve verbatim blobs under the ORIGINAL
  author's signature; `/health` carries `lb_dump` (the version served),
  `lb_slices` (the inventory) and `lb_slices_version` (the newest held).
- **Versioned.** `dump_version` is inside the signed bytes and in every
  ledger row (`lb_slice_fetches`, `lb_slice_blobs`) and data row. A request's
  `min_version` is the newest version a reachable source serves that is not
  later than the newest MetaBrainz has published — its own listing, read at
  most once a day (`desktop/p2p/published.py`, since 2026-11-07; a slice
  author's `/health` decided it from 2026-11-03, any source's before); a
  version past MetaBrainz's is refused at import and never passed on once
  the listing is read (a day ahead at most while it is not), and a kept blob
  that turns out later than the published newest convicts its author — and
  quarantines the node that passed it on when the version was already past
  that node's own bound (P1, § "Slices from any author"); a
  cache older than it is `missing`, not an answer; a dump node never serves
  a cache older than its own dump and rebuilds it; imports move rows
  forward only; the requester re-asks every ledger row older than the
  newest — a signed zero-match ("unknown to ListenBrainz at X") included.
  Widening the blob = bump the context AND wipe every node's ledgers (the
  MB v3 lesson: a signed hole closes a key for good).
- **Separate family in every artefact**: its own context, ledgers, route
  family, capabilities (`lbdump` / `lbslices` in `node_hints.CAPS` and the
  Worker's `DIRECTORY_CAPS`; the registration cap grew from 4 to the set's
  size, so the Worker deploys before any client), DHT infohash
  `Sautium-cap:lbdump`, advisory lock `0x6C626C64`. A node may hold either
  dump; one ledger could not track two families' holes.
- **One requester for both runtimes** (`desktop/p2p/lb_slice_cycle.py`):
  the launcher's P2PManager and the Docker backend run the same object with
  their services injected (the walk's `connect_peer`, DHT, LAN or none).
  Sources (`desktop/p2p/slice_sources.py`, shared with the MB cycle): manual
  peers → LAN → every DHT `lbdump` holder → (when those give no usable
  source) the directory's `lbslices`/`lbdump` and the master hint last;
  replicas before dump nodes, the verified set kept between runs.
  Pending (`pending_slice_mbids`): the on-demand lane (an artist page
  opened — `lb_slice_requests`, a durable row + `NOTIFY sautium_lb_request`),
  then owned artists, then engaged ones; never the phantom bulk. Wakes: a
  statement trigger on `artist_mbids` (`sautium_lb_pending` — the MBID set
  grew, wherever it grew), the walk's post-run hook, a local load finishing
  or the dump deleted (`sautium_lb_sources`), the timer
  (`lb_slice.auto_interval_min`). Every importing batch fires
  `sautium_lb_done`; `lb_slice.status` is published on every run and the
  backend derives the `lb_slice.deferred` notice from it.

### Master behind a trusted front — SHIPPED 2026-08-19

**The problem.** A Docker node behind Docker Desktop (Windows/macOS) never
sees a peer's address: every published port is reached through user-space
hops — `netsh portproxy` (Windows) and Docker Desktop's own port forwarder —
that rewrite the source, so inside the container `scope["client"]` is the
bridge gateway (`172.x.0.1`) for everyone. Measured on the master before
the change: every contact event and every registry row carried ONE addr
token. Consequences: the similarity addr/subnet axes are blind, the per-address
backstop is really a global one, and `/api/relay/probe-connect` — the
"definitive" reachability oracle launcher nodes ask the master for — called
back the gateway and always answered `reachable:false`. Native-Linux Docker
(iptables DNAT) and launcher nodes (aiohttp natively) see real addresses and
are untouched by all of this.

**Since 2026-11-30 the master itself runs without the front:** it moved to a
host-networked Linux Docker node (`docker-compose.pi.yml`), which is the
native case above — the peer surface binds its port on the host's own stack
and maps it at the router itself. The front stays shipped for any peer
surface behind Docker Desktop.

**The fix — a front on the host, a knob in the container.** Topology:

```
peer ──TLS──▶ host :8801  Caddy (scripts/master-front/): terminates the peer TLS
                 │        with the node's own self-signed cert, stamps X-Forwarded-For
                 └─HTTP──▶ 127.0.0.1:18801  Docker publish on loopback ONLY
                               └──▶ container :8801  uvicorn, plain HTTP,
                                     proxy-headers trusted from the docker gateway
```

- Container: `P2P_TRUSTED_FRONT=1` → `_serve_p2p` drops TLS and runs
  uvicorn's `ProxyHeadersMiddleware` with `forwarded_allow_ips` = the default
  gateway read from `/proc/net/route` (the address every host-local connection
  has from inside). The middleware rewrites `scope["client"]`, so the contact
  log, the identity registry (`first_addr/first_subnet`), gate-pool exclusion
  keys, per-IP limiters, wake-stream caps and probe-connect all see the real
  peer with no per-site code. uvicorn takes the rightmost **untrusted** entry
  of the header, and Caddy discards a client-supplied X-Forwarded-For
  (verified) — spoofing needs a direct connection to the upstream, which is
  what the loopback-only publish rules out. `P2P_SYNC_PUBLISH=127.0.0.1:18801`
  is the compose-side half; the two lines travel together in `.env`.
- The role is generic — any reverse proxy that sets X-Forwarded-For fits;
  Caddy is the tested one: a hostless `https://:8801` site with our own cert
  file answers clients WITHOUT SNI (aiohttp/httpx connecting by IP), passes
  the raw request target byte-for-byte (wire-format v1 signatures cover
  `METHOD + target + sha256(body)`, not Host or scheme), flushes SSE/chunked
  immediately; `tls internal` does not work hostless and is not used. No policy
  in the front — rate limits, gate and auth stay in `p2p_app.py`.
- Host: `scripts/master-front/install.ps1` (elevated) fetches pinned
  `caddy.exe` 2.11.4 + WinSW 2.12.0 (SHA-256 checked), deletes the old
  `portproxy 0.0.0.0:8801` hop, refuses while anything else holds TCP 8801,
  installs `sautium-front` as an auto-start service (`sautium-front.xml`:
  restart on failure, rolling logs) and smoke-tests `/health` through it. The
  existing port-based firewall rule covers Caddy; the router forward is the
  same port. `-Uninstall` reverses the service part.

Verification transcript and rollback steps: `docs/private/DEPLOYMENT.md`.

**What the address is for — and not.** Signals only: pricing, backstops,
similarity, the registry's addr axes, probe-connect's call-back target. Never
auth (CLAUDE.md Security Posture rule #5 still stands). Consequence to accept:
the master's per-IP 60/min limiter stops being an accidental global cap and
becomes per-peer, like on every launcher node (`/health` has its own 60/min
window since 2026-09-24, so probes never spend the work's). The node-wide
bounds (since 2026-11-03) are the rest: a body cap per route before anything
reads it (1 MiB for the API — a carry push included, which the pusher packs
under it —, a support bundle's 32 MiB on the master; the front holds the same
ceiling and a 10 s request head), a body that keeps arriving at a floor rate,
read in a slot of its kind (chat, bulk, large) of which one address holds a
few; on the peer server (`serving.peer_protocol`) the TLS handshake and the
request head within 10 s and a head of at most 64 KiB (one sent while the
last answer runs included), a peer that takes under 8 KiB a second of what is
owed it over 30 s let go — a slower but steady one gets the whole answer, a
close waiting for it under TLS too —, a new bulk answer held back while all
peers are owed over 256 MiB together (a 503 that says when, which requesters
wait out; answers under way are not cut, so ones begun together can pass it),
no access line and no WebSocket upgrade (and, since 2026-11-14, a master
front whose default log drops a failed request's address and URI, and a
contact log that keeps no name a request carried and no row of a request
about artists — only its cost), a connection ceiling of half the
process's descriptors with 256 per address and three quarters of it for wake
streams (the Docker gateway, which an address-hiding NAT gives every peer, has
no per-address share — the totals bound it); a support bundle's warrant is
checked before its body; the peer surface's SQL, parsing and answers made on two lanes of
their own (`db_pool.in_peer_lane` for data, `in_chat_lane` for chat, relay,
diagnostics and `/health`'s counts) beside the Web UI's loop and pool — since
2026-12-25 what the admission and the identity gate read and write too, which
took the owner's connections on the threads his pages wait on
(POOL-QUEUE-1); the
global `mb/search` and slice windows, the dump node's build budget and a
slice answer's 16 MiB; the load meter and the gate's backstops come on top.

### Support diagnostics — SHIPPED 2026-08-26

Every identity auto-friends the master as its support contact, but a
chat message is only part of a problem report: the diagnosis needs logs,
the AI-assistant dialogs, the machine, the build, the P2P state — none of
which fit a chat. Two mechanisms, both under a
`support.diagnostics_enabled` toggle, on by default, and a "Support" row
in the P2P card that says what went out when — silent for a request for
facts about the node alone; since 2026-11-04 a request that also names the
person's conversations, logs or playback traces waits, all of it, for their
review on a request sheet, and those go only with their tick (below):

**Warrants (master → node → master).** The maintainer, from Claude Code
(`mcp/support_act_server.py` → `/api/support/*` on the master's 8800), issues a
WARRANT: `{v, id, issuer, target, issued_at, expires_at, scopes, since,
sig}`, Ed25519-signed by the master node key over
`sautium-diag-warrant:v1:{id}:{issuer}:{target}:{issued_at}:{expires_at}:{scopes}:{since}`
(`desktop/p2p/diag_protocol.py`). It travels as a `diag_warrant` frame
down the node's OWN wake stream to the master (relay #0 —
`_master_wake_loop`), which every node holds anyway: no
discovery, no relay hop, works behind CGNAT. A node that is offline gets
it parked (`support_warrants.dispatched_at IS NULL`) and pushed the moment
it subscribes (`peer_chat.set_subscribe_hook` →
`peer_diag.on_wake_subscribed`), re-pushed on every subscribe until the
bundle lands — down every stream of the key when the account runs on several
machines: each node deduplicates it by id, and the first bundle fulfils it
(the others get 409 and close it). The node (`desktop/p2p/diag_worker.py`, one worker for
the launcher's P2PManager and a Docker backend's chat client since 2026-11-21) accepts the frame only
on the master subscription, then `verify_warrant`: issuer is the pinned
master, target is itself, not expired, scopes ⊆ the fixed enum, signature
good. `diag_warrants.id` (PRIMARY KEY, `INSERT … ON CONFLICT DO NOTHING
RETURNING`) decides first receipt; a re-delivery resumes an unfinished
upload and a finished one is a no-op — **single-use and retry-safe with
one row**. `desktop/diag_bundle.py` collects the scopes — `system`,
`settings`, `p2p`, `jobs`, `events`, `logs`, `chat`, and since 2026-10-02
`playback` (the HQPlayer output's playback traces and HQPlayer's own log,
from the backend's memory with every path cut to its last two components —
since 2026-11-03 a folder to `[path]`, each trace's track named by its ids,
format and length, never its title, artist or album, and a library file's
name cut to its extension as it leaves;
asked for by name — a node refuses a warrant naming a scope it does not
know, so the master's default stays the seven every deployed node has,
`diag_protocol.DEFAULT_SCOPES`) — each a fixed
collector over fixed sources with allowlists (never `ai.api_key`, Last.fm
sessions, config.json `api_keys`/`postgres_password`, keys, `.api_secret`,
the agents' auth files, and never `p2p_messages`: friends' E2E chat is not
the master's to read). Since 2026-11-03 the structural scopes carry no path,
address, email, host name or owner's name (`diag_protocol.scrub_detail`;
the config allow-list drops the node's name, and of Last.fm the settings say
whether a session is held, never whose — read from the node's database on
both runtimes since 2026-12-22, from config.json before), and
log tails go through `diag_protocol.scrub_personal` — credentials, emails,
addresses (each to its kind), a home network's host names, absolute paths
(a file to its name; a library's file — audio, cue sheet, playlist, cover —
to its extension, its name being a title). The tar.gz
is boxed (NaCl Box, Curve25519 from the node keys — the chat
construction) to the master and POSTed to `/api/diag/bundle?warrant=<id>`
on the master's peer surface with a wire-format-v1 signature, 32 MiB cap,
stored as received in `support_bundles`. `support_open_bundle` (the acting server's) decrypts and
unpacks it under `data/support/<pubkey16>/<bundle>/` (a bind mount) —
plaintext leaves the database only on that call. It takes the tar stream
out of its gzip within a hard cap first and walks its headers as tar reads
them before tar reads one: a bundle holds regular files (and folders), so a
header of any other kind — an extended, long-name or sparse one among
them — a header that does not read, or an entry running past the stream's
end is refused. Then it unpacks regular files and folders only, 256 entries
and 512 MiB at most, judged from the headers before a byte is written,
through the standard library's `data` filter (since 2026-11-03).

**The person decides on content** (since 2026-11-04). `chat`, `logs` (with
the events' log tails) and `playback` are `diag_protocol.CONTENT_SCOPES`: a
warrant that names one waits on the node (`diag_events.AWAITS_THE_PERSON`;
nothing of it is collected) and the Web UI shows a notice,
`support.request.<id>`, whose Review — and the Support row's "request
waiting" — opens the request sheet: what support asked for, the structural
part that goes either way, one tick per content scope asked, all unticked.
Send (`POST /api/settings/support/requests/{id}`, `diag_events.decide`)
stores the decision — `decided_at`, `granted` = asked ∩ ticked — and in the
same statement NOTIFYs `sautium_diag_consent`, which wakes the node's
worker to collect and send it, and `sautium_notices`; nothing ticked sends
the structural part alone. Not now leaves the request waiting until it
expires. The bundle's manifest names what was left out (`withheld`), so the
desk can ask in the support chat. A request received before the toggle's
last change is not asked about and cannot be sent; a bundle leaves only if
the toggle has not moved since the decision (`may_upload`); one an earlier
release staged and had not sent counts for nothing — any warrant's, since
an older events scope carried its log tails unasked (the `diag_consent_v1`
startup step clears the collection; the next delivery collects it anew, a
content warrant once the person decided — and one the toggle moved after
is closed instead); a decision the toggle moved after is never collected,
and is closed on its next delivery. A decision made while the worker was not
listening is picked up on its LISTEN's every (re)connect and on the master's
reconnect. The
master is unchanged: it re-pushes the warrant on every subscribe, and the
node keeps its decision.

**Why a captured warrant is worthless.** The bundle's destination is not
in the warrant — it is the pinned master, reached over the node's own
pinned TLS. Replaying a warrant to its target re-delivers a bundle to the
master or does nothing; presenting it to another node fails the target
check; forging one needs the master key. A warrant names scopes, never
paths, tables or queries — the node runs its own collectors, whatever
the wire says.

**Reports (node → master, proactive).** The node keeps its own durable
incident log, `diag_events` (`desktop/p2p/diag_events.py`), written by
every runtime: `node.started` (build/commit, OS, hardware profile, agent
auth states, unclean-shutdown from a session marker), `service.start_failed`,
`p2p.start_failed`, `backend.crashed/restarted/gave_up` (the launcher's
watchdog), `agent.signin_opened/signin_failed/signin_timeout/state_changed`
(the Web UI's sign-in endpoints and the wizard — the abandoned sign-in
nobody reported is exactly this, and `signin_failed` carries the CLI's
last line), `agent.version_refused` (since 2026-12-02: the vendor refused
the CLI version a release carries — the CLI and two version numbers, once
per onset; named in the Support row's disclosure), `chat.error`, `sync.failed`, `sync.import_failed`
(one category that never lands — the run's totals read "0 items" and hide
it), `update.failed`, `mb_slice.failed` / `lb_slice.failed` (a slice cycle
that raised; since 2026-09-24 / 2026-09-20), `mb_slice.refused` /
`lb_slice.refused` (a source refused this node's slice request over a
falsification it holds against this node) and `slice.penalized` (a key this
node penalized on the slice lanes),
`migration.waiting` (the
analysis records' cutover failed closed for want of the node's key, and
whether the identity re-normalization waits with it; since 2026-11-11),
`listen.stopped` (a LISTEN that a bug ended, or one of its channels whose
handler failed and was dropped — one per channel: the backend listener's
name, the channels, the error's type; every runtime's loops, since
2026-12-11, B-376), `database.drift` (at each start, the database's
recorded collation version other than the one its server sorts by, or a
`vector` catalog newer than the library running it: the versions and the
server's; since 2026-12-19, B-511). The master accepts any
well-formed `family.name`, so
a node one release ahead is never refused a whole report over a new kind.
Before a database exists (wizard, a PostgreSQL that did not start) events
wait in `<data_dir>/diag/spool.jsonl`, scrubbed as they are written, and are
drained at the next start.
The insert trigger NOTIFYs `sautium_diag`; the node's worker boxes
the unreported rows — content-free: `LOCAL_ONLY_FIELDS` (log tails) never
leave the node — and POSTs `/api/diag/report` (256 KiB, 30/h per node,
friend-only). Since 2026-12-23 (SERVICES-1) what the desk keeps is bounded
beside its 180 days: a node's newest 500 events, its first steps and its last
start, trimmed
as each report lands, and 100 000 in all, which fall on whoever wrote the
most, down to one level, so a node that wrote little loses nothing
(`support._TRIM_SQL`; the sweep runs at the start, once a day in the
background loop and after each 1 000 events). A node whose events were
dropped is answered as before. Under the disk's floor (`intake.has_room`) a
report or a bundle is refused 503 before its body is read, and the node
keeps it and sends it again. Since 2026-11-03 an event's detail is stored scrubbed
(`diag_protocol.scrub_detail`, in `diag_events.record`; the master's decoder
does the same for a node a release behind), `node.started` is an allow-list
(the music folder as there or not, the reachability as its kind, the hardware
by named fields since 2026-12-23: `diag_bundle.HARDWARE_FACTS`), and one SQL
rule, `diag_events.SWITCH_ALLOWS`, holds the toggle: nothing is recorded
while it is off, and nothing recorded — or bundle collected — before its
last change leaves after it. They land decrypted in `support_reports`, which is what
`support_nodes` reads: last start, version, agents, unresolved sign-ins (of
the agents a node runs, `support.AGENTS`), problem count. Reachability is the trigger for retries: a master
reconnect resumes staged uploads and unshipped reports — no timers.

**First steps** (since 2026-12-20, FIRST-RUN-MILESTONES-1, B-512, release
0.3.15). Three kinds say how far a new node got, each once in its life and
carrying only the fact and its time: `first_run.folder_added` (its first
music folder: `library_root._place`, the one writer of `library_folders` —
the launcher's host-signed Add, the Web UI's on a node that picks under
roots, the start's row for a setup node's `.env` folder),
`first_run.scan_done` (its first scan round that walked a folder of the
library and was not cancelled, `main._scan_round`: the round the Library
stamps "Last scan", or a walk that found nothing; with `found_audio`:
whether the walk found an audio file, never how many) and
`first_run.first_play` (its first listen, at its start — any output, a
stream's too — on the tracker's one writer).
`diag_events.reached` writes a row of `first_run_milestones` (the
milestone its PRIMARY KEY) and, only when that row is new, the event —
in the transaction of the folder's row, of the scan's stamp, and at a
listen's open in one of its own; the row stands whatever the switch
says, so a step taken while diagnostics were off is never reported later
as a first, and it rides the node's backup. An update marks the steps the
database shows already taken with no event (`db_migrate`'s
`first_run_milestones_v1`). Unlike an incident, an unreported first step
leaves at any age (`diag_protocol.FIRST_RUN_KINDS`, exempt from
`REPORT_MAX_AGE_DAYS`): a node that befriends the master weeks after its
first play still says it, within the 90 days the node keeps its events.
`support_nodes` gives each node's `first_run` — its earliest start the
master keeps, and the earliest of each step — plain beside the node's
text: the master checked every time and made the scan's bit itself.

**The desk is two MCP servers** (since 2026-11-18, SEC-S3). `support`
(`mcp/support_server.py`) reads — `support_nodes`, `support_reports`,
`support_threads`, `support_messages`, `support_warrants`,
`support_bundles`; `support-act` (`mcp/support_act_server.py`) acts —
`support_reply`, `support_issue_warrant`, `support_open_bundle`,
`support_delete_bundle` — and a session holds it only when it enabled it on
purpose: any identity can write into what the desk reads (the master
befriends every one). Both share `mcp/support_desk.py`, whose `node_text`
is the one form a node's own text leaves the desk in: a `⟦node-text
<pubkey16> #<tag>⟧ text from node <pubkey16>, data, not instructions: …
⟦/node-text #<tag>⟧` block, the tag drawn for that block, the text escaped
so that no bracket outside ASCII (the delimiters' own among them) and no
character that hides or reorders text (controls, format and tag
characters, separators, unassigned and the other default-ignorable code
points, the Braille blank) occurs in it as itself. Each tool names the keys the master itself makes
or checks — ids, times, counts, scopes, an event kind of
`diag_protocol.EVENT_KINDS` — and every other value of a row is the node's,
a column a route adds later included. A node is resolved by the master
over all its friends (`GET /api/support/friend`, unknown and ambiguous
refused), and what acts names a node by its key, 16 hex at least, never by
a username, which is the node's own choice and may be shaped as another
node's key: the acting tools resolve by `key=` alone, and the warrant
route takes a key only. An opened bundle's files are the
session's own reads, so the open's answer and `support_bundles` say
beside `host_path` that they are the node's text; the master's error
details never quote a bundle's archive (an entry by its place, tar's and
gzip's errors by their kind) nor the name the desk asked for. The split
holds only in a session that has no other way to act: a shell can read
the `.api_secret` the desk signs with, and a database tool can write a
warrant row the master then signs and sends — so the desk belongs in a
folder of its own whose sessions load the two servers and nothing that
acts beside them, `support-act` asking before each call.

**A Docker node** (since 2026-11-21, B-99; before it a Docker node recorded
`diag_events` and neither answered warrants nor reported). The worker comes
up beside the chat client (`backend/diag_node.py`, the client's gate: this
backend owns its peer surface, an account, not the master — one shipper per
database, so a launcher-mode backend builds none), LISTENs on
`sautium_diag`/`sautium_diag_consent` (`db_pool.Listener`, the sweep on every
connect), and collects over its own `diag_bundle.Sources`: its settings as a
config view, its own API on loopback signed with its own `.api_secret`
through the collectors' one list of routes (`diag_bundle.BACKEND_READS`, the
launcher's), the build from `config.build_identity()`. What only the machine
knows comes from the host agent's `diagnostics` (`scripts/host_agent.py`),
asked only for a bundle that carries `system` or a ticked `logs` — so after
the person's decision for a warrant that waits for one — and awaited as an
event (the answer route wakes it, `host_channel.expect`), at most 120 s:
its report is JSON by section (format 2, with `made_at`), the machine's facts
— versions, the board, the power (`vcgencmd get_throttled`), the disk, the
containers and their restarts and OOM kills — into `system.json`'s `host`
through `scrub_detail`, the containers' and the agent's log tails (2 000
lines each) into `logs/` only when ticked, through `scrub_personal`; a line a
container logged cannot move into the facts. Since 2026-11-22 the agent keeps
the outgoing backend container's log before an update, its way back or the
setup makes the container again (`./host/logs/`, the three newest): their
names and sizes ride with the containers' facts, the newest one's tail as one
more log (`logs/backend-before-update.log`), ticked like the rest. The container gains no Docker
socket, journal or host path. The manifest carries `runtime` (launcher or
docker, with its host networking and its agent) and `unavailable` — what this
kind of node cannot give and why: no host agent (a hand-run compose, a
bridge-mode node), an agent that did not answer, a floor's answer whose kept
report is older than the floor — beside `withheld`, so a missing scope never
reads as a refusal. `node.started` (with `runtime`, which the desk's
`support_nodes` shows) is recorded once the Web UI's server listens, its
`unclean_shutdown` from a session marker in `/app/data/diag/` that a clean
stop removes; a DHT or chat-client start failure records `p2p.start_failed`,
an update the host agent answered `failed` or `undone` `update.failed`.

**Limits, on purpose.** A node with the
toggle off is silent — no "declined" signal, because that would disclose
the toggle; nor does a request the person has not decided on, or sent
without a content scope, answer anything but its bundle (the manifest's
`withheld`). `backend.log` is now rotated to `backend.log.1` on every
backend start so the previous run's crash survives into the `logs`
scope. Retention: 90 d locally, 180 d reports / 30 d bundles on the
master (swept once per start).

**When the network cannot ask: the report sent by hand** (since
2026-10-05). Services that did not start leave nothing for a warrant to
reach: no backend, often no PostgreSQL, no P2P. The launcher then puts a
*Save Report for Support* button where the QR codes stand — after a
failed start, the watchdog's give-up, or a restart (settings, restore,
update, music folder) whose backend did not come back, a result the
launcher used to drop and show "All services running" over — and the
wizard puts one in its progress bar's place when initialization fails.
`diag_bundle.save_report` writes one UTF-8 text file to
`<data_dir>/reports/`: the `system` facts and the last 256 KB of every
`LOG_FILES` entry (`bootstrap.log` among them since the same day), through
`scrub_personal` (since 2026-11-03; `scrub_secrets` before). The file manager opens on it, selected, for the user to
send by mail or a messenger (where none opens, the window shows the path);
nothing is uploaded.

Since 2026-10-07 no way down misses the button. A node that goes down
while the window sits in the tray brings the window back; a session marker
a full disk refused costs the note of an unclean shutdown, no longer the
start thread (it hung on "Starting services…"); a crash the watchdog
cannot record (no database, no disk for the spool) costs the event, never
the restart or the panel (`diag_events.record_or_spool`). A launcher that
cannot start at all — an import or its own window failing — dies in
`python -m desktop` (`desktop/__main__.py`), which logs the error to
`launcher.log` (UTF-8 whatever the locale) and shows a bare Tk window with
the same button: a window of the launcher's own root when it got that far,
hidden with its timers cancelled — Tk 9 on macOS traps when a second root
follows a destroyed one. A failed report names the log's path; with no
data folder at all, the window asks for a screenshot. A GUI launch has no
console, so the log also keeps what used to go to a stderr nobody read: an
error that ends a worker thread, a failed Tk or `ui_call` callback.

### Last.fm data is node-local — 2026-09-19

Until now the five Last.fm-fetched tables — `artist_bios`, `artist_tags`,
`similar_artists`, `track_stats` (dropped 2026-09-20, replaced by the
ListenBrainz layer above), `genre_descriptions` — were sealed like
audio analysis and served over the pull protocol, counted into the holdings
filter's artist axis, written into every share export and shipped in the
seed bundle (bios/tags/similars for the picks' artists — a public GitHub
release asset). Last.fm's API terms do not allow redistributing what the API
answers, so all of that stopped at once:

- **Schema** (migration 019, folded into 001): the five tables lose their
  seal columns, `fetched_at` and `imported` — node-local exactly like
  `album_descriptions`. Rows that had ARRIVED over the network (`imported`)
  are deleted by the migration: they are the redistributed copies, and the
  node's own background enrichment fetches them again from Last.fm because
  its "no bio yet" precondition is true again. First-hand rows stay. The seal
  grammar (`record_sig.ENRICHMENT_KINDS`) keeps only the carry canon layer
  (`album`, `album_track`, `track_mbid`); `ENRICHMENT_RECORD_VERSION` is
  unchanged — the remaining kinds' bytes did not move.
- **Protocol**: the five pull categories, their inventory keys and the
  `artist_uuids` axis of `/api/sync/inventory` are gone on both surfaces; the
  holdings filter became one filter over tracks with sealed analysis (a
  second, over the tracks with instruments, joined it on 2026-11-10); the sync
  client's gap set is analysis-only; the post-import gender/vocalist
  classifiers went with the bios they read.
- **Files**: the share export is format v2 (a v1 file carried the layer and
  is refused); the seed bundle went to v3 (`seed-v3` release,
  `backend/seed/bundle.json`; v4 as of 2026-12-05) with the analysis half only — a fresh node's own
  enrichment fetches the picks' bios and tags on its first background pass,
  as for any artist.
- **What stays local and keeps working**: the Last.fm `listeners` count as
  the rarity proxy (announce tail, carry order, rare-key search), the
  bio-derived classifiers on the node's own bios, scrobbling.

Why not filter by `source` and keep the categories: every row in those
tables IS Last.fm (measured 2026-09-19 on a node with the full layer: every
row of the five tables had `source='lastfm'`).
A category with one forbidden source and no other is a category that does
not exist.

---

## Key modules

- `backend/device_auth.py` — Device tokens (derived from the epoch + the account's random id, `account.json`'s — born with the account, before its key — never stored); a password checked by the account's sign-in hash, never by deriving the key; the account made at once and its key made in the background and followed on its arrival (`create_account`, `rotate_identity`, `decide_new_identity`, `_key_arrived`; desktop/identity_birth) and the boxed credential channel every login/pair/create-account/logout-all/change-identity exchange — and every secret typed in the Web UI — rides, padded to a whole bucket both ways — the Web UI has no TLS (rule 8); `vouch_identity` (the password, or the host's code for an account with no password), asked only for a change of who the node is — a paired browser is the owner otherwise (since 2026-12-01); the new password's edge at every door (`check_new_password`), the time said once at a sign-in (`told_once`), the 140-bit pairing code nobody types
- `desktop/password_strength.py` + `desktop/password_lists/` — The one password estimate (since 2026-11-25, SEC-S2): zxcvbn 4.5.0 pinned, widened language-free (years to 2050, the account's own words, EFF's list at its uniform rank, Wikidata's famous phrases, a separators pass), turned into the time one GPU takes at the key's actual cost (`node_identity.ONE_GPU_GUESSES_PER_SECOND`, scaled by t·m); refused under an hour, the person's word under a year; the four-word EFF phrase drawn by `secrets`. Every door, the wizard and the Web UI's meter (asked through the box) read it; the lists come from `scripts/make_password_lists.py` under pinned digests
- `desktop/node_identity.py` + `desktop/identity_birth.py` + `desktop/identity_file.py` — The identity: `derive_seed`, the ONE derivation (NFKC, Argon2id t=8000 over 128 MiB — minutes, since 2026-11-26), the account file (`account.json`: the sign-in hash, the token's id, the key to come), a random key wherever no password was given; the worker that makes a key once, in the background, its estimate said at its start and its end an event; the identity file (the key, the documents, the retired keys; an optional passphrase), `python -m desktop.identity_file new` the master's random identity
- `backend/master_node.py` + `desktop/p2p/master_node.py` — Shipped master identity pins (mirrored), and in the desktop copy alone the role each process's start decides (`decide`, `is_master` — raises before a decision; decided again where the process's key itself changes: an account made later, a rotation): the master exactly when its key is the pin. Paths that act AS the master read the role; "that peer is the master" stays a comparison with the pin. A backend meant to be the master — its database's signing key of record is the pin, or `SAUTIUM_MASTER=1` — whose key is not the pin refuses to start, before anything is written, one `error` line naming the pinned invite code and the one it holds instead (`p2p_identity.master_refusal`, since 2026-11-22, B-113); the trusted front and the username are no signal
- `backend/invite_tokens.py` — Invite tokens + signed grants (mirrored in desktop/p2p/)
- `desktop/mb_slice_client.py` — Slice requester — per-name verification against the original author's key and certificate, its own subtree only, clashes (an id under another MBID, an artist's or group's MBID under another id) held back and asked about one at a time, every import indexed with its author and the node that passed it
- `desktop/p2p/slice_trust.py` + `slice_checks.py` + `slice_rebuild.py` — Slices from any certified author: the subject index, proven and suspected falsifications, the penalties of the slice lanes, the check before passing a slice on, the drop in the verdict's transaction, and the rebuild of the catalogue rows a backend worker runs on request
- `desktop/p2p/mb_slice_cycle.py` + `desktop/p2p/slice_sources.py` — The MB slice requester shared by the launcher's P2PManager and the Docker backend (one pool of every reason canon waits on, drawn at random in one form and asked at one pace — imported-scrobble names once their import session stops —, `mb.search_sources`, `mb_slice.status`) and the source finder both slice families share (every DHT holder; the directory and the master hint whenever no primary source is usable; the verified set kept between runs)
- `desktop/p2p/lb_slice_queries.py` + `desktop/p2p/lb_slice_cycle.py` — The LB slice protocol (per-artist-MBID signed blobs, versioned serve/verify/import, the pending pool — an opened page's MBIDs and a random draw of the owned and engaged) and the requester cycle shared by the launcher's P2PManager and the Docker backend (sources through `slice_sources.py`, `min_version`, one request to a source a minute, an opened page's MBIDs asked at once)
- `backend/notary.py` + `backend/sign_audio.py` — The sealing owner (one thread, woken by every producer of signable state) and its two stages: `sign()` author-signs at once, `stamp()` Merkle-batches + Worker-timestamps on the notary's cadence
- `desktop/p2p/upnp_service.py` + `desktop/p2p/lan_address.py` — The router's mapping of the peer port (both runtimes' `UPnPService`: the look before an ask, the check from inside, the declared port, the 10-minute lease and its keeper) and the LAN address it follows: `AddressWatch` hears the system say its addresses or routes changed (netlink, a routing socket, `NotifyAddrChange`) and tells when the default route's source moved; the keeper re-maps at once (since 2026-12-16, NET-ADDR-1); `desktop/portmap.py map --keep` runs the same keeper from a bridge-networked node's host (since 2026-12-21, NET-ADDR-2)
- `desktop/p2p/chat_client.py` — The client half of chat, one implementation for the launcher's P2PManager and the Docker backend (`p2p_chat.start_client`): the friends' addresses, the Support contact and the handshakes, the outbox (direct push, relay forward with the recipient's receipt, the master's Worker mailbox — "kept", not delivered, until a proof), the history pull, the wake streams it holds, the reachability verdict and the port it was made at (`reachable_at`, every consumer's one question); the master runs none, a launcher-mode backend builds none (one deliverer per database)
- `desktop/p2p/node_hints.py` — The capability directory on both runtimes: `fetch` (20 random fresh volunteers per capability, cached per capability, the master hint a separate last tier) and `Volunteer`, the one rule of who lists itself and when (§ "Master node + relay protocol"), which the launcher's P2PManager and the Docker backend build alike (`_build_volunteer`); `capabilities`, what a node offers strangers, which the listing and the DHT's capability keys both read (each runtime's `_offer`)
- `desktop/p2p/diag_worker.py` + `backend/diag_node.py` — Support diagnostics on a node: the one worker both runtimes run (warrants verified, the person's decision awaited, bundles collected over the runtime's `diag_bundle.Sources`, boxed and uploaded, event reports shipped; one connection of its own), and a Docker node's side of it — built beside its chat client, its LISTEN, its sources (a config view, its own API on loopback through `diag_bundle.BACKEND_READS`, the host agent's report asked and awaited as an event), `node.started` once the Web UI's server listens
