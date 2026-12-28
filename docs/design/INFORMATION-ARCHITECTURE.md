# Sautium — Information Architecture

_v1 · 2026-04-23 · source of truth for UI navigation, screens, and state flows_

This document defines the app shell, screen inventory, navigation model,
and interaction patterns for the mobile-first Sautium web UI. It is
**complementary to `POSITIONING.md`**:

- `POSITIONING.md` answers "what kind of product is this, what does it
  feel like, what are the design principles."
- `INFORMATION-ARCHITECTURE.md` (this file) answers "which screens
  exist, how do they connect, how does state transition."

---

## Scope

- Mobile web UI (target baseline 360 × 760; each layout is its base
  design scaled to the width, per `backend/static/tokens.css` —
  `backend/static/CLAUDE.md` §"Scaling model").
- Tablet and desktop are **layout modes of the same UI**, not
  separate pages: one set of screen renderers, and one raw-px
  breakpoint selects `compact` (< 600) or `tablet` (≥ 600; shipped
  2026-09-11 at 768, at 600 since 2026-12-08); a `desktop` mode is
  reserved, not designed. See §"Layout modes — tablet / desktop".
- The view layer is `index.html` + `style.css` + `app-shell.js`
  (routing and every screen) + `player.js` (transport / SSE) — see
  `backend/static/CLAUDE.md` §"View-layer architecture".

---

## Navigation model

```
┌──────────────────────────────────┐
│  status bar                      │
│  ┌─── header (ctx-dependent) ──┐ │
│  │  ← back  |  title  |  ⋮     │ │
│  └──────────────────────────────┘ │
│                                  │
│         CONTENT AREA             │
│         (current tab, may        │
│          be a pushed detail)     │
│                                  │
├──────────────────────────────────┤
│  [mini-player]                   │   ← visible only when queue
├──────────────────────────────────┤       has content or HQP is
│  🏠   🔍   👥   ☰                │       playing/paused
│ Home Disc Fr  More               │   ← 4-tab bottom nav
└──────────────────────────────────┘
    AI  ← AI FAB, bottom-right, above the mini-player
```

### Bottom tab bar (4 slots)

| Icon | Tab | Role |
|------|-----|------|
| 🏠 | Home | Personalised entry: favourite artists, recommendations, new in library, listening history |
| 🔍 | Discovery | Search + advanced filters + shuffle-mosaic |
| 👥 | Friends | Chat + invite flows (MVP == current interface) |
| ☰ | More | HQPlayer / Audio output / Profile / My gear / Library / Beyond your library / Offline databases / AI assistant / Network / This machine / Support — bottom-sheet drawer |

### AI — FAB only

AI assistant is **not** a bottom tab. It is a **floating action button** in
the bottom-right corner, shown while at least one AI provider is
configured. Tap opens a chat sheet with the current session list. The chat
receives no screen context: the request carries the message, and the
assistant asks what is playing itself (`get_player_state`, since
2026-11-19). Passing the open screen (`{screen, id}` —
Artist X, Album Y, HQPlayer settings) was designed in 2026-04 and is not
built.

FAB is hidden inside pushed detail screens if it would overlap
important content, and hidden when Now Playing is expanded full-
screen (dismiss-to-return pattern).

### Mini-player (persistent bar)

A single row above the tab bar. Visible when:

- `queue.length > 0`, OR
- `hqp.state ∈ {playing, paused}`

States:

| Playback state | Bar content |
|----------------|-------------|
| Playing / paused | album thumb · title · artist · play/pause · (skip) |
| Stopped with a queue | the first queued track · ▶ Play · next |
| Empty queue + stopped | bar is **hidden entirely** |

Tap anywhere on the bar → expand Now Playing sheet.
Tap play/pause icon → toggles without expanding.

### Now Playing sheet (modal overlay)

Full-screen modal that slides up from the mini-player. Designed per
the `docs/design/reference/claude-design-bundle/project/Now Playing
v4.html` reference, with the five-button transport row of `Now Playing
v5.html`. Contains: album art, metadata row (Hi-Res badge,
key, BPM, energy; the `[30s]` badge of a streamed excerpt went on
2026-12-21 with the excerpts), a progress bar that seeks on tap or
drag, the transport row (queue · previous · play/pause · next · radio)
and the Similar tracks shelf. Previous, here and on the lock screen,
restarts the track past its first 3 s and goes to the track before within
them (since 2026-11-25). The artist and album lines open their
screens. The lyrics button is parked (hidden since 2026-08-24) until the
lyrics sheet exists; HQPlayer is reached from the More drawer, the sheet
has no shortcut to it.

The transport row ends with the **Radio toggle** (`#npRadioBtn`, a
stroke-only transistor-radio glyph where the reference draws Repeat;
since 2026-05-26). It is a status indicator, not a selected pill: on
tints the glyph amber, nothing fills. Its state is the `radio_mode`
field of the status stream, never the tap — see "Radio" under Play vs
Queue semantics.

Dismiss: the chevron-down in the header or Escape (on the tablet also a
tap on the scrim). Sheet collapses back to mini-player bar. On a touch
screen a drag down dismisses it too (since 2026-12-13, SWIPE-SHEETS-1,
B-418): from the header row, or from anywhere on the sheet while it sits
at its top — in a sheet scrolled down the drag scrolls it, and one that
lands on the seek bar seeks. Released past a quarter of the sheet's
visible height, or flung down, it leaves; otherwise it springs back. The
mouse keeps the chevron, and the page under an open sheet never pulls to
refresh.

### More drawer

A **bottom-up sheet** in composition B (since 2026-12-08, MORE-BUILD-1 —
MORE-IA-2 § 4.1): two rows, HQPlayer and Audio output — daily, their value
a line wide — then the other sections as tiles, three a line: an icon over
its label (two lines at most) and a state line in the rows' hint style
where the section has something to say. A state appearing never moves the
grid (the line keeps its height empty, the columns are equal and cannot
widen, a line of tiles takes its tallest tile's height), and a capped list
scrolls without shrinking its rows or tiles. The tiles: Library, Streaming
library, Offline databases (not drawn on a machine too small for them that
holds none: eight tiles), Profile, My gear, AI assistant, Network, This machine, Support.
This machine says the most urgent of a weak supply, "HQP DAC gone"
(only while the output is HQPlayer on this machine and it runs, since
2026-12-12, B-415), HQPlayer on it stopped or stuck, an update offered
("Update 0.3.6"), else the board ("Raspberry Pi 5"); Support says a
request waiting ("1 request"). The states follow
events the page already hears — the notices' snapshot (`update.available`,
`support.request.*`, `hqplayer.dac_gone`) and HQPlayer here's reads, which
the drawer hears without asking HQPlayer itself — and the hardware answer
and the databases' own, read at the drawer's build and each open; never a poll.
What becomes of the AI models moves no tile (since 2026-12-22, B-556: a
launcher whose models still installed opened with eight). The guidance
trail's dot marks a tile as it marks a row: This machine for `this_node`
and `update`, Support for `support_request`, Profile for `verify_email`
and `listening_accounts` (since 2026-12-22, B-550: where Last.fm and
ListenBrainz connect, once the first scan brought music), Library for
`music_folder` and `analyse_library`, AI assistant for `ai_signin`. The
sections:

- HQPlayer (status of the selected HQPlayer, quick-access to DSP, and —
  last, for an HQPlayer on another machine — its library: import/sync,
  rescan, forget, with the `hqp_library` guidance trail leading there; the
  connection itself is chosen in Audio output)
- Audio output (`#more/output`) — the Output picker (HARDWARE-TIERS
  §2.6): every HQPlayer the network scan found or the owner added (one
  entry each), local devices via the built-in engine
  (WASAPI / ASIO / CoreAudio; listed only where the backend runs
  natively) with an exclusive-mode toggle, DLNA renderers, and "This
  device" (browser playback); one scan on open + Rescan, and one "Add
  device by address" for HQPlayers and renderers alike. The scan says
  itself under the Rescan button (since 2026-12-01, OUTPUT-SCAN-1), whoever
  started it: while it runs a line and a bar of the addresses asked of the
  total, the button busy, redrawn in place; after it what it looked through,
  when and what answered, and — where nothing answered or a device the node
  knows did not — why a device is often missed (it sleeps). A renderer an
  earlier scan found, pinned or chosen, and a registered HQPlayer, that the
  last scan did not reach stay listed, dimmed, "not answering now". Since
  2026-12-10 (B-369) every renderer chosen as the output is kept, as one
  added by address is, and listed at once after a restart; each renderer row
  carries the HQPlayer rows' dot (Online, Not answering now, checking…); the
  scan asks the kept renderers first and its word (`running.kept`) redraws
  their dots in place mid-scan; any change of the kept renderers (`listed`)
  reads the list once; a kept renderer goes only by its ×, which since
  2026-12-11 (B-370) asks in the row's place with the chat row's confirm
  bar, Cancel where the × was, and holds the forgotten row
  still there until the screen is left. The drawer
  row's hint shows the active output's label from the SSE `output` field.
  Browser-renderer semantics: the tab that taps "This device" becomes
  the renderer (its tap doubles as the autoplay-unlock gesture); the
  tab a person picks displaces the old one via a `released` directive,
  and since 2026-12-22 (B-557) one that only comes back to an output
  another tab holds is released itself; a renderer tab closed, or out of
  hearing (a phone in a pocket whose channel dropped plays on), leaves the
  output stopped after a short grace at the last second heard, where Play
  resumes, and the queue survives for any output to pick up; its listen is
  held till the tab is heard again or something else plays (since
  2026-12-23, B-599). Since
  2026-12-22 (B-552) the renderer tab's own Pause, Play and Seek act on its
  `<audio>` at the tap, node or no node, and it keeps its mini-player while
  the node is away; a Pause from any other page needs the node.
  Below the devices, "Output quality" for DLNA and This device: Lossless
  (FLAC, the default), Opus 192k, Opus 96k — for listening away from
  home; HQPlayer and local outputs are always lossless, and a change
  applies from the next track.
- Profile (`#more/profile`) — you: identity, Account (email, nickname &
  password), Devices (Add a device, Sign out), Backup, Listening services
  (Last.fm and scrobbling, ListenBrainz and its submissions), Listening
  history (since 2026-12-08; the hardware profile went to This machine,
  the audio chain to My gear)
- My gear (`#more/gear`) — the audio chain: the gear list and Add gear,
  each device's page under it (`#more/gear/<id>`, its Back to My gear),
  and with a device in it System analysis and the Upgrade advisor (Profile's
  "My setup" until 2026-12-08)
- Library (`#more/library`) — the music folders (since 2026-11-26,
  LIBRARY-FOLDERS-1: every folder the library was given, each with its
  state — a dot, "Not connected" dimmed, never red — its albums and tracks,
  and "Forget this disk (folder) and its albums"; a disk plugged in that the
  library never had on top, Add / Choose a folder…; the copies under no
  folder as "Elsewhere"; "+ Add a folder" under the roots, or the line
  naming where folders are added — the launcher's window, the node's .env),
  owned counts, enrichment
  coverage (instruments among them), scan/enrich actions, and the owner's
  "Recognise instruments" switch with this machine's estimate (shown
  wherever the node has the ML stack, owned tracks or not). (Node backup and restore are launcher
  functions — `BACKUP.md`; since 2026-11-19 the Web UI makes a backup too,
  Profile › Account › Backup › "Back up now", the file kept on the node;
  restore stays the launcher's and the CLI's.) Since 2026-12-08 its
  Enrichment holds "Re-analyze synced audio" where sharing is on and this
  machine analyses, and its line leads to This machine › Background work.
  Since 2026-12-23 (KEY-TEMPO-2) also "Read key and tempo again", the switch
  of the re-read of old tracks with its progress under it — shown only while
  this machine analyses and such a track is left.
- Beyond your library (`#more/phantoms`) — the catalog the node knows but
  does not own; its own screen because it is its own catalog, with the
  owner's `discovery.phantom_layer` switch ("Discover new": off, nothing new
  is added, nothing streams, and no place shows it — since 2026-12-13), the
  Library's figures under it (the owner's order, 2026-12-13), and then —
  since 2026-12-13 (PHANTOM-PLACES-1, B-425) — where it shows:
  one switch per place (`phantoms.<place>`), under a small heading per
  screen in the order of use — Home (Favourite artists, Recommendations),
  Now Playing (Similar tracks), Artist page (Similar artists, Missing
  albums, Popular tracks), Album page (Similar albums), Genre page
  (Artists), Discovery (its search and MusicBrainz), Radio ("Radio and Play
  similar", radio's `radio.streamed` of 2026-11-22, its label until
  2026-12-13 "Radio plays tracks you don't own") and Assistant — each shown
  off and disabled while Discover new is off; one line over them says what
  off means: the place lists his own music, filled from his library. The
  server answers each place by its switch (`routers/settings.phantoms_shown`),
  in the query, before its cut; the page's stream says the switches
  (`phantoms`) and a page showing a place whose switch moved asks it again.
  Listening history and the queue have no switch: they are his own acts. A
  page of music he does not own opened by a link opens whole; only its
  neighbours follow their switch. Then the Enrichment figures, the
  footprint and the one explicit removal. **"Beyond your library" is the user-facing name only** (the
  owner's pick of 2026-12-13; "Streaming library" until then) — "phantom"
  stays the internal term in the route, the API, the settings keys and the
  CSS, and everywhere else in the docs
- Offline databases (`#more/databases`) — the bulk open-data dumps a node
  may hold locally instead of asking the network for every fact: the
  MusicBrainz catalogue and the ListenBrainz listening statistics
  (2026-09-21), lyrics later. Each is opt-in, sized in gigabytes, and runs
  the same `dump_job.DumpJob` shape, so the screen is one block renderer
  over `DUMP_FAMILIES`. Its own section rather than rows on Library or
  Beyond your library: the dumps are neither the user's files nor a catalog
  of music — they are reference data the whole node reads, and the set of
  them grows. A machine that cannot carry them and holds none is not
  offered them (a Nano node since 2026-11-25; the machine's own facts since
  2026-12-22, B-556, the owner's: the reason was always the machine):
  under 8 GB of memory, or its database on a memory card or a USB stick
  (`dump_common.obstacle`, beside the job; `/api/settings/databases`'
  `offered`). The drawer has no tile there and the screen reached by its
  address says which. The hardware profile, the AI models and their switch
  are not asked; the free disk hides nothing, because it changes — the job's
  budget answers
- AI assistant (`#more/ai`) — which agent answers the chat and its sign-in;
  also Claude Code's sign-in whenever gear research waits for it, since
  research runs on Claude Code whichever agent answers the chat
- Network (`#more/network`; Sync & P2P at `#more/sync` until 2026-12-08,
  no shim: that address lands Home) — the network's own background lines
  (since 2026-11-27 every other notice is a toast and its state on its own
  domain's screen), Sharing (P2P sharing, Pass on, Auto-sync interval,
  Rare-artist keys, Carry for others), Relay, Now (last sync, friends
  online, reachable, identity, market), Learn more
- This machine (`#more/machine`, since 2026-12-08) — keeping the box well:
  Sautium (the version and Check / Update through the host agent, Restart
  where the image holds the node; since 2026-12-12, PI-POWER-1, Stop Sautium
  beside it where the host agent runs and its user lingers), Hardware
  (Machine, the hardware profile and its line, Headroom where sharing is on;
  since 2026-12-12, PI-POWER-1, Restart machine and Turn off machine where
  the host agent can act on the machine — disabled, with a live countdown
  under them, within 10 minutes of the machine's start — else the one
  command that allows them; whatever disables one of the three, the act
  under way, an update, a backup being made, another program's hold on
  the shutdown, is said under the disabled buttons with its time so far), HQPlayer on this machine
  (where the HQPlayer the node drives is here and a host agent can act on
  it: a row to its page), AI models (the switch, Models in memory), Quiet
  hours (and the databases' night window, named and linked), Background
  work (Background enrichment and its lines; since 2026-12-11, BG-ROWS-1,
  the Last.fm allowance, then the text embeddings embedded and waiting per
  kind, counted where vectors are made — a pass's or an analysis run's end
  — and at the library's word that its owned set changed), Disk (Downloaded
  models).
  Its page HQPlayer on this machine (`#more/machine-hqplayer`, the owner's
  word of 2026-12-08) holds HQPlayer's state, the DAC row with its notice,
  Start / Stop / Restart or the `./sautium hqplayer` line — reached whatever
  the output
- Support (`#more/support`, since 2026-12-08) — Ask for help (Write to
  Support, opening the Support contact's chat under the line Friends gives
  it; a request waiting with its Review, or what went), What Support sees
  (Share diagnostics with support, What leaves your machine), Diagnostics
  (Diagnostics from this machine, where a host agent is installed), Guides
  (sautium.net's guides; HQPlayer › Diagnostics while HQPlayer is the
  output)

The drawer's header carries the title and, on its baseline at the right
edge, a link to the website (sautium.net). The About screen that held the
version, the licence and the links out was removed 2026-09-26 to keep the
drawer short; the site's footer carries the guides, the privacy page, the
licence, the source and the third-party notices. Every link to the site
carries `#node=<origin>` — the origin THIS device reached the node by, in
the URL fragment, so the site can offer "Open my Sautium" without the
address ever reaching a server log or a Referer (`rel="noreferrer"` on the
links plus the page-wide `no-referrer` policy). The same `siteLink()`
helper feeds the header link and the three contextual "Learn more" rows:
Audio output → the phone-as-speaker guide, Network → the privacy page,
Beyond your library → the streaming-library guide. A link to sautium.net
navigates in place — the site is the other half of this system, and its
"Open my Sautium" brings the user back; any other outbound link opens a
new tab (since 2026-09-22). The drawer never grows
past the viewport: it stops a strip short of the top and its rows scroll
inside it.

The Web UI carries the Sautium mark as favicon and touch icon and a
web-app manifest (`site.webmanifest`, `display: standalone`, since
2026-09-22). On an iPhone "Add to Home Screen" opens it as a web app
without the browser's chrome (WebKit opens every site added there so) —
a pushed screen's own chevron (`goBack`) is then the visible way back.
Chrome on Android installs only a secure origin: over the LAN's plain
HTTP its "Add to Home screen" makes a shortcut that opens in a tab, the
browser's bars kept (Chromium's installable_evaluator; MORE-IA-2's
frames, 2026-12-07); a TLS front with a real name installs it.

The drawer is dismissed by a tap on the scrim, its handle or its close
button, by the More tab again, or by any other tab — and on a touch screen
by a drag down from its handle or title row, or from its list at the
list's top (since 2026-12-13, as Now Playing's). A row closes the
drawer and navigates to its section; on the tablet, Back from a section
reopens the menu. The HQPlayer row is listed only while HQPlayer is the
selected output.

The drawer's rows are one DOM node in every layout mode: `compact`
shows them as this bottom drawer, `tablet` as a centred card over a
scrim. See §"Layout modes — tablet / desktop".

---

## URL hash routing

The URL stays hash-shaped, so refresh and deep links work, but since
2026-09-25 the router never assigns `location.hash`: a push is
`history.pushState` followed by `render()`, and Back / Forward arrive as
`popstate` (the iOS 27 reason is in `backend/static/CLAUDE.md`
§"Navigation and screen architecture"). A hash that names no screen is
replaced by `#home`. On the tablet a More window also stamps its depth
into `history.state`. The routes:

```
#home                        → Home root
#discovery                   → Discovery root (query and filters are screen state, not URL)
#<tab>/artist/<uuid>         → Artist detail
#<tab>/artist/<uuid>/<mbid>  → Artist detail, one namesake selected
#<tab>/album/<uuid>          → Album detail
#<tab>/release-group/<uuid>  → Release group (a record's editions; one album alone opens as the album)
#<tab>/genre/<uuid>          → Genre detail
#<tab>/session/<uuid>        → Listening session
#friends                     → Friends list
#friends/chat/<peer>         → Friend chat thread
#more                        → redirects to #home (the drawer toggles in place, it is not a route)
#more/hqplayer               → HQPlayer screen
#more/output                 → Audio output (the Output picker)
#more/profile                → Profile (own — identity, account, devices, backup, listening)
#more/gear                   → My gear (the audio chain)
#more/gear/<id>              → Gear item detail, pushed from My gear
#more/gear-system            → System analysis (pair matrix), from My gear
#more/gear-advisor           → Upgrade advisor, from My gear
#more/library                → Library (owned counts, enrichment, scan)
#more/phantoms               → Beyond your library (its switches, phantom counts, enrichment)
#more/databases              → Offline databases (MusicBrainz, ListenBrainz)
#more/ai                     → AI assistant (agent, sign-in)
#more/network                → Network (the network's lines, sharing, relay, its state now)
#more/machine                → This machine (update, restart, hardware, models, quiet hours, background, disk)
#more/machine-hqplayer       → HQPlayer on this machine (state, DAC, Start / Stop / Restart)
#more/support                → Support (ask for help, what Support sees, diagnostics, guides)
#profile/<pubkey-prefix>     → Profile (viewing other, read-only)
```

An entity screen nests one level under the tab it was opened from
(`<tab>` = home, discovery, friends, more); the path never accumulates —
an album opened from an artist is `#home/album/<uuid>`. The queue, like
Now Playing, is an overlay without a URL.

### Tab switch semantics

- Switching tabs **resets to tab root** (does not preserve detail
  stack per tab).
- Example: at `#home/album/<uuid>`, tap Discovery tab
  → jump to `#discovery`. Return to Home → back at `#home` root.
  The detail stack is discarded.
- Browser back button reverses hash-history as normal; the history
  includes tab switches and pushes intermixed.
- This is a **deliberate simplification** vs per-tab stack
  preservation (iOS-style). Matches the flat web-navigation
  model and uses browser primitives.

### Now Playing overlay in routing

Now Playing is a **modal overlay that does not own a URL**. Opening
it does not push a history entry; closing it does not pop history.
This ensures: if you're on `#discovery/album/<uuid>`, tap mini-player,
expand, close — you're still at `#discovery/album/<uuid>`.
Exception: tapping "Go to artist" or "Go to album" from inside the
sheet **collapses the sheet and pushes** the entity screen in the
current tab stack (changes hash).

---

## Screen inventory

### Root screens (accessible via bottom tabs)

| Screen | Hash | Contents |
|--------|------|----------|
| **Home** | `#home` | Four horizontal-scroll shelves in this order: Favourite artists · Recommendations · New in my collection (hidden while the node owns nothing) · Listening history (the queues this node played and, since 2026-09-24, cards generated from the imported Last.fm history; hidden while empty). No "See all": a shelf pages along its own row. Favourite artists, Recommendations and New in my collection follow the owner's files: a scan's end, files removed or an HQPlayer library's import (the Library's word `owned`) asks each one's first page again, drawn again only where the answer differs, so a first scan's albums come in without a reload (since 2026-12-21, B-542). |
| **Discovery** | `#discovery` | Search bar (default visible), advanced filters (collapsed), below: horizontal-scroll shuffle mosaic (infinite, random albums from library; with none yet it says so and follows the owner's files until his first albums come, then keeps its draw — since 2026-12-21, B-542) |
| **Friends** | `#friends` | Identity card (invite code), add-by-code form, email-invite form, "Added you" (whoever added our code by plain code: Add back, or dismiss; since 2026-11-07), friends list. (Chat is a pushed detail per-friend.) |
| **More** | — (a drawer, not a route) | Bottom-up sheet: the HQPlayer and Audio output rows, then the tiles Library · Beyond your library · Offline databases · Profile · My gear · AI assistant · Network · This machine · Support |

### Pushed detail screens (within a tab stack)

| Screen | Pushed by | Contents |
|--------|-----------|----------|
| **Artist** | Tap on artist name (anywhere) | Hero (name, photo if available), bio (Last.fm), tags, albums grid, popular tracks, similar artists, Last.fm credit end-cap |
| **Album** | Tap on album cover / title | Cover hero, metadata row (year · duration · format badge), genre chips on a separate row (up to 3), tracklist, **Play all** + **+ Queue** actions. A streaming-library (phantom) album wears a neutral `[demo]` badge in the metadata row beside the streamed-quality badge, its actions are **Stream all** · **Buy** · **+ Queue**; a row whose one full listen is spent is dimmed and reads "Heard in full — it streams once", and an album all of whose tracks are says "Heard in full" in its header (since 2026-12-21; a `30s` tag marked an excerpt row until then) |
| **Genre** | Tap on a genre chip (from Album / Artist / Discovery) | Hero (the top artist's photo behind the genre name), counts line, description prose, Popular tracks, Artists grid, credit end-cap (Last.fm; ListenBrainz when its counts ranked the tracks). Top albums and a related-genre strip were designed and are not built |
| **Queue** (current playlist) | Queue button on Now Playing's transport row | The canonical queue with the playing row highlighted (an equaliser glyph where the other rows carry ×), drag-reorder by the handle, × to remove a row — one that has begun to play since the list was drawn stays, with the toast "Not removed · This track is playing. Next skips it." (since 2026-12-27) —, summary "N tracks · time left". A tap jumps to the row (on the playing row it toggles play/pause); a long press plays the row from its start. The full list is rendered — no "and N more" truncation. Clear and Shuffle were designed and are not built |
| **Listening session** | Tap on a Listening history card | Artists, the tracklist grouped by album — each under whom that album's page says it is by, a row naming its artist where the header has not (since 2026-12-26, B-674) —, Play / Queue replaying the stored slots; one dot at a time (since 2026-11-25): while the session plays, the amber dot on the playing row (a tap jumps there); otherwise a blue dot where the listen stopped — the track and its second, "2:13 / 4:47" — moved by a tap (no play), and **Resume** (at the stop) or **Play** replays the session from it — a radio's runs its station on from there (since 2026-12-19, § Radio). Since 2026-12-20 (B-503) either goes on with that same session rather than opening another: its card moves to the front of Listening history, and when its queue is replaced or ends, the slots it gained (a radio's batches, a track queued) are added after the ones it had, and none it had are removed; the stop moves to where the listen stopped. A card generated from the Last.fm history carries a last.fm chip linking the owner's library |
| **HQPlayer** | From More (the row is listed while HQPlayer is the selected output) or the gear on the selected HQPlayer row in Audio output | Connection (read-only: the HQPlayer's name, address · version · platform, a state dot; a tap leads to Audio output, where another one is picked or added — no editor here since 2026-09-28), Output (mode, rate — a DSD rate named "DSD256", "DSD512 (48k)" since 2026-10-17 —, volume ±1 dB with the Meter chip and HQPlayer's Limited count, the DSP speed factor), Filter (HQPlayer's filter with its facts under it and the full-list picker with the favourites, dither / modulator; since 2026-10-17 each picker row shows its facts — HQPlayer's ratio class, focus words and rating tag and, with an atlas file, the measured chips, a twin's line, an identical group's bracket under the sheet's engine line — with ⓘ opening the name's card over the sheet, and in SDM the modulator opens a sheet of its own like the filter picker, while a PCM dither keeps the plain picker; since 2026-11-17 (AB-1) the two filter slots as two rows when they differ — "PCM filter · 1x" and "· Nx", the one the track runs marked, each opening the picker for its slot; since 2026-12-05 (B-264) both rows whenever HQPlayer reports its slots (one row, "Filter", where it reports none: HQPlayer 5), each with its hint line ("44.1 and 48 kHz sources", "88.2 kHz and above"), the slot in use marked "playing" — or "next", the slot of the track Play would start —, and the headroom marks on the slot in use alone (its row and its picker: the marks are read for the source heard) — the picker's rows with "your pick · N" (the person's own picks in the track's context); since 2026-12-07 (B-305, his word) the favourites live only in each slot's picker (its ★ and Favourites group) — the strip under the rows, which set the slot in use whatever row it sat under, is gone; under the filter rows a "Compare by ear" row: the comparison sheet — a warm-up first (HQPlayer turned down), then the passage chosen on a bar of the track and learned with ▶ Play, Find my filter or Two filters, blind, the steps, the result; the same sheet from a pair in a name's card ("Compare by ear") and from the assistant's `hqp_ab` block; since 2026-10-18, when the queue meets a rate HQPlayer cannot reach (or, since 2026-10-22, may not: a filter described "up" that was not tried), a line in the limiter's colour under the row it names — the filter's after its facts, the modulator's under its row; sinc-M's note (a source of its family above the output rate), which names no stop, is drawn the same way; since 2026-10-23 sinc-Mx, compared with sinc-M only into 705.6 and 768 kHz, is a filter described "up" that was not tried), HQPlayer's own settings (where the HQPlayer is on this computer and the host agent has read its files; right after Filter since 2026-12-08, HQP-ORDER-1, the owner's word), Matrix profile, Benchmark (last run, CUDA offload, this computer, Run / Measure PCM·SDM / Cancel / Results, the run's progress; since 2026-10-02), Diagnostics, and for an HQPlayer on another machine Library (import / sync, rescan, forget). HQPlayer on this computer (with a host agent: before `./sautium hqplayer` the command that records how HQPlayer runs, then its state, the DAC, Start / Stop / Restart) is This machine's page since 2026-12-08 (the owner's word, MORE-BUILD-1 Q6), reached whatever the output; the screen keeps a row to it inside Connection, with its state. Every knob opens the app's own picker, not the OS select dialog (2026-09-26); a picker entry measured on this HQPlayer carries its headroom mark (a dot and its speed), the knob itself only when its setting is tight or too slow, and every knob waits while a benchmark run has HQPlayer. There is no separate DSP screen. The Meter chip opens the peak meter, a sheet over the screen: an analog true-peak needle per channel (the peak before HQPlayer's limiter), OVER, Max, Limited and its own ±1 dB, for setting gain (since 2026-10-07) |
| **Profile (own)** | From More → Profile entry | Identity card (avatar, name, @login, invite, city, bio), account (email + verify, password, Last.fm — the connected username links to its Last.fm page, scrobbling, Listening history), hardware profile, audio chain (gear list) |
| **Profile (viewing other)** | Tap on a user from friend chat header / friend list / future Discover-people (as of 2026-12-05 no control links here: the route opens from its URL alone, and a friend opens the chat thread) | Read-only identity card and CTAs (Send message · Add as friend). The audio chain is not shown — the screen says sharing is private for now |
| **Gear item detail** | Tap on a gear card from Profile | Routed screen (`#more/gear/<id>`): header (brand · model · category · status), research panel (3 states), AI personalised take (only if agent active), My notes |
| **Friend profile / chat thread** | Tap on friend in list | Chat messages, send-message input, identity info |

### Modal / overlay

| Modal | Trigger | Behaviour |
|-------|---------|-----------|
| **Now Playing mini** | `queue.length > 0 OR hqp active` | Persistent bar above tabs, always visible in valid state, tap → expand |
| **Now Playing expanded** | Tap mini-player bar | Full-screen modal sheet (a centred card on the tablet); the chevron, Escape or a drag down collapses it to mini |
| **Queue sheet** | Tap Queue button on Now Playing expanded | Full-screen overlay stacked over Now Playing (a centred card on the tablet); closed by its × or Escape. It owns no URL |
| **AI FAB chat** | Tap FAB | Sheet with chat messages + session list; closes tap-outside or chevron-down |
| **"+" inline bar** | Tap "+" on a track row, or + Queue on an album | "Add to: [Next] · [End]" inside the row; the same "+", turned ×, closes it |
| **More drawer** | Tap More tab | Bottom sheet with entry list; a row closes it and opens its section |
| **A sheet with a handle** | A row or button that asks for a form, a pick or a card (the add-gear family: a friend's name, invite links, Profile's email, password, Last.fm, ListenBrainz and profile sheets, Add gear, Edit brand & model, a setting's picker, the AI key, Diagnostics for support, the data terms, Backup, Add a device, the host's diagnostics, the identity sheet, Add device by address, Music folder; HQPlayer's card of a filter's or a modulator's name) | Bottom sheet (a centred card on the tablet, which draws no handle); its × and a scrim tap close it — but the asking data terms, which have neither, and the identity sheet, which has no scrim close — and on a touch screen a drag down from its handle or head, or from its body at the body's top, through the same close (since 2026-12-15, SHEETS-DRAG-1, B-450) — a half-filled form drops what was typed, a picker answers no pick. While the data terms ask, the drag is Not now; the identity sheet's drag is its × |
| **No drag** | — | The full-screen sheets (Queue, AI assistant, the filter and modulator picker, Peak meter, Compare by ear) and every centred `<dialog>` card — the confirms, Sign out's choice, the notices that must not be missed, the details cards, Sort albums by and Pick variant, which draw no handle (B-450) |

---

## Now Playing state machine

```
                  ┌──────────────┐
                  │   HIDDEN     │  queue empty, HQP idle
                  │ (no bar)     │
                  └──────┬───────┘
                         │ user adds to queue
                         │ OR starts playback
                         ▼
                  ┌──────────────┐
          ┌──────▶│  MINI        │◀─────────────┐
          │       │  (bar)       │              │
          │       └──────┬───────┘              │
          │              │ tap bar              │
          │              ▼                      │
          │       ┌──────────────┐              │
          │       │  EXPANDED    │              │
          │       │  (full sheet)│              │
          │       └──────┬───────┘              │
          │              │ chevron-close        │ × close
          └──────────────┘ OR Escape            │ OR Escape
                                                │
                         ┌──────────────┐       │
                         │  QUEUE VIEW  │───────┘
                         │  (sheet on   │
                         │   top of     │
                         │   expanded)  │
                         └──────────────┘
                         tap queue icon
                         in expanded NP
```

**Invariants**:

- Expanding the sheet does **not** change tab routing.
- Actions inside the sheet that navigate to entities (tap artist,
  tap album) collapse the sheet to mini and push the entity screen
  in the current tab stack.

---

## Play vs Queue semantics

Sautium makes **curation of a listening queue** a first-class action,
distinct from immediate playback. This reflects audiophile listening
workflow: assemble the evening's flow, review the sequence, then
start.

### Action reference

| Context | Tap on track row | "+" icon on row | Main button |
|---------|------------------|-----------------|-------------|
| **Album detail** | Play that track alone (replaces the queue) | Inline bar: [▶ From here] Add to: [Next] · [End] — From here plays the whole album from that track (since 2026-11-25) | **▶ Play all** (replaces the queue with the album) · **+ Queue** (the same inline bar for the whole album; the screen stays) |
| **Listening session** | Moves the blue dot — where Play starts (no play); while the session plays, jumps there; on the row playing now, pauses or plays | Inline bar: Add to: [Next] · [End] | **▶ Resume** (from the stop) / **▶ Play** (from the dot, or the top) — a radio's with the Radio glyph for ▶ — · **+ Queue** |
| **Standalone track** (search result, home feed, Similar, recommendation) | Play now, replaces queue with single-track queue | Inline bar: Add to: [Next] · [End] | — |
| **Track inside Queue** | Jump playback to this position (on the playing row: play/pause); a long press plays the row from its start | — | — |

### "+" inline bar

A tap on "+" turns the row into an inline bar — "Add to: [Next] [End]" —
and the "+" into the × that closes it:

- **▶ From here** (the album page's rows alone, since 2026-11-25) — play the
  whole album from this track; Previous goes back to the tracks before it
- **Next** — insert after currently-playing track
- **End** — append to queue

No hidden interactions on track rows. The one long press is on a Queue
row: it plays the row from its start. Explicit beats clever.

### Radio

Radio is a third verb beside Play and Queue: "keep playing things like
this". It is a mode of the queue, switched by the Radio toggle on Now
Playing, and its seed is always the track that is playing — owned or
streamed.

| Action | What happens to the queue |
|--------|---------------------------|
| **Radio on** | The playing track plays on, uninterrupted. Every other slot of the queue, before it and behind it, is replaced by similar tracks, which arrive in the background a batch of ten at a time: the owner's own and — while "Radio and Play similar" (Beyond your library) is on — a few streamed ones, each played whole, whose rows show their state as their streams come. When more than the current track would be lost, a confirm asks first ("Start radio?" — the replaced queue is archived to Listening history like any replace). |
| **While on** | Three or fewer tracks ahead of the playhead, another batch is appended, seeded from the track playing at that moment — the station drifts and never repeats a track. |
| **"+" / Queue album while on** | Appends as usual; radio stays on. |
| **Any "play now, replace queue"** (a track, an album, a session, the assistant's pick) | Replaces the queue and turns radio off — a radio's session aside, which runs its station on (below). |
| **Radio off** | The queue stays as it is and stops growing. |

A seed that has no audio analysis yet (a stream that started seconds
ago) cannot start a station: the toggle stays off and a toast says so.
An output that is not reachable answers with the output-unavailable
dialog, as every play action does. A radio queue is reordered, trimmed
and jumped in like any other.

In Listening history a station is a card titled by its seed and labelled
"Radio"; opening it shows the queue the station had built. Since
2026-12-19 (B-495; until then a fixed list) its Play and Resume replay that
queue from the slot chosen and run the station on: radio is on, nothing of
the snapshot comes again, and batches follow near the end as for a station
started here. Since 2026-12-20 (B-503) the batches join that same card,
after the slots it had: one station, one card. Its Play button wears the
Radio toggle's glyph, and it has no Album button; Queue appends the list,
radio as it was.

### "Replace queue" safety — queue history

_Shipped as `listening_sessions` / `session_tracks` — the Home "Listening
history" shelf (archived on every destructive play, replayed, not restored);
the `queue_history` table below was never built. Since 2026-09-24 the shelf
also carries cards generated from the imported Last.fm history._

Every "play now, replace queue" action **automatically saves the
previous queue state** into a queue-history store before overwriting.

- Retention: last 5 replaced queues
- Storage: new table `queue_history` — `(id, tracks JSONB, context
  TEXT, created_at TIMESTAMPTZ)`
- Display: "Recent queues" section on Home, summary row per entry
  (e.g., "12 tracks · 48 min · Four Seasons + Hidden Orchestra")
- **Restore action**: tap on historical queue → populates current
  queue, does **not** auto-play; user decides when to press play
- Swipe-delete to remove from history

Evolution (later): AI-named queues ("Evening rainy · calm"), cross-
device sync via P2P.

---

## Home feed structure

Four horizontal-scroll shelves, in this order, each filled by its own
endpoint as it resolves. There is no "See all": a shelf pages along its own
row. The shelves of the owner's files are asked again when those files change:
at a scan's first save, each time what it saved has doubled (both since
2026-12-23) and at its end. A shelf drawn again keeps the tiles that came the
same, their pictures with them, and the person's place along the row.

| Section | Content | Source |
|---------|---------|--------|
| **Favourite artists** | Artists with the most recent listening time: a completed listen weighs its duration × exp(−age / 90 days), age counted from the newest listen, two years at most (since 2026-09-24) — imported Last.fm listens included; seed-pick artists trail | Aggregated from listening history |
| **Recommendations** | Albums, owned and beyond the library alike (his own alone while its switch in Beyond your library is off, since 2026-12-13 — the ranking kept per switch value), nearest in CLAP space to the records listened to in the 60 days before the newest listen; never played first, then not played for 90 days. Every clock runs from the newest listen, so the shelf a listener left is the shelf they return to (2026-09-24). Rebuilt when the listening history changes (a `sautium_listens` NOTIFY, since 2026-09-26), not per visit; seed picks fill a cold start. An album with no owned file is dimmed as every phantom tile is (`is_owned`, since 2026-12-12, B-416) | CLAP embeddings + `listening_history` |
| **New in my collection** *(hidden while the node owns nothing)* | Albums by when their newest copy here entered the library — what was scanned later is newer, whatever its files say of themselves; the copies one scan made in the order their files came onto the disk. An album held only in the HQPlayer's library is dated by its copy's sync and wears an HQPlayer badge (since 2026-09-27) — a copy of an album already on disk is not news | `album_variants.entered_at` (the start of the scan round or HQPlayer sync that made the copy; since 2026-11-24), then `album_variants.arrived_at` (the files' birth on this disk, else their first read — never the mtime a copy keeps from its source; since 2026-11-18, the only key until 2026-11-24) |
| **Listening history** *(hidden while empty)* | Queues this node played, by the last listening (when each stopped being the live queue): a session a Play from Listening history went on with is the front card while it plays and keeps its place after (since 2026-12-20, B-503) — the card says nothing of when: the history is what was listened to (the owner, 2026-12-20); consecutive replays collapsed (a run is one card however long, never split by a page); cards generated from imported Last.fm and ListenBrainz listens (sittings, album runs). Older cards come as the row is scrolled, by a keyset cursor, the oldest card ending the row (since 2026-12-06, B-270; before it the 20 newest alone) | `listening_sessions` (`source` sautium / lastfm / listenbrainz) |

Each section row is horizontally scrollable; tap item navigates to
Artist / Album / Listening-session detail within the Home tab stack.

---

## Discovery structure

Mobile-first vertical layout, minimal by default:

```
┌─────────────────────────────┐
│ [ search input          🔍 ] │  ← always visible
│                              │
│ ▸ Advanced filters           │  ← collapsed (tap expands)
│                              │
│ ─── below the fold ─────     │
│                              │
│ Shuffle your library         │  ← section label
│ ← cover cover cover cover →  │  ← horizontal-scroll mosaic
│                              │     infinite, random albums
└─────────────────────────────┘
```

**Advanced filters expanded**:

- Search in — the five scopes, the first row of the panel: Names & titles ·
  Artist bios · Sound · Lyrics · MusicBrainz (the blueprint drew them as
  mode chips under the search field)
- Context: Similar to now playing (the two-tier similarity radio drifts on)
- BPM range
- Key + Mode
- Vocalist / Gender
- Danceable / Energy (of the Danceable chips only "Yes" filters; "No" is
  accepted and ignored — whether it should filter is undecided, 2026-09-29)
- Year range (the album's release year, either end open) and Quality
  (Any · Lossy · Lossless · Hi-Res: the best copy owned, here or at the
  HQPlayer; Lossless means lossless or better, a track you do not own has
  no tier) — both shipped 2026-11-17 (SEARCH-GATES). A year range alone
  answers at the album's grain, as a genre does: Albums and Artists, no
  Tracks block until a track-level filter or a query joins it.
- Instruments (multi-select from AudioSet labels)
- Genre and Artist typeaheads

When search runs or filters apply, the shuffle mosaic is replaced
by results. Clearing search restores the mosaic.

**Result blocks** — Artists · Albums · Tracks · Genres, each the same
composite query answered at its own grain. A block is a *window* onto
its matches, never the whole set: a title query saturates (72 tracks
named "Casanova" all match perfectly and score identically), so a
first page is a slice of the matches, not the matches. Depth is an
affordance rather than a cap:

- **Artists / Albums** — horizontal rows, infinite-scroll along their
  own axis (a sentinel at the row's end pulls the next page).
- **Tracks** — vertical list plus an explicit **Show more** button.
  Deliberately not infinite-scroll: the block sits above Genres, and a
  list that grew on scroll would push the rest of the results off the
  screen forever.
- **Genres** — wrap-row of pills, not paged.

Ties rank **owned-first**: at equal relevance a track you own beats a
phantom stub you cannot play. Below that the order is total, so paging
never duplicates or skips a row.

The **horizontal** (not vertical) shuffle mosaic is an intentional
choice: keeps the search bar and advanced-filter affordance visible
even while browsing, no vertical-scroll-trap.

---

## AI FAB behaviour

A persistent button in the bottom-right corner. Default glyph: the
letters "AI".

### Visibility rules

- Shown only while at least one AI provider is configured.
- Visible on: Home, Discovery, Artist / Album / Genre detail, and the
  More sections on the phone.
- Hidden on: Now Playing expanded sheet, Queue sheet, AI chat sheet
  itself, More drawer (it is a sheet), the whole **Friends tab** — the
  list, chat threads, a peer's profile (social conversation context —
  AI assistance is not relevant there), a More window on the tablet,
  and Discovery while its advanced filters are open (their sticky Apply
  bar takes the same corner).
- General rule: any bottom-sheet or full-screen modal hides the FAB.
  Pushed detail screens keep the FAB unless the screen represents
  a context where AI is not semantically relevant (chat thread is
  the canonical example).

### Interaction

- Tap → bottom sheet with AI chat interface (session list + current
  conversation)
- Designed, not built: an **invisible context** passed to the prompt —
  current screen type and entity id (e.g., `{screen: "artist",
  artist_id: "<uuid>"}`). Today the request carries the message alone and
  the assistant asks what is playing itself (`get_player_state`, since
  2026-11-19).
- Evolution: context-aware greeting ("You're browsing Sade. Want
  something similar but moodier?"), action chips for quick prompts,
  gesture to save conversations by theme.

### Context examples (designed, not built)

| Screen when FAB tapped | Context passed |
|-------------------------|----------------|
| Home | `{screen: "home"}` |
| Artist detail | `{screen: "artist", id, name}` |
| Album detail | `{screen: "album", id, title, artist}` |
| HQPlayer config | `{screen: "hqplayer"}` — AI can answer questions about filter settings |

---

## Friends — MVP

The existing UI is kept mostly as-is for this phase:

- Root: identity card + invite forms + friends list
- Tap friend → push chat thread
- Chat interface: message list + input

The 2026-04 blueprint deferred three things here — browsing a friend's
library, shared queues, a library-wide similarity comparison. They left
the roadmap on 2026-09-21 and are not planned.

Integration point with the rest of the app: none beyond the friend
list. Friends tab stays isolated.

---

## Profile + Audio chain

The Profile screen is the user's **audiophile identity card**. It
lives under the More tab and serves three purposes:

1. **Self-inventory** — own / want / sell / previously-owned gear
   tracking.
2. **AI context** — the gear list feeds the AI chat's personalised
   recommendations (HQPlayer filters, pairings, comparisons).
3. **Future social** — matchmaking and discovery placeholder,
   designed-for but inactive in MVP.

### Sections of the own-profile screen

Top to bottom:

- **Identity card** — avatar (circular), display name (editable,
  friendly form, distinct from @login), the long invite code with a
  Copy button (mono blue; the short code is shown nowhere since 2026-11-07), city (optional, editable), bio (3-line max, editable inline).
- **Account** — email + verification badge (✓ / ⚠), change password,
  Last.fm connect (there is no disconnect), scrobbling toggle (enabled only when
  Last.fm is connected), and — when connected — the imported listening
  history: listens imported, scrobbles waiting — those the canon is still
  placing apart from those MusicBrainz cannot place (an unknown artist, an
  unknown title) — the last sync, Sync, Remove imported (2026-09-24). The
  row is labelled "From Last.fm", the name linking the owner's Last.fm
  library (since 2026-09-26, in place of a separate credit line).
- **Devices, Backup, Listening services, Listening history** — since
  2026-12-08 (MORE-BUILD-1) each a group of its own; Last.fm and its
  scrobbling, ListenBrainz and its submissions under Listening services.
- **Hardware profile** — read-only: the auto-detected tier
  (full/standard/lite, shown by its display name — Curator / Standard /
  Lite — since 2026-09-21) and what the machine was measured at. On This
  machine › Hardware since 2026-12-08: it describes THIS node, which a
  person's identity is not; it governs compute only, never retention (see
  CLAUDE.md).
- **Audio chain** — My gear (`#more/gear`) since 2026-12-08, a section of
  its own: header with Add button, item list, empty-state copy ("Add your
  audio chain. Search by brand or model — we'll fill in details."), and
  "Your chain as a whole" (System analysis, Upgrade advisor).

The Sociability placeholder — a disabled "Open to meet other audiophiles"
toggle and a profile-completion bar — was **removed from the screen**: a
control nobody can operate is furniture, and the completion score existed
only to fill its bar. `user_profile.open_to_meet` and the `/api/profile` field
stay, so Phase 2 has its state waiting when discovery is built.

### Audio-chain item flow

**Add — silent input.** Search-box autocomplete against the canonical
`gear_models` DB. Type → Enter → added. **No "No match" UI** — garbage
in is on the user, doesn't pollute the shared DB (see canonical DB
below). If the user has an AI agent active, an additional "Paste
batch" affordance accepts free-text like *"Holo Spring 3 KTE, Meze
Elite, AK Kann Ultra"* and parses it via the agent.

**Card content.** Each item shows: brand, model, category tag, status
badge, and a research-pulled chip when cached (e.g. `R2R · $6000` plus
1–2 sound-signature pills).

**Tap item → Gear item detail** (a routed screen, `#more/gear/<id>`).

### Canonical gear DB (`gear_models`)

**Lazy canonicalization**, not upfront seed:

- User adds an item not in DB → placeholder entry created with state
  `queued`.
- Background research worker (AI-powered, WebSearch + WebFetch +
  Claude synthesis) fills in `research_summary`, the specs (`gear_specs`:
  one row per model × catalog attribute of `gear_spec_attributes`, each
  value with its `source_url`) and the community sentiment
  (`gear_models.sentiment_score` / `sentiment_sample_size`, the praise and
  criticism terms in `gear_sentiment_terms`).
- P2P sync of completed entries, so that one user's research benefits
  everyone, is designed and not built: the sync carries no gear category
  (the blueprint modelled it on artist bios, which left the wire on
  2026-09-19).
- Per-item DB cost is linear to actual demand (~$0.05 per real
  addition), no waste on hypothetical models.

A minimal **targeted seed** of ~200–300 most popular items (HD600/650,
Topping E50, Schiit Modi, Focal Clear, HD800S, etc.) is acceptable to
bootstrap autocomplete from day one (~$3 one-time, separate script).
All beyond seed = lazy.

### Research states

Per gear item:

| State | UI representation |
|-------|-------------------|
| `queued` | Silent muted "Awaiting research · queued" label. **No spinner as UI noise.** |
| `researching` | Subtle inline indicator. Item card remains useful. |
| `cached` | Full content: prose summary (3-5 lines), structured specs grid (category-specific keys with **mono-blue** values), community sentiment block (large mono-blue score · sample size · key praise / criticism pills), "Updated 2 days ago" + Refresh button (with cooldown indicator). |
| `failed` | "Research failed" with Retry research — a failed research never retries by itself; Retry is the owner's. |

Refresh has a cooldown (e.g. 7 days per item) to throttle API budget.

### AI-on vs no-AI users

The gear screen serves both modes:

- **AI-on users** are the **production engine** for community
  knowledge — their agent triggers research-on-add. They also see a
  **personalised take** per gear item: *"Relative to your current
  Bliss KTE + AM5LE, this DAC would shift soundstage wider but lose
  some midrange warmth…"*. Either pre-generated or an "Ask AI" CTA
  opening the chat sheet with the gear pre-loaded as context.
- **No-AI users** are **free consumers** of cached research. They can
  browse, add gear, read prose + structured specs + sentiment, track
  statuses. The personalised-take block is **hidden entirely** for
  them — no greyed-out teaser.

**Design contract**: research production may require AI; research
consumption never does. Do not gate cached content behind agent
state.

### Status badges

| Status | Semantic |
|--------|----------|
| **Own** | Current ownership (default state when adding) |
| **Want** | Wishlist / research target |
| **Sell** | Active listing (placeholder — marketplace inactive in MVP) |
| **Previously-owned** | Past ownership; auto-transition from `sell` on a manual "sold" action |

Visual mapping deferred to Claude Design within the locked palette
(amber / cool blue / sage / terracotta / text shades — no new hues
per `POSITIONING.md` palette discipline).

### Viewing another user's profile (`#profile/<pubkey-prefix>`)

Read-only variant of own profile. Differences:

- CTAs: **Send message** · **Add as friend** (contextual if already
  friends).
- The audio chain is not shown: the screen says sharing is private for
  now. `user_profile.public_gear` holds the state for Phase 2, and the match
  indicator (`78% taste overlap · 2 shared: …`) belongs to that phase.
- Bio + city visible.

The `<pubkey-prefix>` is the first 16 hex chars of the friend's
public key — same routable format as `#friends/chat/<peer>`.

### Privacy

MVP: profile-wide toggle `user_profile.public_gear` (default false).
Per-item privacy granularity is Phase 2.

`user_profile.open_to_meet` (default false) gates the future
Discover-people surface; no control shows it (the placeholder toggle was
removed).

---

## Migration strategy — Option D (keep app.js)

_Historical — completed by 2026-05. `app.js` was retired once every
screen had been rebuilt; the view layer is now the files listed
under Scope (`backend/static/CLAUDE.md` §"View-layer architecture")._

Recommended migration approach for this IA:

1. **Keep `backend/static/app.js`** — API calls, state management,
   HQPlayer control, P2P, chat. Business logic is tested through
   real usage; rewriting it would be wasteful and risky.
2. **Rewrite `backend/static/index.html` + `style.css`** to the new
   IA and DS. Shell, navigation, screens, modals — all new markup.
3. **Add URL-hash routing** to `app.js` (new small module) to power
   tab + push navigation.
4. **Extend `app.js` rendering functions** to match new DOM
   structure per screen. Function names (doSearch, playerCmd,
   sendChat) stay stable; their DOM targets change.
5. **New backend endpoints** as needed: queue history CRUD,
   multi-instrument filter, home feed aggregators.
6. **Scanner no-op**: IA changes do not affect scanning /
   enrichment pipeline.

No big-bang rewrite. No parallel v2 directory. The transition is
in-place, one-file-rewrite of the view layer. Old `index.html` is
archived in git history; no need to keep both.

---

## Layout modes — tablet / desktop

Decided 2026-09-11 (the tablet frame was settled the same evening),
replacing the April plan of "separate HTML files per form factor".
That plan predates the rebuild that turned every screen into a
renderer inside `app-shell.js`; forking those renderers per form factor
would triple the maintenance surface for no product gain. Instead the
**same DOM** is laid out differently per viewport width. Each layout is
one picture of its base design scaled to the width (since 2026-12-08:
the phone's 360 at 13px, the tablet frame's 818 at 16px, from 1024 the
frame's 1280 at 16px held from 1920 — `backend/static/CLAUDE.md`
§"Scaling model"; until 2026-12-07 the type rendered 1:1 from 360 up);
what changes between the modes is the frame.

| Mode | Width | Catches | Frame |
|---|---|---|---|
| `compact` | < 600 | every phone in portrait (to 440 today), a foldable's cover screen | this document's mobile chrome, unchanged |
| `tablet` | ≥ 600 | a foldable's inner screen (690–744), tablets in portrait and landscape, every phone in landscape; from 1024 laptops and monitors on the frame's 1280 base | left **nav rail** (80, icon + caption), the **mini-player** as a bar right of the rail, the AI FAB above it; every sheet opens as a **centred card** over a scrim |
| `desktop` | later | laptops and monitors | not designed yet — three directions are parked on the frame canvas; the frame reserves a docked right panel (`--panel-w`) for it |

Tablet artboards are drawn at 768×1024 and 1024×768 (the smallest
iPad); since 2026-12-08 the frame is scaled from 818 (600–1023) and
1280 (from 1024), so a wider screen in a band gets the same picture
larger, never more chrome. 600 is the compact/medium boundary (Material
3): the frame there takes a 360-high landscape phone's height back from
the bottom nav and the mini-player (285 of 360 left for content against
153 at 640 wide in the phone design). Portrait and
landscape share one frame; only the content width differs. A
permanently docked Now Playing panel was tried for landscape and
rejected as visually overloaded at 1024.

Chrome mapping:

| Surface | `compact` | `tablet` |
|---|---|---|
| Bottom nav | tab bar | nav rail (icon + caption) — same `<nav>` / `.nav-tab` DOM |
| More drawer | bottom drawer | centred card (content-height, the card header: title + close); same rows, one DOM node |
| More sections (`#more/*`) | full screens | **windows** (form sheets) that replace the More card: the phone screen in a centred window — 360px for the first-level sections, wider (~560px) for the gear screens reached from Profile; back returns to the menu, close dismisses, the content behind stays. These routes are *modal* on the tablet: the underlying screen stays mounted and Back removes the window |
| Mini-player | bar above the nav | bar at the bottom, right of the rail |
| AI FAB | bottom-right | bottom-right, above the bar |
| Now Playing | full-screen sheet | the same sheet at its native 360px as a centred card over a scrim; the chevron, a scrim tap, Escape or a drag down closes it; it scrolls as a whole, cover included, exactly like the phone; its first view holds the player whole — the cover through the transport row — and on a window too short for that the cover gives up the room: a square inset from the card's edges, its corners rounded, never under half the card (since 2026-12-19, B-468) |
| Queue | full-screen over Now Playing | centred card in the same slot, stacked over Now Playing |
| AI (master-detail) | full-screen, list ⇄ chat | centred card, list ⇄ chat unchanged |
| Bottom sheets (add-gear style, HQP pickers) | bottom sheet | centred dialog; no handle on it (its head takes the handle's room), a drag down from the head still closes those with a handle on the phone (B-450) |
| `<dialog>` confirms | centred, top layer | same |
| Shelves (Home, Artist) | run under the right edge | the same — a cut tile is the scroll affordance, never a gutter |

Floating cards and windows sit on a fourth elevation step, `--shadow-4`
(a warm ambient drop plus a 1px light rim so the edge reads on the
dark scrim), added to `tokens.css` with the frame.

Screens on the tablet (decided with the artboards under
`docs/design/reference/wide-layout/frame/`):

| Screen | Tablet treatment |
|---|---|
| Home | unchanged; shelves run under the right edge |
| Album / Release group | the header changes: the cover (280px) sits beside the title, edition picker, year, chips and Play / Queue, the tracklist a `--space-5` below the cover, the Queue bar reading "Add to:" in that column ("Add album to:" on the phone and from 1024; since 2026-12-08); from 1024 that column stays on the left while the tracklist scrolls on the right. Track rows, disc labels and Similar albums are the phone's |
| Listening session | the album header pattern (cover beside title, meta, Play / Album / Queue — a radio's Play / Queue), track rows below |
| Artist, Genre | unchanged: hero, chips, bio at a 640px measure, shelves under the right edge, track rows; the genre's artist grid gains columns (auto-fill of 96px tiles) |
| Discovery | unchanged at content width |
| Friends | a centred 640px column (form-like content must not stretch) |
| Chat thread | a centred 720px column, bubbles capped at 60% of it |
| More sections | windows, see above |

Rules that keep this one UI rather than two:

- **CSS owns the mode.** Breakpoints are raw-px media queries in
  `tokens.css`; every chrome offset derives from one set of per-mode
  variables (the contract is in `backend/static/CLAUDE.md` §"Layout
  modes"). No `matchMedia`, no resize listener.
- **JS asks, never decides.** A read of the live mode is allowed only
  where `[hidden]` would otherwise force a mobile-only behaviour;
  the tablet cycle needs none — a scrim tap closing a card is the
  same listener in every mode (in `compact` the screen covers the
  scrim, so it never fires).
- **One DOM per chrome element.** The nav, the More rows, the
  mini-player and each sheet exist once; a mode repositions them.
- **Document scroll stays.** The frame is fixed chrome plus
  variables, not a grid with an inner scroller — the scroll model,
  sticky elements and iOS behaviour of the compact layout are
  untouched.
- Every screen is verified at 360 and at the widths of its tablet
  artboards; the compact rendering must not change
  (`scripts/ui-shots.mjs --compare` against a baseline is the proof).

Known costs of the unified approach (accepted): a true list + detail
split (Friends list beside a chat thread) needs a renderer extracted
from the screen that owns `#app`; horizontal shelves that become
wrapping grids must drop the shelf-rooted infinite-scroll observer;
three container conventions (`.screen`, `.discovery-screen`,
`.detail-screen`) each carry their own `--content-max`.

---

## Data sources per screen (annex)

> **Historical blueprint (2026-04).** It mapped each block to a data source
> before the screens were wired, and the mapping has since been built — the
> endpoint names drifted along the way (search is now one engine behind
> `/api/discovery/search`, genres live under `/api/genres/{id}`, the profile
> and gear routes under `/api/profile/*`). Read it for *what feeds a screen*,
> and the code for *which route says it*. The one block never built is Recent
> queues: there is no `queue_history` table.

Conventions: `(new endpoint)` = backend work required at the time; `(LFM)` =
Last.fm API call; otherwise the source already exists in the DB
or is a thin query over existing data.

### Home

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Favourite artists | `listening_history` completed listens by primary artist | recency weight shipped 2026-09-24: τ 90 days from the newest listen, two-year window |
| Recommendations | multi-seed CLAP kNN from the records of the 60 days before the newest listen, never-played first, then forgotten for 90 days; the ranking is rebuilt on `NOTIFY sautium_listens` (since 2026-09-26), not per visit | + AI assistant contextual blends |
| New in my collection | `album_variants.entered_at` (the scan round or sync that made the copy; since 2026-11-24), then `album_variants.arrived_at` (denormalised from `media_files.arrived_at`; since 2026-11-18) inside one round — the newest LOCAL copy's; an album held only at the HQPlayer is dated by its copy and badged (since 2026-09-27) | + scanner-assigned "fresh" tag |
| Listening history | `listening_sessions` + `session_tracks`, GET `/api/home/listening-history` (by `ended_at`, the session live now first when it was gone on with, B-503); imported cards from `playback.sessions.rebuild_imported_sessions` | + cross-device via the life merge |

### Discovery

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Search input | existing `/search/tracks`, `/search/artists`, `/search/albums`, `/search/genres` | unified `/search?q=&type=` if simpler |
| Mode chips | switches which existing endpoint is called | — |
| Advanced filters | `/api/discovery/search` (the engine: multi-instrument, genre and artist typeaheads, year range, quality tier — the last two since 2026-11-17) | saved filter presets |
| Shuffle mosaic | random sample from `albums` (filter to lossless? or all) | bias to under-played, diverse genres |

### Now Playing (mini + expanded)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Track title / artist / album | `tracks` + `track_artists` + `albums` joins | — |
| Progress / duration | the status tick on `/api/events`, whichever output is active; a tap or drag on the bar seeks (POST `/api/player/seek`) | — |
| Quality badge | `media_files.is_lossless` + `bit_depth` + `sample_rate` (Hi-Res = lossless past CD on either axis, > 16-bit or > 48 kHz — 24/44.1 and DSD included; `sql_queries.rip_quality`, since 2026-10-10); a streamed track: the serving provider's tier (`/now-playing-detail`) | — |
| Key pill, BPM, energy | `audio_features.key`, `bpm`, `energy` | — |
| Lyrics panel | `track_lyrics` table; the button is parked (hidden since 2026-08-24) until the sheet exists, GET `/api/player/lyrics/{media_file_id}` is there | + timed-LRC support already partly present |
| Similar tracks | GET `/api/player/similar/{track_uuid}` — the two-tier scorer radio drifts on (`track_similarity.py`), owned and streamable rows mixed, deterministic (since 2026-07-13; the blueprint named `/search/similar`, a mean-cosine lookup) | — |
| Radio toggle | state: `radio_mode` in the status stream; POST `/api/player/radio/start` (`track_id` of an owned seed or `track_uuid` of a streamed one) and `/radio/stop` | — |
| Save replaced queue | `queue_history` table **(new)** + `(new endpoint)` POST `/queue/history` | — |

### Artist

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Hero photo | uploaded artist photo (manual curation step), or fallback gradient | + auto-fetch from Last.fm `artist.getInfo` images |
| Bio prose | `artist_bios.bio` (Last.fm imported); an artist on no owned track — he only composes here (since 2026-11-21), or MusicBrainz credits an owned album to him (`album_credits`, since 2026-12-07, B-278) — engages nothing, so the background bio step never takes him and his is fetched once when the page opens (`bio_pending`, the `artist` event patches it in place); that step's gate is unchanged | — |
| Tag chips | `artist_tags` (Last.fm) ranked by weight, top 4 | — |
| Albums | albums where this artist appears in `track_artists`, and those MusicBrainz credits to him (`album_credits`, since 2026-12-07) unless he composed them (Composed holds those) — headlining there, so no "feat." badge; sorted by year | — |
| Composed | owned albums he wrote a held track of (`track_credits`) and performs on nowhere (an album he heads as its ALBUMARTIST included — Albums is built from performing credits), in the Albums sort, one tile per record as there (`DATABASE_ARCHITECTURE.md` § "What one tile is"); hidden when empty (since 2026-11-21) | conductor, performer shelves on the same shape |
| Popular tracks | ListenBrainz listen counts (`track_mbids ⋈ lb_recording`, owned and phantom tracks alike) first, then `local_play_stats` for tracks ListenBrainz does not know; a phantom artist's slice is asked of the network when the page opens and the block fills in place | — |
| Similar artists | the node's own `artist_kin` (since 2026-12-09, ARTIST-KIN-1): one row of tiles — the owned first: the stated links to them (six of a reason at most), then the first 20 owned neighbours; then, behind the label "Not in your library", those the library does not hold the same way, dimmed; under each name a third line says why ("similar in sound", the shared genres, "same era: the 1970s", "recorded with …"). `similar_artists` (Last.fm imported) only on a page ours has no ranked row for, without a line. A not-owned artist's list is computed when its page is first opened and comes in place | + BGE-M3 vector similarity on bios |
| Credit end-cap | `artist_bios.url` — `data from Last.fm` linking to this artist's Last.fm page (required by clause 2.7 of the Last.fm API terms wherever their data is displayed; hidden when the artist has no Last.fm row) · `listening statistics from ListenBrainz` whenever its counts ranked something on the page | — |

### Album

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Cover hero | `media_files` cover, embedded or via `cover_id` | — |
| Metadata row | `albums.release_year`, sum of `media_files.duration_seconds`, `media_files.is_lossless` + `bit_depth` for badge; a phantom album: `[demo]` always, the streamed mix (`/phantom-availability` `quality`) for the badge, its `unavailable` reasons (`heard` among them) for the rows' lines and `not_streamable` for the header | — |
| Artist line | MusicBrainz's credit of the album's release group (`album_credits`, derived for an owned album, read live for a phantom; since 2026-12-07, B-278): the names as credited with their joins ("Robert Rich & B. Lustmord", "Various Artists"), each opening its artist, a special-purpose name text; a composer MusicBrainz writes before its `;` whom the tags name and who performs nowhere stays on the Composer line instead. No credit: the one primary artist of the tracks, or of several the one on more than half, else "Various Artists". Every tile, card and album header elsewhere says the same as one line (`sql_queries.album_artist`, since 2026-12-26, B-674) | — |
| Genre chips | `album_genres` + `genres.name`, top 3 by count; none → the artist line's first artist's genres (`genre_queries.album_genre_chips`), none for "Various Artists" | — |
| Composer line | `track_credits` (the files' composer tags): "Composer: …" / "Composers: …" under the artist line, the ones every shown track has, each a link to his page; none when no file names one (since 2026-11-21), nor when every one of them is an artist of the album — the artist line's or a track's (since 2026-12-07) | MusicBrainz's work relations (CREDITS-MB) |
| Tracklist | `tracks` ordered by `track_number`; a track's own artists under its title where they are not the artist line's ("X & Y feat. Z", plain text; since 2026-12-07) — none where every track (two or more) has the same artists, all of the line's ("Stalker": Robert Rich on each), then its composers beyond the album line | — |
| Artists on this album | the artist page's Similar artists row: the artist line's artists in its order, then every primary and featured artist of the tracks, most tracks first, ties in tracklist order; a phantom artist dimmed, no counts, no "+N"; not drawn under two (since 2026-12-07, B-278) | — |
| Play all / + Queue | the transport calls in `app-shell.js` (`/api/player/play-tracks`, `/api/player/queue-tracks`; by the album's uuid through `/play-entities` / `/queue-entities` when a file is not here now or a pick is held at the HQPlayer); "▶ From here" is the same Play all with `start_track_id` | + queue history snapshot before replace |

### Genre

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Hero banner | the photo of the genre's top-ranked artist (`genre.artists[0]`, `/api/covers/photo`); fallback to typography-only with gradient | + pre-curated stock per genre, or AI-generated cached |
| Description | `genres.description` if present, otherwise Last.fm `tag.getInfo` (cached) | + curated wiki-style content |
| Top artists | local play count aggregated per artist within genre | + Last.fm `tag.getTopArtists` for global discovery |
| Top albums | local plays aggregated per album within genre | + `tag.getTopAlbums` (LFM) |
| Top tracks | local plays per track within genre | + `tag.getTopTracks` (LFM) |
| Related genres | **co-occurrence** in library: genres sharing tracks with this one, ranked by shared-track count | + BGE-M3 cosine on `genre_desc_embeddings` (already exist) |
| Credit end-cap | `genre_descriptions.url` — `data from Last.fm` linking to this genre's Last.fm tag page. Same clause-2.7 requirement as the Artist screen | — |

All Genre blocks roll up into a single `(new endpoint)` GET
`/genres/:id` that returns aggregated payload — saves the UI from
3-5 roundtrips per screen open.

### Queue

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Current queue | the canonical queue on the server: GET `/api/player/playlist`, re-read when the status stream's `playlist_version` moves | — |
| Drag-reorder | POST `/api/player/reorder` (the new order of track UUIDs — the one identity owned and streamed slots share) | — |
| Remove (× on a row) | POST `/api/player/remove` (index + track identity) | — |
| Jump | POST `/api/player/jump` | — |
| Summary counts | aggregated client-side from queue contents: tracks and the time left | — |

### Friends (MVP — minimal)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Identity card | `desktop/node_identity` (existing) | — |
| Friends list | `friends` table | — |
| Add by invite | existing P2P add-friend flow | — |
| Email invite | existing email-verify flow + worker | — |
| Chat thread | `p2p_messages` table + NaCl Box decrypt | — |

### More (drawer + sub-screens)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| HQPlayer screen | GET `/api/hqplayer/state?dsp=1` (with the headroom marks, the Benchmark block and, since 2026-10-17, each filter and shaper row's `facts` — HQPlayer's own and, with an atlas file, the measured ones (`hqp_atlas`), the sheets' head lines in `atlas`; since 2026-10-18 `rate_check`, the rate check's phrases for the queue at this setting; the drawer row and the Output picker's dot read the plain state, which carries neither); a name's card GET `/api/hqplayer/facts?kind=&name=` (since 2026-10-17); knobs POST `/api/hqplayer/config`, `/volume`, a filter into a slot POST `/api/hqplayer/filter` (since 2026-12-05; the state's `in_use` names the slot in use, read again when the player status's `src_rate` — the rate HQPlayer decodes — moves, or, stopped, the slot the queue rests on); the benchmark POST/GET `/api/hqplayer/benchmark` (since 2026-11-17 also for one picker entry alone, the sheet row's Measure), `/benchmark/cancel`, PUT `/api/hqplayer/cuda`; comparing by ear (since 2026-11-17): GET/POST `/api/hqplayer/ab`, POST `/ab/ask`, `/ab/close`, `/ab/adopt`, the sheet woken by the player status's `hold.progress.seq`, and the state's `ab` block (the context and the picks); HQPlayer's active configuration profile, the row "Profile", from the player status's `configuration` (since 2026-11-17); the peak meter: PUT `/api/hqplayer/meter` (the page's wish), its readings as `meter` messages on `/api/events?tab=` (since 2026-10-07); which HQPlayer is driven is chosen in Audio output (`PUT /api/settings/output`, the registry is `hqp_endpoints`, since 2026-09-28); its library block: `/api/settings/library/hqp-sync`, `/hqp-rescan`, `/hqp-forget` | + per-genre auto-profile |
| Audio output | POST `/api/player/outputs/scan` (one sweep for DLNA renderers and HQPlayers), POST `/api/player/outputs/add` (by address), `PUT /api/settings/output` | — |
| Library | `/api/settings/library` — owned counts + enrichment coverage (since 2026-12-11, UI-READS-1, state: counted when the library says they moved — `library_counts`, one listener on its channels and the writes that move them in this process — at the next read that wants them, never per wake; the count's end wakes the page), the Last.fm row over the artists the background asks ahead (`sql_queries.LASTFM_TOP_SET`, since 2026-12-09), so the ratio names the same population the pipeline queues; the audio rows count a track analysed by its pass's own rule (`provenance.pending_sql`), `analyse_again` the tracks whose sonic record the pass makes anew (since 2026-12-06), `reread` those whose features an older method made and the re-read of them, switched at `PUT /api/settings/library/reread` (since 2026-12-23); `scan.prune_plan` is a Rescan's plan of removals, asked with `confirmDestructive` and answered at `POST /api/settings/library/scan/prune` (since 2026-11-09); `away` counts the copies a Rescan found none of the files of and, of them, the albums no other copy holds (`copies`, `albums` — `sql_queries.album_away`'s rule; since 2026-11-25) and those whose folder is not connected (`waiting`; since 2026-11-26), with the Away row's removal at `POST /api/settings/library/away/remove`, asked through the same plan; `folders` (each with `connected`, `albums`, `tracks`, `forgettable`), `new_disks`, `elsewhere` and `streams` since 2026-11-26 (LIBRARY-FOLDERS-1), a folder added at `POST /api/settings/library/folders` (the sheet's listing at `GET /api/settings/library/places`) and forgotten at `POST /api/settings/library/folders/{id}/forget` (`/elsewhere/forget`), asked through the same plan (kind `folder`); since 2026-12-19 (FOLDER-AWAY-1) each folder and `elsewhere` carry `away_copies` (together `away.copies`), removed per place at `POST /api/settings/library/folders/{id}/away/remove` (`/elsewhere/away/remove`) and Rescanned per folder at `POST /api/settings/library/scan?prune=true&folder_id=`, each plan naming its place (`name`, `disk`, `elsewhere`); a removal refused because its folder is not connected says so in its own words (`scanner.REMOVAL_UNREACHABLE`); `lyrics_whole_library`, Enrichment's "Lyrics for the whole library" switch, written at `PUT /api/settings/library/lyrics` (since 2026-12-11, LYRICS-2) | — |
| Beyond your library | `/api/settings/phantoms` — its own endpoint, so the Library screen's reads never want its counts; they are state as the Library's are (since 2026-12-11, UI-READS-1, `library_counts`). Enrichment there is a COUNT, never a ratio: a phantom track has no file, so audio analysis only arrives over P2P and there is no total to complete | + per-source breakdown (MB vs Last.fm) |
| Offline databases | `/api/settings/databases` — every dump family's section in one round-trip, so the screen's wake refresh is one request; writes go to `/api/settings/{musicbrainz,listenbrainz}/*` (auto-update toggle, download/update/delete, since 2026-12-26 `cancel` of a download or a load and `kept/delete` of what a stopped one left beside the database) and `/api/settings/databases/window` (the night's window both families update in, since 2026-11-30). `/{family}/status` adds the disk budget and exists for the assistant's `*_dump_status` tools | + a lyrics dump |

### Profile (own)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Identity (avatar, name, login, invite, city, bio) | `user_profile` columns (`display_name`, `city`, `bio`, `avatar_cover_id`; the table, one row, is `user_profile` — corrected 2026-12-05) **(new)** + `(new endpoint)` GET/PUT `/api/profile` | + avatar upload via existing covers pipeline |
| Account (email, password, Last.fm, scrobbling) | existing flows (email-verify worker, Argon2id password, Last.fm OAuth) | — |
| Hardware profile | `/api/settings/hardware` — auto-detected tier, read-only (as of 2026-12-05 the tier stays read-only; `PUT /hardware/models` and `/hardware/models/kept` set the owner's model switches, `DELETE /hardware/models/cache` removes the downloaded models) | — |
| Audio chain (gear list) | `user_gear` table **(new)** joined to `gear_models` **(new)** + `(new endpoint)` GET/POST/DELETE `/api/profile/gear` | + per-item privacy granularity |
| ~~Sociability placeholder~~ | removed from the screen; `user_profile.open_to_meet` kept for Phase 2 | + Phase 2 active feature, when discovery exists |

### Profile (viewing other)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Public identity | GET `/api/profile/by-pubkey/{pubkey_prefix}` returning the public subset | — |
| Public audio chain | not shown ("sharing is private for now"); `user_profile.public_gear` waits for Phase 2 | + per-item privacy |
| Match indicator | not shown | + Phase 2 taste-overlap + shared-gear algorithm |

### Gear item detail

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Header (brand · model · category) | `gear_models` table | — |
| Status pill | `user_gear.status` enum | — |
| Research panel | `gear_models.research_state`, `.research_summary`, `.researched_at`, `.sentiment_score`, `.sentiment_sample_size`; `gear_specs` (EAV over `gear_spec_attributes`, a `source_url` per value); `gear_sentiment_terms` | + iterative research (Run 1 prose → Run 2 structured → Run 3 wiki-style corrections) |
| Personalised take | runtime AI chat call with user's gear + listening history as context — only if agent active | + caching for repeat questions |
| My notes | `user_gear.notes TEXT` | — |

### AI FAB (chat overlay)

| Block | MVP source | Evolution |
|-------|------------|-----------|
| Chat sessions | chat persistence behind `/api/chat/*` (`routers/chat.py`), rendered by `app-shell.js` | + named sessions, search history |
| Message stream | existing AI provider (Claude / OpenAI) | — |
| Invisible context payload | not built: the request is `{message}`; what is playing the assistant asks itself (`get_player_state`, since 2026-11-19) | + `{screen, entity_type, entity_id, route_hash}`, recent listening, current queue summary |
| Provider selector | existing | — |

### Backend work required (summary)

The Phase-1 list as written in 2026-04. Items 5–12 are built; 1–4 are not,
and 13 stayed optional.

1. ❌ `queue_history` table — `(id UUID, tracks JSONB, context TEXT, created_at TIMESTAMPTZ)`
2. ❌ `GET /queue/history` — list last 5 replaced queues
3. ❌ `POST /queue/history` — save current queue snapshot before replace
4. ❌ `POST /queue/history/<id>/restore` — populate current queue (no auto-play)
5. ✅ `GET /genres/:id` — aggregated genre detail payload (description, top
   artists/albums/tracks, related genres)
6. ✅ Multi-instrument filter — landed as an engine tool, not an extension of
   the old endpoint
7. ✅ `user_profile` columns — `display_name TEXT`, `city TEXT`, `bio TEXT`,
   `avatar_cover_id UUID REFERENCES covers(id)`, `public_gear BOOLEAN DEFAULT FALSE`,
   `open_to_meet BOOLEAN DEFAULT FALSE`
8. ✅ `gear_models` table **(new)** — built normalized, not as the JSONB columns
   planned here: `(id UUID PK, brand_id → gear_brands, model, category,
   research_state gear_research_state ENUM, research_summary TEXT, researched_at,
   sentiment_score, sentiment_sample_size, sentiment_updated_at)`, the specs in
   `gear_specs` (EAV over `gear_spec_attributes`, `source_url` per value) and the
   sentiment terms in `gear_sentiment_terms` — canonicalized via UUID v5
   `(category:brand:model)`
9. ✅ `user_gear` table **(new)** — built without the `user_id` and
   `status_changed_at` planned here (a node has one account): `(id UUID PK,
   gear_model_id UNIQUE REFERENCES gear_models(id) ON DELETE/UPDATE CASCADE,
   status user_gear_status ENUM (own / want / sell / previously_owned) DEFAULT 'own',
   notes TEXT, added_at, updated_at, removed_at)` — `removed_at` is a soft delete:
   re-adding the model brings the row back, its notes included
10. ✅ `(new endpoints)` for Profile (now under `/api/profile/*`):
    - `GET/PUT /api/profile` — own profile read/write
    - `GET /api/profile/by-pubkey/{pubkey_prefix}` — public profile of another user
    - `GET/POST/DELETE /api/profile/gear` — manage own audio chain
    - `GET /api/gear-models/search?q=` — autocomplete
    - `GET /api/gear-models/<id>` — detail (research summary etc.)
11. ✅ **Background research worker** (`backend/gear_research_worker.py`) — picks up `gear_models` rows with
    `research_state = 'queued'`, performs WebSearch + WebFetch on
    audiophile sources, runs Claude synthesis, writes back specs +
    summary + sentiment. On a node with nobody to research it the row waits
    for Claude Code or an Anthropic key (GEAR-ADVISOR § Research worker, since 2026-12-23);
    sharing results between nodes is item 12, not built.
12. ⏳ **P2P sync extension** — `gear_models` joins the sync inventory;
    not built (the sync carries no gear category). The blueprint modelled
    it on artist bios, which left the wire on 2026-09-19. User-specific
    tables (`user_gear`, `user_profile`) stay private to each node.
13. Optional: a cache layer for Last.fm `tag.getTopArtists/Albums/Tracks`
    (not Phase-1 critical, and Last.fm answers are node-local since
    2026-09-19, so any such cache stays off the wire)

No new ML pipelines required — existing CLAP + BGE-M3 + AST/PaSST
embeddings cover everything. New backend work is database +
aggregation queries, not model training.

---

## Open design decisions — resolved by implementation

Small calls listed before the UI was built; the shipped UI is the answer to
each. Kept for the reasoning.

1. **Mini-player skip button** — include "next track" in mini bar, or
   only in expanded sheet? Compact space matters; "next" is a common
   gesture. Leaning toward: include in mini if there's room.

2. **Queue history retention** — fixed last 5, or user-configurable
   (3 / 5 / 10)? MVP: hardcoded 5.

3. **Shuffle mosaic in Discovery** — loops through all 34k tracks, or
   samples "interesting" (under-played or diverse genres)? MVP:
   pure random, evolve based on use.

4. **Empty states** — distinct copy / illustrations per section, or
   a single house style? MVP: consistent minimal house style ("No
   tracks yet", subtle icon).

5. **Transitions** — slide-from-right on push (iOS), fade, or no
   animation? MVP: subtle fade + minimal slide (~120ms, per
   `--dur-fast`).

6. **FAB position** — bottom-left fixed, or bottom-right (standard
   Material)? User chose **bottom-left** (jivochat-style) in 2026-04;
   shipped bottom-right.

7. _(resolved)_ Genre screen is in **Phase 1**. Promoted from
   optional after the realisation that tappable genre chips logically
   require a destination — leaving them dangling would make them
   decorative, which violates the "respect the content" principle.
